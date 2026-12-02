"""Tiny SQLite layer for the relay.

Three concerns:
  * config   — key/value store for the uploaded APNs credentials + settings
  * devices  — every iOS device token, tied to its household pairing code
  * (pairings are implicit: a pairing code is just the set of devices sharing it)
"""
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from typing import Optional

from . import config


def init() -> None:
    with _conn() as c:
        # WAL lets the bridge process read while the relay writes (and vice versa) without the
        # "database is locked" errors a burst of alerts × several phones could otherwise surface as
        # unhandled 500s. Persists on the DB file, so the bridge's connections inherit it too.
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS config (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS devices (
                device_token TEXT PRIMARY KEY,
                pairing_code TEXT NOT NULL,
                environment  TEXT NOT NULL DEFAULT 'production',
                platform     TEXT,
                device_name  TEXT,
                updated_at   INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_devices_pairing ON devices(pairing_code);
            CREATE TABLE IF NOT EXISTS recap_events (
                pairing_code TEXT NOT NULL,
                event_id     TEXT NOT NULL,
                camera       TEXT,
                label        TEXT,
                sub_label    TEXT,
                ts           REAL NOT NULL,
                PRIMARY KEY (pairing_code, event_id)
            );
            CREATE INDEX IF NOT EXISTS idx_recap_ts ON recap_events(pairing_code, ts);
            CREATE TABLE IF NOT EXISTS voip_tokens (
                voip_token   TEXT PRIMARY KEY,
                pairing_code TEXT NOT NULL,
                environment  TEXT NOT NULL DEFAULT 'production',
                device_name  TEXT,
                updated_at   INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_voip_pairing ON voip_tokens(pairing_code);
            -- Every doorbell ring, one row PER PHONE, with what APNs actually said.
            --
            -- Written because the 2026-09-08 miss could not be diagnosed from what we kept: the
            -- only trace was one aggregate line, `ring -> 2 phones (failed 0)`, in a 100-line
            -- rolling buffer. That cannot answer "which phone", "was it accepted", or "was this
            -- token even the phone I think it is". `apns_id` is the identifier Apple's own
            -- delivery logs are keyed on, so a ring can now be chased all the way to Apple.
            CREATE TABLE IF NOT EXISTS ring_log (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                pairing_code TEXT NOT NULL,
                ts           REAL NOT NULL,
                device_name  TEXT,
                token_tail   TEXT,
                ok           INTEGER NOT NULL,
                detail       TEXT,
                apns_id      TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_ring_ts ON ring_log(pairing_code, ts);
            -- App-side diagnostics: the phone's own error log, shipped here so a problem seen
            -- while testing can be read back afterwards instead of being lost with the app.
            -- Deliberately dumb and append-only; `prune_diag` keeps it from growing without bound.
            CREATE TABLE IF NOT EXISTS diag (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                pairing_code TEXT NOT NULL,
                device       TEXT,
                build        TEXT,
                ts           REAL NOT NULL,
                level        TEXT NOT NULL,
                category     TEXT,
                message      TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_diag_ts ON diag(pairing_code, ts);
            -- Live Activities (1.30.0). A phone's push-to-start token (one per phone, only while the
            -- user has Live Activities on in the app), and the per-activity update token for the
            -- camera activity it is showing (one per phone per camera).
            CREATE TABLE IF NOT EXISTS la_start_tokens (
                device_token TEXT PRIMARY KEY,
                start_token  TEXT NOT NULL,
                environment  TEXT NOT NULL DEFAULT 'production',
                updated_at   INTEGER NOT NULL
            );
            -- One row per (review, phone, phase) actually delivered (1.31.0). Follow-ups replace the
            -- alert in place, so the same phase must never go out twice for one review, and a
            -- follow-up identical to what the phone already shows is not sent at all. Persisted so a
            -- bridge retry, a second forward or a relay restart can't double-send.
            CREATE TABLE IF NOT EXISTS push_log (
                review_id    TEXT NOT NULL,
                device_token TEXT NOT NULL,
                phase        TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                ts           REAL NOT NULL,
                state        TEXT NOT NULL DEFAULT 'sent',
                PRIMARY KEY (review_id, device_token, phase)
            );
            CREATE TABLE IF NOT EXISTS la_activities (
                device_token   TEXT NOT NULL,
                camera         TEXT NOT NULL,
                activity_token TEXT,
                environment    TEXT NOT NULL DEFAULT 'production',
                last_alert     INTEGER NOT NULL,
                state          TEXT,
                PRIMARY KEY (device_token, camera)
            );
            """
        )
        # Migration for DBs created before device_name existed (v1.7.0). ADD COLUMN is a
        # no-op on fresh installs (CREATE TABLE already has it), so swallow the dupe error.
        try:
            c.execute("ALTER TABLE devices ADD COLUMN device_name TEXT")
        except sqlite3.OperationalError:
            pass
        # Same, for VoIP tokens (v1.27.0). Without a name, `sent 2` is unattributable: there was
        # no way to tell whose phone a token belonged to, or that one of them was stale.
        try:
            c.execute("ALTER TABLE voip_tokens ADD COLUMN device_name TEXT")
        except sqlite3.OperationalError:
            pass
        # push_log.state (1.31.1): a claim is 'sending:<boot>' until APNs accepts it, then 'sent'.
        # Rows from 1.31.0 were only ever kept for delivered pushes, so they read as 'sent'.
        try:
            c.execute("ALTER TABLE push_log ADD COLUMN state TEXT NOT NULL DEFAULT 'sent'")
        except sqlite3.OperationalError:
            pass
        # Per-phone keys (1.43.0): a phone's own secret (only its hash is kept), and whether a newly
        # registered phone has been let into the household.
        c.execute("""CREATE TABLE IF NOT EXISTS device_keys (
            device_token TEXT PRIMARY KEY,
            key_hash     TEXT NOT NULL UNIQUE,
            created_at   INTEGER NOT NULL,
            last_used    INTEGER NOT NULL DEFAULT 0
        )""")
        try:
            c.execute("ALTER TABLE devices ADD COLUMN approved INTEGER NOT NULL DEFAULT 1")
        except sqlite3.OperationalError:
            pass
        # la_activities presence (1.37.0): the camera's reviews still open on this activity (JSON
        # list) and, once the last one closed, when to end it.
        for column in ("open_reviews TEXT", "ending_at INTEGER"):
            try:
                c.execute(f"ALTER TABLE la_activities ADD COLUMN {column}")
            except sqlite3.OperationalError:
                pass


@contextmanager
def _conn():
    conn = sqlite3.connect(config.DB_PATH, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")   # wait for a competing writer instead of raising at once
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# ---- config key/value -------------------------------------------------------

def get_config(key: str, default: Optional[str] = None) -> Optional[str]:
    with _conn() as c:
        row = c.execute("SELECT value FROM config WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_config(key: str, value: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO config(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def next_mode_request_seq() -> int:
    """Atomically increment and return the monotonic mode-request seq in a SINGLE statement, so two
    concurrent /v1/set-mode calls (FastAPI runs the sync endpoint in a threadpool) can't both read
    the same value and then both write seq N+1 — a duplicate the bridge dedupes on, silently dropping
    one arm/disarm command."""
    with _conn() as c:
        row = c.execute(
            "INSERT INTO config(key, value) VALUES('mode_request_seq', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) "
            "RETURNING value"
        ).fetchone()
    return int(row["value"])


def all_config() -> dict:
    with _conn() as c:
        return {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM config")}


# ---- devices ----------------------------------------------------------------

def upsert_device(
    device_token: str,
    pairing_code: str,
    environment: str,
    platform: str = "",
    device_name: str = "",
) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO devices(device_token, pairing_code, environment, platform, device_name, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(device_token) DO UPDATE SET "
            "  pairing_code = excluded.pairing_code, "
            "  environment  = excluded.environment, "
            "  platform     = excluded.platform, "
            # Preserve an existing name when this upsert carries none (e.g. a token
            # refresh re-registers before the app re-syncs the user-set name).
            "  device_name  = COALESCE(NULLIF(excluded.device_name, ''), devices.device_name), "
            "  updated_at   = excluded.updated_at",
            (device_token, pairing_code, environment, platform, device_name, int(time.time())),
        )


def set_device_name(device_token: str, device_name: str) -> None:
    """Update only the phone's display name (+ last-seen) for an already-registered device.
    Touches nothing else — so a name refresh from the foreground sync can never clobber the
    device's environment/pairing (that would break APNs delivery)."""
    with _conn() as c:
        c.execute(
            "UPDATE devices SET device_name = ?, updated_at = ? WHERE device_token = ?",
            (device_name, int(time.time()), device_token),
        )


def device_name_for(device_token: str) -> str:
    """The user-set friendly name for a device token, or '' — used to record WHO armed."""
    with _conn() as c:
        row = c.execute(
            "SELECT device_name FROM devices WHERE device_token = ?", (device_token,)
        ).fetchone()
        return (row["device_name"] or "") if row else ""


def delete_device(device_token: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM devices WHERE device_token = ?", (device_token,))
        c.execute("DELETE FROM device_keys WHERE device_token = ?", (device_token,))


def delete_device_if_unchanged(device_token: str, expected_updated_at) -> None:
    """Like delete_device, but only deletes the row if it hasn't been touched since the caller's
    read — for pruning a token APNs reported dead. Without this, a device that re-registers
    (`upsert_device`, bumping `updated_at`) between the read and the prune would have its FRESH
    registration silently wiped by a delete that was really only valid against the stale row."""
    with _conn() as c:
        c.execute(
            "DELETE FROM devices WHERE device_token = ? AND updated_at = ?",
            (device_token, expected_updated_at),
        )


def devices_for(pairing_code: str) -> list[sqlite3.Row]:
    """The household's phones that alerts go to: a phone waiting to be approved gets nothing."""
    with _conn() as c:
        return c.execute(
            "SELECT device_token, environment, platform, updated_at FROM devices "
            "WHERE pairing_code = ? AND approved = 1",
            (pairing_code,),
        ).fetchall()


# ---- per-phone keys (1.43.0) -----------------------------------------------------------------

def device_known(device_token: str) -> Optional[sqlite3.Row]:
    with _conn() as c:
        return c.execute("SELECT device_token, pairing_code, approved FROM devices WHERE device_token = ?",
                         (device_token,)).fetchone()


def set_device_approved(device_token: str, approved: bool) -> None:
    with _conn() as c:
        c.execute("UPDATE devices SET approved = ? WHERE device_token = ?", (1 if approved else 0, device_token))


def key_hash_for(device_token: str) -> Optional[str]:
    with _conn() as c:
        row = c.execute("SELECT key_hash FROM device_keys WHERE device_token = ?", (device_token,)).fetchone()
        return row["key_hash"] if row else None


def set_device_key(device_token: str, key_hash: str) -> None:
    with _conn() as c:
        c.execute("INSERT INTO device_keys(device_token, key_hash, created_at, last_used) VALUES (?,?,?,0) "
                  "ON CONFLICT(device_token) DO UPDATE SET key_hash=excluded.key_hash, created_at=excluded.created_at",
                  (device_token, key_hash, int(time.time())))


def device_for_key(key_hash: str) -> Optional[str]:
    """The approved phone a key belongs to (and note that it was used), or None."""
    with _conn() as c:
        row = c.execute("SELECT k.device_token, k.last_used FROM device_keys k JOIN devices d "
                        "ON d.device_token = k.device_token WHERE k.key_hash = ? AND d.approved = 1",
                        (key_hash,)).fetchone()
        if row is None:
            return None
        now = int(time.time())
        if now - int(row["last_used"]) > 300:
            c.execute("UPDATE device_keys SET last_used = ? WHERE device_token = ?", (now, row["device_token"]))
        return row["device_token"]


def move_device_key(old_token: str, new_token: str) -> None:
    """A phone's push token changed (iOS rotates them): its key follows it."""
    with _conn() as c:
        c.execute("DELETE FROM device_keys WHERE device_token = ?", (new_token,))
        c.execute("UPDATE device_keys SET device_token = ? WHERE device_token = ?", (new_token, old_token))


def delete_device_key(device_token: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM device_keys WHERE device_token = ?", (device_token,))


def device_key_rows() -> dict:
    with _conn() as c:
        return {r["device_token"]: r for r in c.execute("SELECT * FROM device_keys").fetchall()}


def all_devices() -> list[sqlite3.Row]:
    with _conn() as c:
        return c.execute(
            "SELECT device_token, pairing_code, environment, platform, device_name, updated_at, approved "
            "FROM devices ORDER BY updated_at DESC"
        ).fetchall()


def device_count() -> int:
    with _conn() as c:
        return c.execute("SELECT COUNT(*) AS n FROM devices").fetchone()["n"]


# ---- VoIP (PushKit) tokens — used to ring a phone via CallKit on a doorbell press ----

def upsert_voip(voip_token: str, pairing_code: str, environment: str,
                device_name: str = "") -> None:
    """Register a phone's PushKit token. `device_name` is kept so a ring is attributable to a
    PHONE rather than to an opaque 64-hex string — a household with a stale or unexpected
    registration otherwise looks identical to one where every phone is fine."""
    with _conn() as c:
        c.execute(
            "INSERT INTO voip_tokens(voip_token, pairing_code, environment, device_name, updated_at) "
            "VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(voip_token) DO UPDATE SET "
            "  pairing_code = excluded.pairing_code, "
            "  environment  = excluded.environment, "
            # An empty name must not blank a good one — older app builds don't send it at all.
            "  device_name  = COALESCE(NULLIF(excluded.device_name, ''), voip_tokens.device_name), "
            "  updated_at   = excluded.updated_at",
            (voip_token, pairing_code, environment, (device_name or "").strip()[:64],
             int(time.time())),
        )


def voip_tokens_for(pairing_code: str) -> list[sqlite3.Row]:
    with _conn() as c:
        return c.execute(
            "SELECT voip_token, environment, device_name, updated_at "
            "FROM voip_tokens WHERE pairing_code = ?",
            (pairing_code,),
        ).fetchall()


# ---- ring log: what happened to each phone on each doorbell press ------------

# A doorbell is pressed a handful of times a day; 500 rows is months of history and a trivial
# amount of disk. Bounded anyway, on the same principle as the diag log: an aid that can grow
# without limit eventually becomes the outage.
RING_LOG_MAX_ROWS = 500


def insert_ring(pairing_code: str, device_name: str, token_tail: str,
                ok: bool, detail: str, apns_id: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO ring_log(pairing_code, ts, device_name, token_tail, ok, detail, apns_id) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (pairing_code, time.time(), (device_name or "")[:64], token_tail,
             1 if ok else 0, (detail or "")[:200], (apns_id or "")[:64]),
        )
        c.execute(
            "DELETE FROM ring_log WHERE pairing_code = ? AND id NOT IN ("
            "  SELECT id FROM ring_log WHERE pairing_code = ? ORDER BY id DESC LIMIT ?)",
            (pairing_code, pairing_code, RING_LOG_MAX_ROWS),
        )


def rings_for(pairing_code: str, limit: int = 50) -> list[sqlite3.Row]:
    with _conn() as c:
        return c.execute(
            "SELECT ts, device_name, token_tail, ok, detail, apns_id FROM ring_log "
            "WHERE pairing_code = ? ORDER BY id DESC LIMIT ?",
            (pairing_code, max(1, min(int(limit), 500))),
        ).fetchall()


def delete_voip(voip_token: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM voip_tokens WHERE voip_token = ?", (voip_token,))


# ---- recap events (accumulated from the MQTT stream by the bridge) -----------

def recap_events_between(pairing_code: str, start_ts: float, end_ts: float) -> list[sqlite3.Row]:
    with _conn() as c:
        return c.execute(
            "SELECT camera, label, sub_label, ts FROM recap_events "
            "WHERE pairing_code = ? AND ts >= ? AND ts <= ?",
            (pairing_code, start_ts, end_ts),
        ).fetchall()


def prune_recap_events(before_ts: float) -> None:
    with _conn() as c:
        c.execute("DELETE FROM recap_events WHERE ts < ?", (before_ts,))

# ---- app diagnostics -------------------------------------------------------
# The phone's own log, so "it did something weird while I was testing" survives long enough to be
# read. Capped hard: this is a debugging aid on a home server, never a reason to fill the disk.
DIAG_MAX_ROWS = 20_000


def insert_diag(pairing_code: str, device: str, build: str, entries: list[dict]) -> int:
    """Append log lines. Returns how many landed. Never raises on a bad row — a malformed
    diagnostic must not 500 the endpoint the app is trying to report a problem through."""
    rows = []
    for e in entries:
        try:
            rows.append((
                pairing_code,
                (device or "")[:64],
                (build or "")[:32],
                float(e.get("ts") or time.time()),
                str(e.get("level") or "info")[:12],
                str(e.get("category") or "")[:40],
                str(e.get("message") or "")[:2000],
            ))
        except (TypeError, ValueError):
            continue
    if not rows:
        return 0
    with _conn() as c:
        c.executemany(
            "INSERT INTO diag (pairing_code, device, build, ts, level, category, message) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    return len(rows)


def recent_diag(pairing_code: str, limit: int = 500, since_ts: float = 0.0,
                level: Optional[str] = None) -> list[sqlite3.Row]:
    q = ("SELECT id, device, build, ts, level, category, message FROM diag "
         "WHERE pairing_code = ? AND ts >= ?")
    args: list = [pairing_code, since_ts]
    if level:
        q += " AND level = ?"
        args.append(level)
    q += " ORDER BY ts DESC LIMIT ?"
    args.append(max(1, min(int(limit), 5000)))
    with _conn() as c:
        return c.execute(q, tuple(args)).fetchall()


def prune_diag(max_rows: int = DIAG_MAX_ROWS) -> int:
    """Keep only the newest `max_rows`. Returns how many were dropped."""
    with _conn() as c:
        total = c.execute("SELECT COUNT(*) FROM diag").fetchone()[0]
        if total <= max_rows:
            return 0
        c.execute(
            "DELETE FROM diag WHERE id NOT IN "
            "(SELECT id FROM diag ORDER BY id DESC LIMIT ?)",
            (max_rows,),
        )
        return total - max_rows


def clear_diag(pairing_code: str) -> int:
    with _conn() as c:
        cur = c.execute("DELETE FROM diag WHERE pairing_code = ?", (pairing_code,))
        return cur.rowcount or 0


def migrate_pairing_codes(old_codes: set[str], new_code: str) -> int:
    """Re-home everything registered under a retired pairing code onto the current one, so pushes
    and rings keep reaching phones that registered before a rotation. Returns rows moved."""
    if not old_codes or not new_code:
        return 0
    moved = 0
    with _conn() as c:
        for table in ("devices", "voip_tokens", "ring_log", "recap_events", "diag"):
            for old in old_codes:
                try:
                    cur = c.execute(f"UPDATE OR IGNORE {table} SET pairing_code = ? WHERE pairing_code = ?",
                                    (new_code, old))
                    moved += cur.rowcount or 0
                except Exception:
                    pass
    return moved


# ---- Live Activities -----------------------------------------------------------------------------

# The row key of a phone's one visit activity (1.38.0); older rows are keyed by camera.
LA_VISIT = "_visit"

def set_la_start_token(device_token: str, start_token: str, environment: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO la_start_tokens(device_token, start_token, environment, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(device_token) DO UPDATE SET start_token=excluded.start_token, "
            "environment=excluded.environment, updated_at=excluded.updated_at",
            (device_token, start_token, environment, int(time.time())),
        )


def delete_la_start_token(device_token: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM la_start_tokens WHERE device_token=?", (device_token,))
        c.execute("DELETE FROM la_activities WHERE device_token=?", (device_token,))


def la_start_token_for(device_token: str) -> Optional[sqlite3.Row]:
    with _conn() as c:
        return c.execute("SELECT * FROM la_start_tokens WHERE device_token=?", (device_token,)).fetchone()


def la_activity_for(device_token: str, camera: str) -> Optional[sqlite3.Row]:
    with _conn() as c:
        return c.execute("SELECT * FROM la_activities WHERE device_token=? AND camera=?",
                         (device_token, camera)).fetchone()


def touch_la_activity(device_token: str, camera: str, environment: str, when: int, state: str,
                      review_id: str = "") -> None:
    """Record a person alert on this camera for this phone (creates the row on a fresh start) and the
    content it showed, which the sweeper's end push repeats. The review joins the activity's open
    reviews and any pending end is called off: someone is there."""
    with _conn() as c:
        row = c.execute("SELECT open_reviews FROM la_activities WHERE device_token=? AND camera=?",
                        (device_token, camera)).fetchone()
        reviews = _add_review(row["open_reviews"] if row else None, review_id)
        c.execute(
            "INSERT INTO la_activities(device_token, camera, activity_token, environment, last_alert, state, "
            "open_reviews, ending_at) VALUES (?,?,NULL,?,?,?,?,NULL) ON CONFLICT(device_token, camera) DO UPDATE SET "
            "last_alert=excluded.last_alert, state=excluded.state, open_reviews=excluded.open_reviews, ending_at=NULL",
            (device_token, camera, environment, when, state, reviews),
        )


def _reviews(raw: Optional[str]) -> list:
    try:
        value = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return []
    return [r for r in value if isinstance(r, str)] if isinstance(value, list) else []


def _add_review(raw: Optional[str], review_id: str) -> str:
    reviews = _reviews(raw)
    if review_id and review_id not in reviews:
        reviews = (reviews + [review_id])[-20:]
    return json.dumps(reviews)


def _merge_state(raw: Optional[str], **changes) -> str:
    try:
        state = json.loads(raw or "{}")
    except (ValueError, TypeError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    for key, value in changes.items():
        if value is not None:
            state[key] = value
    return json.dumps(state)


def la_present(camera: str, review_id: str, when: int, who: Optional[str] = None) -> int:
    """Someone is there (an alert on `camera`, even one dedup kept off the phones): every visit that
    has been on this camera (and a 1.37.0 activity for it) stays up and counts this review as open;
    a name learned now is kept for the card. Returns rows touched."""
    with _conn() as c:
        rows = c.execute("SELECT device_token, camera, open_reviews, state FROM la_activities "
                         "WHERE camera=? OR camera=?", (camera, LA_VISIT)).fetchall()
        # A visit counts presence only from cameras it has already been on: kids in the backyard for
        # an hour must not hold up a doorbell visit's card (or a card on a phone that mutes the
        # backyard). A delivered alert on a new camera extends the visit through its own path.
        rows = [r for r in rows if r["camera"] != LA_VISIT
                or camera in (json.loads(r["state"] or "{}").get("cameras") or [])]
        for row in rows:
            c.execute("UPDATE la_activities SET open_reviews=?, ending_at=NULL, last_alert=MAX(last_alert, ?), "
                      "state=? WHERE device_token=? AND camera=?",
                      (_add_review(row["open_reviews"], review_id), when,
                       _merge_state(row["state"], who=who) if who else row["state"],
                       row["device_token"], row["camera"]))
        return len(rows)


def la_review_closed(review_id: str, end_at: int, who: Optional[str] = None,
                     summary: Optional[str] = None) -> int:
    """A review finished (its final). Review ids are unique across cameras, so every activity that
    holds it lets go of it; one with nothing else open is set to end at `end_at`, keeping what the
    goodbye says (who, the AI line if the final had one). Returns how many were set to end."""
    ending = 0
    with _conn() as c:
        rows = c.execute("SELECT device_token, camera, open_reviews, state FROM la_activities").fetchall()
        for row in rows:
            reviews = _reviews(row["open_reviews"])
            if review_id not in reviews:
                continue
            reviews.remove(review_id)
            if reviews:
                c.execute("UPDATE la_activities SET open_reviews=?, state=? WHERE device_token=? AND camera=?",
                          (json.dumps(reviews), _merge_state(row["state"], who=who),
                           row["device_token"], row["camera"]))
            else:
                state = _merge_state(row["state"], who=who, summary=summary or "")
                c.execute("UPDATE la_activities SET open_reviews='[]', ending_at=?, state=? "
                          "WHERE device_token=? AND camera=?", (end_at, state, row["device_token"], row["camera"]))
                ending += 1
    return ending


def la_activity_reported(device_token: str, camera: str) -> Optional[sqlite3.Row]:
    """The row a phone's report about its activity for `camera` belongs to: that camera's own
    (1.37.0), else the phone's visit (whose activity names the camera it started on)."""
    with _conn() as c:
        return (c.execute("SELECT * FROM la_activities WHERE device_token=? AND camera=?",
                          (device_token, camera)).fetchone()
                or c.execute("SELECT * FROM la_activities WHERE device_token=? AND camera=?",
                             (device_token, LA_VISIT)).fetchone())


def la_visits_with_tokens() -> list[sqlite3.Row]:
    with _conn() as c:
        return c.execute("SELECT * FROM la_activities WHERE camera=? AND activity_token IS NOT NULL",
                         (LA_VISIT,)).fetchall()


def la_set_state(device_token: str, camera: str, state: str) -> None:
    with _conn() as c:
        c.execute("UPDATE la_activities SET state=? WHERE device_token=? AND camera=?", (state, device_token, camera))


def la_due_activities(now: int, oldest_alert: int, oldest_open: Optional[int] = None) -> list[sqlite3.Row]:
    """Activities to end now: everyone left (ending_at passed), or the backstop: quiet since
    `oldest_alert` with nothing open, or since `oldest_open` even with a review still open (a final
    that never came)."""
    oldest_open = oldest_alert if oldest_open is None else oldest_open
    with _conn() as c:
        return c.execute(
            "SELECT * FROM la_activities WHERE (ending_at IS NOT NULL AND ending_at <= ?) "
            "OR (last_alert <= ? AND (open_reviews IS NULL OR open_reviews IN ('', '[]'))) "
            "OR last_alert <= ?", (now, oldest_alert, oldest_open)).fetchall()


def la_quiet_activities(last_alert_before: int) -> list[sqlite3.Row]:
    with _conn() as c:
        return c.execute("SELECT * FROM la_activities WHERE last_alert <= ?", (last_alert_before,)).fetchall()


def set_la_activity_token(device_token: str, camera: str, activity_token: str, environment: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO la_activities(device_token, camera, activity_token, environment, last_alert) "
            "VALUES (?,?,?,?,?) ON CONFLICT(device_token, camera) DO UPDATE SET "
            "activity_token=excluded.activity_token, environment=excluded.environment",
            (device_token, camera, activity_token, environment, int(time.time())),
        )


def delete_la_activity(device_token: str, camera: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM la_activities WHERE device_token=? AND camera=?", (device_token, camera))


# ---- per-review push log (1.31.0) --------------------------------------------

# Identifies THIS relay process in an in-flight claim. A claim left 'sending' by another boot was
# orphaned by a relay that died between claiming and hearing back from APNs (an add-on restart or
# update mid-alert): nothing will ever release it, and honouring it would turn every retry of that
# alert into "already sent" — a missed alert. Such a claim is taken over at once.
BOOT_ID = uuid.uuid4().hex[:12]
# A claim held this long by THIS process is stuck, not in flight (a send is bounded by the APNs
# client's timeouts, well under a minute).
SENDING_STALE_S = 120.0


def claim_push(review_id: str, device_token: str, phase: str, content_hash: str) -> str:
    """Atomically reserve (review, phone, phase) before sending. Returns:
      'claimed' — the caller sends, then calls mark_push_sent (or release_push on failure);
      'sent'    — this phone already has it: skip;
      'busy'    — another request is sending it right now: skip, but tell the caller to retry (that
                  send may still fail, and its own caller may have given up waiting for it)."""
    now = time.time()
    mine = f"sending:{BOOT_ID}"
    with _conn() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO push_log(review_id, device_token, phase, content_hash, ts, state) "
            "VALUES(?,?,?,?,?,?)", (review_id, device_token, phase, content_hash, now, mine))
        if cur.rowcount == 1:
            return "claimed"
        cur = c.execute(
            "UPDATE push_log SET content_hash = ?, ts = ?, state = ? "
            "WHERE review_id = ? AND device_token = ? AND phase = ? AND state LIKE 'sending:%' "
            "AND (state != ? OR ts < ?)",
            (content_hash, now, mine, review_id, device_token, phase, mine, now - SENDING_STALE_S))
        if cur.rowcount == 1:
            return "claimed"
        row = c.execute("SELECT state FROM push_log WHERE review_id = ? AND device_token = ? AND phase = ?",
                        (review_id, device_token, phase)).fetchone()
        return "busy" if row and str(row["state"]).startswith("sending:") else "sent"


def mark_push_sent(review_id: str, device_token: str, phase: str) -> None:
    with _conn() as c:
        c.execute("UPDATE push_log SET state = 'sent' WHERE review_id = ? AND device_token = ? AND phase = ?",
                  (review_id, device_token, phase))


def release_push(review_id: str, device_token: str, phase: str) -> None:
    """Give back an in-flight claim after a failed send. Never deletes a delivered row."""
    with _conn() as c:
        c.execute("DELETE FROM push_log WHERE review_id = ? AND device_token = ? AND phase = ? "
                  "AND state LIKE 'sending:%'", (review_id, device_token, phase))


def pushes_for(review_id: str, device_token: str) -> list[sqlite3.Row]:
    """What this phone already got for this review, oldest first."""
    with _conn() as c:
        return c.execute(
            "SELECT phase, content_hash, ts FROM push_log WHERE review_id = ? AND device_token = ? "
            "ORDER BY ts", (review_id, device_token)).fetchall()


def prune_push_log(before_ts: float) -> None:
    with _conn() as c:
        c.execute("DELETE FROM push_log WHERE ts < ?", (before_ts,))
