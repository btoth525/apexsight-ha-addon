"""ApexSight push relay — FastAPI app.

Public API (called by the iOS app + the Home Assistant bridge addon):
  POST /v1/register    — an iPhone registers its APNs device token + pairing code
  POST /v1/unregister  — remove a device token
  POST /v1/notify      — a household's HA bridge forwards a Frigate alert
  GET  /healthz        — liveness probe

Admin web GUI (browser, password-protected): mounted at /admin — upload the
.p8, set Key/Team/Bundle IDs, view devices, send a test push.
"""
import asyncio
import datetime
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import tempfile
import time
import urllib.parse
from collections import defaultdict, deque
from pathlib import Path
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from . import apns, aqara_talk, config, db, doorbell, gate, liveactivity, ptz, recap, render, turn
from .admin import router as admin_router

# Read from the add-on env (run.sh) — used by the daily-recap scheduler.
PAIRING_CODE = os.environ.get("PAIRING_CODE", "").upper().strip()
# Codes being retired. During a rotation the phones still carry the old code until they update,
# so an old code is accepted as an ALIAS of the current one — everything it registers or reads
# lands under PAIRING_CODE. Empty this option once every phone runs the new build.
LEGACY_PAIRING_CODES = {
    c.strip().upper() for c in os.environ.get("LEGACY_PAIRING_CODES", "").split(",") if c.strip()
} - {PAIRING_CODE}


def _canonical_code(code: str) -> str:
    """Normalize a client's pairing code, mapping a retired code onto the current one."""
    code = (code or "").upper().strip()
    return PAIRING_CODE if PAIRING_CODE and code in LEGACY_PAIRING_CODES else code


def _is_household(code: str) -> bool:
    """This relay serves one household when PAIRING_CODE is set: only its code may register a phone
    or send an alert (1.40.0). Before, any code registered a phone, and a phone under a made-up code
    was all `/v1/notify` checked, so anyone on the internet could push to it and, through the Live
    Activity hook, rewrite the household's visit card ("Mallory · Doorbell"). Without PAIRING_CODE
    (a multi-household relay) every code is its own household, as before."""
    if not PAIRING_CODE:
        return True
    return hmac.compare_digest(_canonical_code(code).encode(), PAIRING_CODE.encode())


class _RedactPairingCode(logging.Filter):
    """The access log printed every request URL, and GETs carry `?pairing_code=` (the app's mode
    poll, the bridge's every 30 s): the code that can snooze, disarm and fire the siren sat in plain
    text in the add-on log. Blank it before the line is written."""
    _pattern = re.compile(r"(pairing_code=)[^&\s\"']+", re.IGNORECASE)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self._pattern.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = self._pattern.sub(r"\1***", record.msg)
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactPairingCode())

# GET /v1/mode exposes live house occupancy (home/away), armed_by, and the camera roster — a
# burglary-timing oracle if left open. Gating it requires that every caller sends the pairing code;
# the app does, but OLD app builds' widget/silent-push fetch does not, so enabling this is DEPLOY-
# COUPLED: turn it on only after the app build that teaches SharedHouseModeFetch to send the code is
# on every phone, or the Lock Screen widget's mode goes blank. Default off so deploying the relay is
# always safe; flip REQUIRE_MODE_CODE=true once the app has shipped.
# 1.40.0: ON by default. Every app build in the house sends the code (builds 300+), and the bridge does
# now too; set REQUIRE_MODE_CODE=false only to serve an old build's widget.
REQUIRE_MODE_CODE = os.environ.get("REQUIRE_MODE_CODE", "true").strip().lower() in ("1", "true", "yes", "on")

# --- Doorpanel: pair each response clip with its on-screen takeover ------------------------------
# The add-on runs inside HA (homeassistant_api: true), so it can press the ESPHome Doorpanel's
# button entities via the Supervisor core API. Playing one of these saved clips ALSO flips the
# matching panel screen, so a single tap in the app's soundboard gives screen + voice together.
HA_CORE_URL = "http://supervisor/core"
SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "").strip()
PANEL_SCREEN_FOR_SLUG = {
    "recorded-warning":            "button.door_panel_no_soliciting",
    "not-interested":              "button.door_panel_no_soliciting",
    "you-were-warned":             "button.door_panel_no_soliciting",
    "nice-try":                    "button.door_panel_no_soliciting",
    "be-right-there":              "button.door_panel_screen_be_right_there",
    "leave-it-at-the-door-please": "button.door_panel_screen_leave_package",
    "thanks-delivery":             "button.door_panel_screen_thanks_delivery",
    # Halloween soundboard clips: the app's soundboard (and HA's say buttons) flip the matching
    # panel screen too, so the HA combo scripts send voice only and never double-fire the screen.
    # NEVER map halloween-ring-*: those play on a doorbell RING, and the panel already owns the
    # ring screen; a mapped ring slug would yank it off the ring takeover. A screen button that
    # does not exist yet just makes the best-effort press a no-op.
    "halloween-no-soliciting":     "button.door_panel_no_soliciting",
    "halloween-be-right-there":    "button.door_panel_screen_be_right_there",
    "halloween-leave-package":     "button.door_panel_screen_leave_package",
    "halloween-thanks-delivery":   "button.door_panel_screen_thanks_delivery",
    "halloween-trick-or-treat":    "button.door_panel_screen_trick_or_treat",
    "halloween-candy-bowl":        "button.door_panel_screen_trick_or_treat",
    "halloween-scare":             "button.door_panel_screen_halloween_scare",
    # Christmas (Santa) soundboard clips, same rule: never map xmas-ring-* (the panel owns the ring).
    "xmas-no-soliciting":          "button.door_panel_no_soliciting",
    "xmas-be-right-there":         "button.door_panel_screen_be_right_there",
    "xmas-leave-package":          "button.door_panel_screen_leave_package",
    "xmas-thanks-delivery":        "button.door_panel_screen_thanks_delivery",
    "xmas-merry-christmas":        "button.door_panel_screen_merry_christmas",
    "xmas-ho-ho-ho":               "button.door_panel_screen_ho_ho_ho",
}


async def _fire_panel_screen(slug: str) -> None:
    """Best-effort: press the Doorpanel button mapped to this clip so the on-panel screen matches
    the spoken clip. Silent no-op when the slug isn't mapped or there's no Supervisor token."""
    entity = PANEL_SCREEN_FOR_SLUG.get((slug or "").strip())
    if not entity or not SUPERVISOR_TOKEN:
        return
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            await client.post(
                f"{HA_CORE_URL}/api/services/button/press",
                headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"},
                json={"entity_id": entity},
            )
    except Exception as exc:  # never let a panel hiccup block the doorbell voice
        print(f"doorpanel screen fire failed for {slug!r}: {exc}", flush=True)


# Driveway deterrent: the app taps a button, the relay fires the matching HA webhook LOCALLY via the
# Supervisor core proxy (same mechanism as _fire_panel_screen). The webhook IDs never leave the relay,
# and the app only needs the household pairing code it already has — no HA URL/token on the phone.
# IDs come from the add-on options, never the repo: they are the only secret on those webhooks,
# and this repo is public. An action with no ID configured answers 503 instead of firing.
_DETERRENT_WEBHOOKS = {
    action: os.environ.get(env, "").strip()
    for action, env in (
        ("cop_lights", "WEBHOOK_COP_LIGHTS"),
        ("siren", "WEBHOOK_SIREN"),
        ("voice", "WEBHOOK_VOICE"),
        ("lights_siren", "WEBHOOK_LIGHTS_SIREN"),
        ("deterrent", "WEBHOOK_DETERRENT"),
    )
}
# Allowlist the clip filename — it reaches ffmpeg server-side, so never forward an arbitrary string.
_DETERRENT_CLIPS = {
    "warning_short_christopher.mp3",
    "warning_medium_christopher.mp3",
    "warning_christopher.mp3",
    "warning_guy.mp3",
}

app = FastAPI(title="ApexSight Push Relay", docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=config.session_secret(), https_only=False)

# Bound request bodies. Sits above the 8 MB soundboard-clip cap (doorbell.MAX_CLIP_BYTES) so
# talkback still works, while stopping the JSON endpoints (/v1/notify, /v1/style, /v1/device-prefs…)
# from parsing/persisting an unbounded body. Content-Length is absent under chunked transfer-
# encoding, so this is a coarse first line of defense, not a hard limit — the clip path keeps its
# own streaming size check in _read_clip().
_MAX_BODY_BYTES = 16 * 1024 * 1024


@app.middleware("http")
async def _limit_body_size(request: Request, call_next):
    cl = request.headers.get("content-length")
    if cl:
        try:
            too_big = int(cl) > _MAX_BODY_BYTES
        except ValueError:
            return JSONResponse({"detail": "invalid content-length"}, status_code=400)
        if too_big:
            return JSONResponse({"detail": "request body too large"}, status_code=413)
    return await call_next(request)

_static_dir = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=_static_dir), name="static")
app.include_router(admin_router)


@app.on_event("startup")
async def _startup() -> None:
    db.init()
    moved = db.migrate_pairing_codes(LEGACY_PAIRING_CODES, PAIRING_CODE)
    if LEGACY_PAIRING_CODES:
        print(f"[pairing] {len(LEGACY_PAIRING_CODES)} retired code(s) accepted as aliases; moved {moved} row(s)", flush=True)
    asyncio.create_task(_recap_scheduler())
    _keep(asyncio.create_task(liveactivity.sweeper()))


# Fire-and-forget tasks need a strong reference or the loop may garbage-collect them mid-flight.
_background_tasks: set = set()


def _keep(task: "asyncio.Task") -> "asyncio.Task":
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


# ---- daily recap scheduler --------------------------------------------------

async def _recap_scheduler() -> None:
    """Once a minute, send the household's daily recap if it's due and not yet sent
    today — so the daily summary arrives reliably even with the app fully closed."""
    prune_tick = 0
    while True:
        prune_tick = await _scheduler_pass(prune_tick)
        await asyncio.sleep(60)


async def _scheduler_pass(prune_tick: int) -> int:
    """One minute of the scheduler: the summaries, then (~hourly) the table pruning. Separate guards:
    a summary that raises every minute (a bad stored config, a DB hiccup) used to skip the prune with
    it, and both recap_events and push_log then grew without bound."""
    try:
        await _maybe_send_recap()
    except Exception as exc:
        print("[recap] error:", exc, flush=True)
    # Prune old recap rows on a fixed cadence REGARDLESS of whether the recap is enabled.
    # The bridge records every event into recap_events unconditionally, but the prune inside
    # _maybe_send_recap only runs after its enabled/configured/time early-returns — so a
    # household that never enables the recap (or hasn't set up APNs) grew the table forever.
    prune_tick += 1
    if prune_tick % 60 == 1:   # ~hourly
        try:
            db.prune_recap_events(time.time() - 2 * 86_400)   # keep ~2 days
            db.prune_push_log(time.time() - 2 * 86_400)
        except Exception as exc:
            print("[recap] prune error:", exc, flush=True)
    return prune_tick


async def _maybe_send_recap() -> None:
    if not PAIRING_CODE or not apns.is_configured():
        return
    raw = db.get_config(f"recap:{PAIRING_CODE}")
    if not raw:
        return
    try:
        cfg = json.loads(raw)
    except json.JSONDecodeError:
        return
    if not db.devices_for(PAIRING_CODE):
        return

    # The app syncs the user's UTC offset (seconds) so we evaluate "their" time
    # without needing a tz database in the container.
    tz = datetime.timezone(datetime.timedelta(seconds=int(cfg.get("tz_offset", 0))))
    now = datetime.datetime.now(tz)
    today = now.strftime("%Y-%m-%d")
    if cfg.get("morning_enabled"):
        await _maybe_send_morning(cfg, tz, now, today)
    if not cfg.get("enabled"):
        return

    # Catch-up safety net: a large mid-day tz_offset change (travel) can jump `today` forward
    # across midnight before the PREVIOUS day's target hour was ever reached. Without this, the
    # scheduler starts evaluating the new date immediately and never notices — it only ever
    # compares against "today", so that day's recap is silently skipped forever. Detect a date we
    # last checked but never actually sent, and send a best-effort catch-up for it first.
    # Only for the day just before today (1.31.1): the date we last checked is NOT a day that was
    # missed if it is older than that — it is the day the recap was switched off (re-enabling it a
    # week later sent a "Your Day" at once, built from the last 24 h and filed under that old date)
    # or the start of a multi-day relay outage.
    last_checked = db.get_config(f"recap_last_checked:{PAIRING_CODE}")
    yesterday = (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    if (last_checked and last_checked != today and last_checked == yesterday
            and db.get_config(f"recap_sent:{PAIRING_CODE}") != last_checked):
        catchup_rows = db.recap_events_between(PAIRING_CODE, now.timestamp() - 86_400, now.timestamp())
        catchup_title, catchup_body = recap.format_recap(catchup_rows)
        catchup_payload = apns.build_payload(title=catchup_title, body=catchup_body, apex_url="apex://recap")
        catchup_result = await apns.deliver_to_pairing(PAIRING_CODE, catchup_payload, collapse_id=f"recap-{last_checked}")
        if catchup_result.get("sent", 0) > 0:
            db.set_config(f"recap_sent:{PAIRING_CODE}", last_checked)
            print(f"[recap] catch-up recap for skipped day {last_checked}: {catchup_result.get('sent', 0)} sent", flush=True)
    db.set_config(f"recap_last_checked:{PAIRING_CODE}", today)

    if db.get_config(f"recap_sent:{PAIRING_CODE}") == today:
        return
    target = int(cfg.get("hour", 21)) * 60 + int(cfg.get("minute", 0))
    if (now.hour * 60 + now.minute) < target:
        return

    # Build from the events the bridge accumulated off MQTT today (no Frigate query).
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = db.recap_events_between(PAIRING_CODE, midnight.timestamp(), now.timestamp())
    title, body = recap.format_recap(rows)
    payload = apns.build_payload(title=title, body=body, apex_url="apex://recap")
    result = await apns.deliver_to_pairing(PAIRING_CODE, payload, collapse_id=f"recap-{today}")
    # Only mark the day done if at least one phone actually got it — otherwise a transient APNs
    # outage at the scheduled minute would silently skip the recap for the whole day.
    if result.get("sent", 0) > 0:
        db.set_config(f"recap_sent:{PAIRING_CODE}", today)
    db.prune_recap_events(midnight.timestamp() - 2 * 86_400)   # keep ~2 days of history
    print(f"[recap] daily recap to {PAIRING_CODE} for {today}: {result.get('sent', 0)} sent, {len(rows)} events", flush=True)


async def _maybe_send_morning(cfg: dict, tz: datetime.tzinfo, now: datetime.datetime, today: str) -> None:
    """The morning brief: what happened overnight (9 PM until now), once a day at the chosen time.
    Only on the day itself: a relay that was down at 7 AM doesn't send "overnight" at 3 PM."""
    if db.get_config(f"brief_sent:{PAIRING_CODE}") == today:
        return
    target = int(cfg.get("morning_hour", 7)) * 60 + int(cfg.get("morning_minute", 0))
    minutes = now.hour * 60 + now.minute
    if minutes < target or minutes > target + 180:
        return
    evening = (now - datetime.timedelta(days=1)).replace(hour=21, minute=0, second=0, microsecond=0)
    rows = db.recap_events_between(PAIRING_CODE, evening.timestamp(), now.timestamp())
    title, body = recap.format_morning(rows, tz)
    payload = apns.build_payload(title=title, body=body, apex_url="apex://activity")
    result = await apns.deliver_to_pairing(PAIRING_CODE, payload, collapse_id=f"brief-{today}")
    if result.get("sent", 0) > 0:
        db.set_config(f"brief_sent:{PAIRING_CODE}", today)
    print(f"[recap] morning brief to {PAIRING_CODE} for {today}: {result.get('sent', 0)} sent, {len(rows)} events", flush=True)


# ---- naive per-IP rate limiting --------------------------------------------

_hits: dict[str, deque] = defaultdict(deque)


from .net_trust import is_trusted_proxy as _from_trusted_proxy, real_ip as _real_ip
# ^ shared with admin.py (see net_trust.py) so the login lockout and the rate limiter can never
# drift apart on what counts as a trusted proxy — aliased under the old names since tests and the
# rest of this file already refer to them as _from_trusted_proxy/_real_ip.


def _is_inhouse_bridge(request: Request) -> bool:
    """The same-host HA bridge: a loopback socket peer with NO forwarding header. It's the only
    caller exempt from rate limiting and the play-url SSRF guard (it legitimately plays LAN-hosted
    Home Assistant TTS). Everything else — tunnel app traffic, and any request that somehow arrives
    directly — is treated as untrusted and gets both guards."""
    if request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for"):
        return False
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "localhost")


def _reject_internal_host(url: str) -> None:
    """SSRF guard for the (pairing-code-gated) play-url endpoint when called from outside: reject a
    URL whose host resolves to a private / loopback / link-local address, so an external party can't
    pivot the relay's ffmpeg into the home network. The in-house bridge is exempt (it legitimately
    plays LAN-hosted Home Assistant TTS)."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not host or host in ("localhost", "supervisor") or host.endswith(".local"):
        raise HTTPException(status_code=400, detail="url host not allowed")
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        raise HTTPException(status_code=400, detail="url host does not resolve")
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise HTTPException(status_code=400, detail="url resolves to a private address")


# ---- Per-phone keys (1.43.0) ---------------------------------------------------------------------
# One pairing code, built into the app, used to be the only thing between the internet and the
# siren, the door speaker, disarm and snooze. Each phone now also has its OWN key: issued once
# (`/v1/device/enroll`), kept in that phone's Keychain, sent as `X-Device-Key` on every call, stored
# here only as a hash, and revocable per phone from the admin page.
#
# REQUIRE_DEVICE_KEY (add-on option, default off) is the switch: off, calls without a key still work
# and are counted (the admin page shows them), so it can be turned on only once every phone sends
# one. On, every /v1 call from outside needs a valid key, and a phone that registers for the first
# time waits for approval on the admin page before it gets any alert.
REQUIRE_DEVICE_KEY = os.environ.get("REQUIRE_DEVICE_KEY", "").strip().lower() in ("1", "true", "yes", "on")
# Reachable without a key: joining, and the admin pages (their own login).
_KEYLESS_PATHS = {"/v1/register", "/v1/device/enroll"}
_keyless_calls: dict = {}       # path -> [count, last seen]: who still calls without a key


def _key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _device_from_key(request: Request) -> Optional[str]:
    key = (request.headers.get("x-device-key") or "").strip()
    if len(key) < 32:
        return None
    try:
        return db.device_for_key(_key_hash(key))
    except Exception:  # noqa: BLE001 — a DB hiccup must not turn into a lockout while keys are optional
        return None


@app.middleware("http")
async def device_key_gate(request: Request, call_next):
    path = request.url.path
    if path.startswith("/v1/") and not _is_inhouse_bridge(request):
        device = _device_from_key(request)
        request.state.device_token = device
        if device is None and path not in _KEYLESS_PATHS:
            if REQUIRE_DEVICE_KEY:
                return JSONResponse(status_code=401, content={"detail": "device key required"})
            entry = _keyless_calls.setdefault(path if len(_keyless_calls) < 200 else "(other)", [0, 0.0])
            entry[0] += 1
            entry[1] = time.time()
    return await call_next(request)


def rate_limit(request: Request) -> None:
    # Never throttle the in-house bridge — it must always deliver.
    if _is_inhouse_bridge(request):
        return
    ip = _real_ip(request)
    now = time.time()
    window = _hits[ip]
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= config.RATE_LIMIT_PER_MINUTE:
        raise HTTPException(status_code=429, detail="rate limit exceeded")
    window.append(now)
    # Opportunistically evict drained buckets so a stream of distinct source IPs (each a fresh
    # cf-connecting-ip from internet scan traffic) can't grow _hits without bound over the process
    # lifetime. Only sweeps once the dict is large, so it's cheap on the hot path. This endpoint
    # runs in FastAPI's threadpool (many concurrent workers) — snapshot with list(...) before
    # iterating, else another request's `_hits[ip]` defaultdict auto-vivify can mutate the dict
    # mid-iteration ("dictionary changed size during iteration"). `.pop(key, None)` instead of
    # `del` so a concurrent sweep that already evicted the same key can't KeyError either.
    if len(_hits) > 512:
        for stale in [k for k, w in list(_hits.items()) if not w or now - w[-1] > 60]:
            _hits.pop(stale, None)


# Pan/tilt joystick traffic (1.32.0). A held stick re-sends its velocity a few times a second as a
# dead-man heartbeat, which the general 120/min would cut off a minute into a pan. Its own bucket,
# still bounded, so the joystick can't starve or be starved by everything else.
PTZ_RATE_LIMIT_PER_MINUTE = 900
_ptz_hits: dict = defaultdict(deque)


def ptz_rate_limit(request: Request) -> None:
    ip = _real_ip(request)
    now = time.time()
    window = _ptz_hits[ip]
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= PTZ_RATE_LIMIT_PER_MINUTE:
        raise HTTPException(status_code=429, detail="rate limit exceeded")
    window.append(now)
    if len(_ptz_hits) > 256:
        for stale in [k for k, w in list(_ptz_hits.items()) if not w or now - w[-1] > 60]:
            _ptz_hits.pop(stale, None)

# ---- request models ---------------------------------------------------------

class RegisterIn(BaseModel):
    device_token: str = Field(min_length=32)
    pairing_code: str = Field(min_length=4, max_length=64)
    environment: str = "production"      # "production" | "sandbox"
    platform: str = "ios"
    device_name: str = ""                # user-set phone name → per-phone HA entity (see bridge)


class UnregisterIn(BaseModel):
    device_token: str


class RegisterVoIPIn(BaseModel):
    voip_token: str = Field(min_length=32)
    pairing_code: str = Field(min_length=4, max_length=64)
    environment: str = "production"
    device_name: str = ""                # so a ring is attributable to a PHONE, not to a hex blob


class DoorbellRingIn(BaseModel):
    pairing_code: str = ""
    camera: str = "doorbell"


class TurnCredentialsIn(BaseModel):
    pairing_code: str = ""


class TestIn(BaseModel):
    device_token: str
    environment: str = "production"


class NotifyIn(BaseModel):
    pairing_code: str
    title: str
    body: str = ""
    camera: str = ""
    review_id: str = ""
    apex_url: str = ""
    snapshot_url: str = ""
    thumbnail_url: str = ""
    snapshot_path: str = ""
    frigate_token: str = ""
    collapse_id: str = ""
    silent: bool = False
    is_description: bool = False   # follow-up carrying the GenAI description; obeys per-camera opt-out
    announce: bool = False   # read aloud via iOS Announce Notifications (CarPlay), no second buzz
    # Raw event fields — when present the relay renders title/body/media itself
    # using the household's saved style (set via /v1/style), so the in-app GUI
    # controls even app-closed notifications.
    camera_name: str = ""
    labels: list[str] = []
    sub_labels: list[str] = []
    zones: list[str] = []
    score: Optional[float] = None
    severity: str = ""
    detection_id: str = ""
    frigate_base_url: str = ""
    recognized_license_plate: str = ""
    stage: str = ""
    # Frigate 0.18 review-summary fields, carried on the follow-up push so the notification
    # the user is LEFT with describes what actually happened rather than "Person — Doorbell".
    ai_title: str = ""
    ai_summary: str = ""
    ai_concerns: str = ""
    threat_level: int = 0
    # Smart alerts (1.31.0): "package_pickup" | "vehicle_presence" | "loitering". The bridge writes
    # the finished words and media, so a kind skips the style re-render, the duplicate-review dedup
    # and the Live Activity — but rides every gate (household, per-device mutes, quiet hours).
    kind: str = ""
    time_sensitive: bool = False


class DoorbellPlayIn(BaseModel):
    pairing_code: str = ""
    slug: str = Field(min_length=1, max_length=64)   # which saved talkback preset to play/delete


class DoorbellUrlIn(BaseModel):
    pairing_code: str = ""
    url: str = Field(min_length=8, max_length=2048)  # http(s)/rtsp audio URL to play at the door


class DoorbellTalkLiveIn(BaseModel):
    pairing_code: str = ""


class AICamerasIn(BaseModel):
    pairing_code: str
    disabled: list[str] = []   # cameras the user turned AI descriptions OFF for (default: all on)


class MutedCamerasIn(BaseModel):
    pairing_code: str
    muted: list[str] = []   # cameras the user turned notifications OFF for entirely (default: all on)


class RadarIn(BaseModel):
    pairing_code: str = ""
    config: dict = {}


class DevicePrefsIn(BaseModel):
    device_token: str = Field(min_length=8)
    pairing_code: str = ""
    device_name: str = ""   # optional; keeps the per-phone HA entity name fresh on the 15s foreground sync
    # Soft-only notification prefs for THIS device: cameras_disabled / objects_disabled /
    # zones_disabled / camera_snoozes / quiet_hours{enabled,start,end} / tz_offset / triggers.
    # NEVER disarmed or global snoozed_until — those stay real-time household state (see gate.py).
    # None (absent) means "don't touch the stored blob" — the Focus filter posts only the field
    # below, and must not wipe soft prefs it has no way to reconstruct.
    prefs: dict | None = None
    # Per-device iOS Focus mute (epoch; 0 = not muted). Personal to ONE phone by design — a Focus
    # is a property of a person's device, so it must never ride the household gate. None (absent)
    # means "don't touch", so a soft-prefs sync from an older build can't clear a live Focus mute.
    focus_snoozed_until: float | None = None


class FocusMuteIn(BaseModel):
    device_token: str = Field(min_length=8)
    pairing_code: str = ""
    until: float = 0.0   # epoch seconds; 0 = Focus ended, alerts resume for this device


class ModeIn(BaseModel):
    # The house mode (home / night / away) — synced from HA on Alarmo state change. Drives the
    # house-level camera filter in /v1/notify (see gate.MODE_MUTES).
    mode: str = ""
    pairing_code: str = ""


class SetModeIn(BaseModel):
    # The app REQUESTS a house mode change (arm/disarm). Routed to HA (which arms Alarmo) via the
    # bridge. Arming rides the pairing code; DISARM (mode=home) must carry the Alarmo `code`, which
    # HA/Alarmo validates server-side — so a leaked pairing code alone can never drop the alarm.
    mode: str
    device_token: str = ""
    pairing_code: str = ""
    code: str = ""   # Alarmo code; required to disarm. Forwarded to HA→Alarmo, never validated here.


class ModeMapIn(BaseModel):
    # The household's per-mode camera alert matrix, edited in the app (Settings → Notifications →
    # House Mode Alerts). `mutes` = {mode: [cameras muted in that mode]}; `cameras` = the full roster
    # the app saw (lets the bridge turn the UNMUTED cameras' Frigate switches back ON). Household-
    # wide: one map for every phone on the pairing code. `reset:true` restores built-in defaults.
    pairing_code: str
    mutes: dict = {}
    cameras: list = []
    by: str = ""
    reset: bool = False


class StyleIn(BaseModel):
    pairing_code: str
    style: dict


class GateIn(BaseModel):
    pairing_code: str
    disarmed: bool = False
    snoozed_until: float = 0.0   # epoch seconds; 0 = not snoozed
    # Who silenced the household, for the app's banner. A household snooze can be set from any
    # phone, a widget, Siri, the watch or CarPlay, and until this was recorded there was no way
    # to tell which — "why did notifications stop?" took a forensic session to answer.
    by: str = ""


class RecapIn(BaseModel):
    pairing_code: str
    enabled: bool = False
    hour: int = 21
    minute: int = 0
    tz_offset: int = 0           # seconds from GMT, so the relay sends at the user's local time
    morning_enabled: bool = False
    morning_hour: int = 7
    morning_minute: int = 0


# ---- public API -------------------------------------------------------------

@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True, "apns_configured": apns.is_configured(), "devices": db.device_count()}


@app.get("/")
def root() -> RedirectResponse:
    return RedirectResponse(url="/admin")


@app.post("/v1/register")
def register(request: Request, body: RegisterIn, _: None = Depends(rate_limit)) -> dict:
    if not _is_household(body.pairing_code):
        raise HTTPException(status_code=403, detail="bad pairing code")
    env = body.environment if body.environment in ("production", "sandbox") else "production"
    known = db.device_known(body.device_token)
    # A phone whose push token changed (iOS rotates them) proves itself with its key: the key, and
    # its place in the household, move to the new token.
    holder = getattr(request.state, "device_token", None)
    db.upsert_device(
        body.device_token, _canonical_code(body.pairing_code), env, body.platform,
        device_name=(body.device_name or "").strip()[:64],
    )
    approved = True
    if known is None:
        if holder and holder != body.device_token:
            db.move_device_key(holder, body.device_token)
            db.delete_device(holder)
        elif REQUIRE_DEVICE_KEY:
            # A phone nobody has seen before: it waits, and gets nothing, until it is approved.
            db.set_device_approved(body.device_token, False)
            approved = False
            print(f"[keys] new phone {body.device_token[:8]}… ({(body.device_name or '').strip()[:32]!r}) "
                  "is waiting for approval on the admin page", flush=True)
    elif not known["approved"]:
        approved = False
    return {"ok": True, "pairing_code": _canonical_code(body.pairing_code), "approved": approved}


class EnrollIn(BaseModel):
    pairing_code: str = Field(min_length=4, max_length=64)
    device_token: str = Field(min_length=32, max_length=200)


@app.post("/v1/device/enroll")
def device_enroll(request: Request, body: EnrollIn, _: None = Depends(rate_limit)) -> dict:
    """Issue this phone its own key. Once: a phone that already has one must present it to get a new
    one (so the pairing code plus a phone's push token is not enough to take its key over). A lost
    key is reset from the admin page."""
    if not _is_household(body.pairing_code):
        raise HTTPException(status_code=403, detail="bad pairing code")
    known = db.device_known(body.device_token)
    if known is None:
        raise HTTPException(status_code=404, detail="device not registered")
    if not known["approved"]:
        raise HTTPException(status_code=403, detail="waiting for approval")
    if db.key_hash_for(body.device_token) and getattr(request.state, "device_token", None) != body.device_token:
        raise HTTPException(status_code=409, detail="already enrolled")
    key = secrets.token_hex(32)
    db.set_device_key(body.device_token, _key_hash(key))
    print(f"[keys] {body.device_token[:8]}… has its own key now", flush=True)
    return {"ok": True, "device_key": key}


@app.post("/v1/unregister")
def unregister(body: UnregisterIn, _: None = Depends(rate_limit)) -> dict:
    db.delete_device(body.device_token)
    db.delete_la_start_token(body.device_token)
    return {"ok": True}


class LiveActivityRegisterIn(BaseModel):
    pairing_code: str = Field(min_length=4, max_length=64)
    device_token: str = Field(min_length=32, max_length=200)
    start_token: str = Field(default="", max_length=400)   # empty = Live Activities off on this phone
    environment: str = "production"


class LiveActivityTokenIn(BaseModel):
    pairing_code: str = Field(min_length=4, max_length=64)
    device_token: str = Field(min_length=32, max_length=200)
    camera: str = Field(min_length=1, max_length=64)
    activity_token: str = Field(default="", max_length=400)  # empty = that activity ended on the phone
    ended_token: str = Field(default="", max_length=400)     # with an empty one: the token of the one that ended
    ended_visit: float = 0.0                                  # ...and its visit's `arrived` (app build 310+)
    environment: str = "production"


def _require_registered_device(pairing_code: str, device_token: str) -> str:
    code = _require_pairing(pairing_code)
    if not any(row["device_token"] == device_token for row in db.devices_for(code)):
        raise HTTPException(status_code=404, detail="device not registered")
    return code


def _hex_token(token: str) -> str:
    token = token.strip().lower()
    if token and not all(ch in "0123456789abcdef" for ch in token):
        raise HTTPException(status_code=422, detail="token must be hex")
    return token


@app.post("/v1/liveactivity/register")
def liveactivity_register(body: LiveActivityRegisterIn, _: None = Depends(rate_limit)) -> dict:
    """A phone's push-to-start token (or an empty one: the user turned Live Activities off)."""
    _require_registered_device(body.pairing_code, body.device_token)
    env = body.environment if body.environment in ("production", "sandbox") else "production"
    token = _hex_token(body.start_token)
    if token:
        db.set_la_start_token(body.device_token, token, env)
    else:
        db.delete_la_start_token(body.device_token)
    return {"ok": True, "enabled": bool(token)}


@app.post("/v1/liveactivity/activity")
def liveactivity_activity(body: LiveActivityTokenIn, _: None = Depends(rate_limit)) -> dict:
    """The update token of the camera activity a phone is showing (empty: it ended there)."""
    _require_registered_device(body.pairing_code, body.device_token)
    env = body.environment if body.environment in ("production", "sandbox") else "production"
    token = _hex_token(body.activity_token)
    # The phone names the camera its activity started on; since 1.38.0 that activity is its visit.
    row = db.la_activity_reported(body.device_token, body.camera)
    key = row["camera"] if row is not None else db.LA_VISIT
    who = f"{body.device_token[:8]}… {key}"
    if token:
        db.set_la_activity_token(body.device_token, key, token, env)
        print(f"[liveactivity] {who}: phone sent its activity token", flush=True)
        return {"ok": True}
    # An activity ended on the phone. Forget the row only if it is that activity's: a newer one may
    # have started since (the phone reports the end a little after the fact).
    ended = _hex_token(body.ended_token)
    try:
        arrived = float(json.loads(row["state"] or "{}").get("arrived") or 0) if row is not None else 0.0
    except (ValueError, TypeError):
        arrived = 0.0
    if row is None:
        pass
    elif body.ended_visit:
        # The app says WHICH visit's card ended (its arrival time): only that one is forgotten. A late
        # report from the previous card no longer wipes the visit that started since.
        if abs(arrived - body.ended_visit) > 1:
            print(f"[liveactivity] {who}: an older visit's card ended; the current one stays", flush=True)
            return {"ok": True}
        db.delete_la_activity(body.device_token, key)
        print(f"[liveactivity] {who}: ended on the phone", flush=True)
    elif ended:
        if row["activity_token"] != ended:
            print(f"[liveactivity] {who}: an older activity ended; the current one stays", flush=True)
            return {"ok": True}
        db.delete_la_activity(body.device_token, key)
        print(f"[liveactivity] {who}: ended on the phone", flush=True)
    elif (not row["activity_token"] or str(row["activity_token"]).startswith(apns.CHANNEL_PREFIX)
          or (int(time.time()) - int(row["last_alert"]) < 30 and row["ending_at"] is None)):
        # An older app that can't say which card ended: never let it wipe a card it can't be sure of.
        print(f"[liveactivity] {who}: a card ended, but not provably this one; keeping the row", flush=True)
    else:
        db.delete_la_activity(body.device_token, key)
        print(f"[liveactivity] {who}: ended on the phone", flush=True)
    return {"ok": True}


@app.post("/v1/register-voip")
def register_voip(body: RegisterVoIPIn, _: None = Depends(rate_limit)) -> dict:
    """An iPhone registers its PushKit VoIP token so the relay can ring it (CallKit) on a doorbell
    press. Separate from the APNs token — VoIP pushes use a different topic + push type."""
    env = body.environment if body.environment in ("production", "sandbox") else "production"
    db.upsert_voip(body.voip_token, _canonical_code(body.pairing_code), env,
                   device_name=(body.device_name or "").strip()[:64])
    return {"ok": True}


@app.post("/v1/turn-credentials")
async def turn_credentials(body: TurnCredentialsIn, _: None = Depends(rate_limit)) -> list:
    """Mint short-lived Cloudflare TURN ICE servers so the app's WebRTC (live view + two-way talk)
    can relay through Cloudflare's edge when away from home. Gated by the household pairing code —
    only a paired device can mint creds. Returns the ICE-server array the iOS app decodes directly."""
    _require_pairing(body.pairing_code)
    if not turn.is_configured():
        raise HTTPException(status_code=503, detail="TURN not configured on relay")
    try:
        servers = await turn.ice_servers()
    except turn.TurnNotConfigured:
        raise HTTPException(status_code=503, detail="TURN not configured on relay")
    except Exception as exc:
        # Log the detail server-side only — the exception string can embed the request URL, which
        # carries the Cloudflare TURN Key ID; don't return it to the (merely paired) caller.
        print(f"[turn] cloudflare mint failed: {exc}", flush=True)
        raise HTTPException(status_code=502, detail="cloudflare turn error")
    print(f"[turn] minted {len(servers)} ICE server group(s) for a paired device", flush=True)
    return servers


class DeterrentIn(BaseModel):
    pairing_code: str = ""
    action: str = ""                     # cop_lights | siren | voice | lights_siren | deterrent
    seconds: Optional[int] = None        # lights / siren duration
    file: Optional[str] = None           # voice clip filename (allowlisted)


@app.post("/v1/deterrent")
async def deterrent(body: DeterrentIn, _: None = Depends(rate_limit)) -> dict:
    """Fire a Front Driveway deterrent (cop lights / siren / voice / combos). Actuates hardware +
    makes noise outside, so it's gated by the household pairing code. Forwards to the matching HA
    webhook on the LOCAL core API (webhooks ignore auth; the Supervisor token authorizes the proxy)."""
    _require_pairing(body.pairing_code)
    action = (body.action or "").strip()
    if action not in _DETERRENT_WEBHOOKS:
        raise HTTPException(status_code=400, detail="unknown deterrent action")
    hook = _DETERRENT_WEBHOOKS[action]
    if not hook:
        raise HTTPException(status_code=503, detail=f"no webhook id configured for {action}")
    if not SUPERVISOR_TOKEN:
        raise HTTPException(status_code=503, detail="relay has no supervisor token")
    payload: dict = {}
    if body.seconds is not None:
        payload["seconds"] = max(1, min(int(body.seconds), 30))     # clamp; no runaway sirens
    if body.file:
        if body.file not in _DETERRENT_CLIPS:
            raise HTTPException(status_code=400, detail="unknown clip")
        payload["file"] = body.file
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.post(
                f"{HA_CORE_URL}/api/webhook/{hook}",
                headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"},
                json=payload,
            )
    except Exception as exc:
        print(f"[deterrent] webhook {body.action!r} failed: {exc}", flush=True)
        raise HTTPException(status_code=502, detail="deterrent webhook failed")
    if not (200 <= r.status_code < 300):
        raise HTTPException(status_code=502, detail=f"HA webhook {r.status_code}")
    print(f"[deterrent] fired {body.action!r} (seconds={payload.get('seconds')}, file={payload.get('file')})", flush=True)
    return {"ok": True, "action": body.action}


class DiagEntryIn(BaseModel):
    ts: float = 0.0
    level: str = "info"
    category: str = ""
    message: str = ""


class DiagIn(BaseModel):
    """A batch of log lines from one phone.

    The app redacts before sending, but this is a security app and a diagnostic channel is exactly
    the sort of thing that quietly grows into a data leak — so the relay clamps sizes independently
    rather than trusting the client to have behaved.
    """
    pairing_code: str = ""
    device: str = ""
    build: str = ""
    entries: list[DiagEntryIn] = []


# One phone, testing hard, still shouldn't be able to spam the DB. 200 lines per POST is far more
# than a session produces; anything beyond it is a bug or an abuse and gets dropped, not stored.
DIAG_MAX_ENTRIES_PER_POST = 200


@app.post("/v1/diag")
def post_diag(body: DiagIn, _: None = Depends(rate_limit)) -> dict:
    """The app's own error log, so a problem seen on the phone can be read back here afterwards.

    Pairing-gated like every other write. Deliberately cheap and forgiving: it stores what it can
    and never raises on a malformed line, because the one thing worse than a missing log is an
    endpoint that errors while the app is trying to report that something errored.
    """
    code = _require_pairing(body.pairing_code)
    entries = [e.model_dump() for e in body.entries[:DIAG_MAX_ENTRIES_PER_POST]]
    stored = db.insert_diag(code, body.device, body.build, entries)
    dropped = db.prune_diag()
    if stored:
        print(f"[diag] +{stored} from {body.device or '?'} build {body.build or '?'}"
              + (f" (pruned {dropped})" if dropped else ""), flush=True)
    return {"ok": True, "stored": stored, "dropped_over_limit": len(body.entries) - stored}


@app.get("/v1/diag")
def get_diag(pairing_code: str = "", limit: int = 300, since_ts: float = 0.0,
             level: str = "", _: None = Depends(rate_limit)) -> dict:
    """Read the log back. Same pairing gate as the write — this is app-internal detail about a
    household's cameras and must not be world-readable."""
    code = _require_pairing(pairing_code)
    rows = db.recent_diag(code, limit=limit, since_ts=since_ts, level=(level or None))
    return {"ok": True, "count": len(rows), "entries": [dict(r) for r in rows]}


@app.delete("/v1/diag")
def delete_diag(pairing_code: str = "", _: None = Depends(rate_limit)) -> dict:
    code = _require_pairing(pairing_code)
    return {"ok": True, "deleted": db.clear_diag(code)}


@app.post("/v1/doorbell-ring")
async def doorbell_ring(body: DoorbellRingIn, _: None = Depends(rate_limit)) -> dict:
    """The HA bridge calls this when the doorbell button is pressed. Sends a VoIP push to every
    registered phone in the household so CallKit rings them with the live doorbell call."""
    if not apns.is_configured():
        raise HTTPException(status_code=503, detail="APNs not configured on relay")
    # Rings every phone → require the pairing code (the bridge sends it). No fallback to the
    # household code: a code-less POST must not be able to ring the house.
    code = _require_pairing(body.pairing_code)
    rows = db.voip_tokens_for(code)
    payload = {"aps": {"content-available": 1}, "doorbell": True, "camera": body.camera or "doorbell"}
    sent, failed, pruned = 0, 0, 0
    # Ring every phone AT ONCE, then log. Serially, each later phone waited for the previous one's
    # APNs round trip plus its ring_log write (58-82 ms apart in ring_log) — on the one push where
    # every millisecond is a visitor standing at the door. gather() keeps results in row order.
    results = await asyncio.gather(
        *(apns.send_voip(row["voip_token"], row["environment"], payload) for row in rows))
    for row, (ok, detail, apns_id) in zip(rows, results):
        # One durable row PER PHONE, named. The aggregate counters below say a ring "worked";
        # only this says WHICH phone Apple accepted it for, and under which apns-id.
        name = (row["device_name"] or "").strip()
        tail = row["voip_token"][-8:]
        try:
            db.insert_ring(code, name, tail, ok, detail, apns_id)
        except Exception as exc:      # a log must never break the thing it logs
            print(f"[doorbell] ring_log write failed: {exc!r}", flush=True)
        print(f"[doorbell]   → {name or '(unnamed)'} …{tail}: "
              f"{'accepted' if ok else 'FAILED ' + detail}"
              + (f" apns-id={apns_id}" if apns_id else ""), flush=True)
        if ok:
            sent += 1
        else:
            failed += 1
            if any(k in detail for k in ("410", "BadDeviceToken", "Unregistered", "BadEnvironmentKeyInToken")):
                db.delete_voip(row["voip_token"])
                pruned += 1
    print(f"[doorbell] ring → {sent} phones (failed {failed}, pruned {pruned})", flush=True)
    # A 2xx tells the bridge the ring was DELIVERED: it stops retrying and charges its ring-debounce
    # window. Returning 200 when nothing rang meant a visitor pressing the button three times over
    # the debounce window rang nobody, with only "doorbell ring debounced" in the log. A ring is a
    # one-shot event — the visitor is already walking away — so a total transient failure has to be
    # a 5xx the bridge will retry.
    #
    # Threshold is `sent == 0`, deliberately NOT /v1/notify's "any transient failure": re-ringing a
    # phone that already rang restarts its CallKit call, which is worse than one phone missing it.
    # Pruned dead tokens don't count, so a single stale registration can't 502 the doorbell forever,
    # and no registered phones at all stays a 200 (nothing to retry).
    if rows and sent == 0 and (failed - pruned) > 0:
        raise HTTPException(status_code=502,
                            detail=f"{failed - pruned} VoIP pushes failed transiently — retry")
    return {"ok": True, "sent": sent, "failed": failed, "pruned": pruned, "phones": len(rows)}


@app.get("/v1/rings")
def get_rings(pairing_code: str = "", limit: int = 50, _: None = Depends(rate_limit)) -> dict:
    """Read back the per-phone outcome of recent doorbell rings.

    Pairs with the app's own `doorbell-call` diag lines: this end says what APNs accepted and for
    which phone, `/v1/diag` says whether that phone actually received the push and rang. Together
    they answer "the doorbell rang and my phone didn't" in one read instead of an evening of
    forensics. Pairing-gated — which phones are in a household is not world-readable.
    """
    code = _require_pairing(pairing_code)
    rings = [dict(r) for r in db.rings_for(code, limit)]
    for r in rings:
        r["ok"] = bool(r["ok"])
    return {"ok": True, "count": len(rings), "rings": rings}


@app.get("/v1/vehicles")
def get_vehicles(pairing_code: str = "", _: None = Depends(rate_limit)) -> dict:
    """Known vehicles' home/away status, kept by the bridge (1.31.0).

    Known = the keys of Frigate's `lpr.known_plates`; the bridge tracks arrivals and departures on
    the driveway cameras and stores them under `vehicles:{code}`. Pairing-gated: whether the house's
    cars are home is exactly the occupancy signal a burglar wants.
    """
    code = _require_pairing(pairing_code)
    try:
        stored = json.loads(db.get_config(f"vehicles:{code}", "") or "{}")
    except Exception:
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    raw = stored.get("vehicles") if isinstance(stored.get("vehicles"), dict) else {}
    known = stored.get("known") if isinstance(stored.get("known"), list) else []
    out = []
    for vid in sorted(set(raw) | set(known)):
        v = raw.get(vid) if isinstance(raw.get(vid), dict) else {}
        status = v.get("status") if v.get("status") in ("home", "away") else "unknown"
        out.append({
            "id": vid,
            "name": str(v.get("name") or vid),
            "status": status,
            "since": float(v.get("since") or 0) or None,
            "last_change": float(v.get("changed") or 0) or None,
            "camera": str(v.get("camera") or ""),
        })
    return {"ok": True, "updated": float(stored.get("updated") or 0) or None, "vehicles": out}


# ---------------------------------------------------------------------------
# Property Radar (1.33.0): the app's top-down map of the property. One phone calibrates each camera
# (image point <-> map point pairs) and every paired phone reads the same calibration back, so nobody
# else has to do it. Pairing-gated both ways: the stored points ARE the house's location. The house's
# own coordinates (zone.home) and Bermuda's per-phone areas are read from Home Assistant at request
# time and handed only to a paired phone; neither is stored, logged, or ever in this public repo.
_RADAR_MAX_BYTES = 64 * 1024
_RADAR_MAX_CAMERAS = 16
_RADAR_MAX_POINTS = 40
_RADAR_MAX_FACES = 32
_RADAR_HOME_TTL = 60.0
_radar_home_cache: dict = {"at": 0.0, "value": None}
_RADAR_HOME_TEMPLATE = (
    "{{ {'lat': state_attr('zone.home', 'latitude'), 'lon': state_attr('zone.home', 'longitude')} | tojson }}"
)


def _radar_float(value, low: float, high: float) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f < low or f > high:  # NaN or out of range
        return None
    return f


def _radar_name(value) -> Optional[str]:
    """A Frigate face name ("Zach", "Grandma (Mom)"): plain characters only, never a path."""
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not (1 <= len(name) <= 64) or name in (".", "..") or not all(
        ch.isalnum() or ch in " _-'()." for ch in name
    ):
        return None
    return name


def _clean_radar(config: dict) -> dict:
    """Keep only well-formed calibration: camera names Frigate could have, image points inside the
    frame, real coordinates, a plausible mount, and an adult/child setting per face name. Anything
    else is dropped rather than stored."""
    cameras_in = config.get("cameras") if isinstance(config.get("cameras"), dict) else {}
    cameras: dict = {}
    for name, cam in list(cameras_in.items())[:_RADAR_MAX_CAMERAS]:
        if not isinstance(name, str) or not (1 <= len(name) <= 64) or not all(
            ch.isalnum() or ch in "_-" for ch in name
        ):
            continue
        if not isinstance(cam, dict):
            continue
        points = []
        for pt in (cam.get("points") if isinstance(cam.get("points"), list) else [])[:_RADAR_MAX_POINTS]:
            if not isinstance(pt, dict):
                continue
            x = _radar_float(pt.get("x"), 0.0, 1.0)
            y = _radar_float(pt.get("y"), 0.0, 1.0)
            lat = _radar_float(pt.get("lat"), -90.0, 90.0)
            lon = _radar_float(pt.get("lon"), -180.0, 180.0)
            if None in (x, y, lat, lon):
                continue
            points.append({"x": round(x, 5), "y": round(y, 5), "lat": round(lat, 7), "lon": round(lon, 7)})
        entry: dict = {"points": points}
        # Where it points (degrees clockwise from north), how wide it sees (degrees), and how far out
        # the middle of its picture meets the ground (metres): the placed-on-the-map lens.
        heading = _radar_float(cam.get("heading"), 0.0, 360.0)
        fov = _radar_float(cam.get("fov"), 20.0, 200.0)
        aim = _radar_float(cam.get("aim"), 1.0, 150.0)
        if heading is not None:
            entry["heading"] = round(heading, 2)
        if fov is not None:
            entry["fov"] = round(fov, 1)
        if aim is not None:
            entry["aim"] = round(aim, 2)
        icon = cam.get("icon")
        if isinstance(icon, str) and 0 < len(icon) <= 40 and all(ch.isalnum() or ch == "." for ch in icon):
            entry["icon"] = icon
        mount = cam.get("mount") if isinstance(cam.get("mount"), dict) else None
        if mount:
            lat = _radar_float(mount.get("lat"), -90.0, 90.0)
            lon = _radar_float(mount.get("lon"), -180.0, 180.0)
            height = _radar_float(mount.get("height"), 0.5, 15.0)
            if lat is not None and lon is not None:
                entry["mount"] = {"lat": round(lat, 7), "lon": round(lon, 7), "height": round(height or 2.7, 2)}
        cameras[name] = entry
    clean: dict = {"cameras": cameras, "updated_at": time.time()}
    view = config.get("view") if isinstance(config.get("view"), dict) else None
    if view:
        lat = _radar_float(view.get("lat"), -90.0, 90.0)
        lon = _radar_float(view.get("lon"), -180.0, 180.0)
        distance = _radar_float(view.get("distance"), 10.0, 20000.0)
        heading = _radar_float(view.get("heading"), 0.0, 360.0)
        pitch = _radar_float(view.get("pitch"), 0.0, 85.0)
        if lat is not None and lon is not None:
            clean["view"] = {"lat": round(lat, 7), "lon": round(lon, 7),
                             "distance": distance or 200.0, "heading": heading or 0.0}
            if pitch is not None:
                clean["view"]["pitch"] = round(pitch, 1)
    # The house's own spot, corrected on the map in setup (Home Assistant's zone.home and street
    # addresses are often a house or two off).
    home_in = config.get("home") if isinstance(config.get("home"), dict) else None
    if home_in:
        lat = _radar_float(home_in.get("lat"), -90.0, 90.0)
        lon = _radar_float(home_in.get("lon"), -180.0, 180.0)
        if lat is not None and lon is not None:
            clean["home"] = {"lat": round(lat, 7), "lon": round(lon, 7)}
    faces_in = config.get("faces") if isinstance(config.get("faces"), dict) else {}
    faces = {}
    for name, kind in list(faces_in.items())[:_RADAR_MAX_FACES]:
        clean_name = _radar_name(name)
        if clean_name and kind in ("adult", "child"):
            faces[clean_name] = kind
    if faces:
        clean["faces"] = faces
    return clean


async def _radar_home() -> Optional[dict]:
    """The house's coordinates (Home Assistant zone.home) for centering the map, cached for a minute.
    Fails quiet: no token or an HA hiccup just means the app frames the saved view instead."""
    now = time.monotonic()
    if now - _radar_home_cache["at"] < _RADAR_HOME_TTL:
        return _radar_home_cache["value"]
    home = None
    if SUPERVISOR_TOKEN:
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                resp = await client.post(
                    f"{HA_CORE_URL}/api/template",
                    headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"},
                    json={"template": _RADAR_HOME_TEMPLATE},
                )
            data = json.loads(resp.text) if resp.status_code == 200 else {}
            if isinstance(data, dict):
                lat = _radar_float(data.get("lat"), -90.0, 90.0)
                lon = _radar_float(data.get("lon"), -180.0, 180.0)
                if lat is not None and lon is not None:
                    home = {"lat": lat, "lon": lon}
        except Exception as exc:  # never the coordinates: only that the lookup failed
            print(f"radar home unavailable: {type(exc).__name__}", flush=True)
    _radar_home_cache["at"] = now
    _radar_home_cache["value"] = home
    return home


@app.get("/v1/radar")
async def get_radar(pairing_code: str = "", _: None = Depends(rate_limit)) -> dict:
    """The household's radar calibration (null until a phone saves one) and the house's coordinates
    for centering the map."""
    code = _require_pairing(pairing_code)
    try:
        stored = json.loads(db.get_config(f"radar:{code}", "") or "null")
    except Exception:
        stored = None
    return {"ok": True, "config": stored if isinstance(stored, dict) else None, "home": await _radar_home()}


@app.post("/v1/radar")
def post_radar(body: RadarIn, _: None = Depends(rate_limit)) -> dict:
    """Replaces the household's radar calibration (last write wins)."""
    code = _require_pairing(body.pairing_code)
    if len(json.dumps(body.config)) > _RADAR_MAX_BYTES:
        raise HTTPException(status_code=413, detail="radar config too large")
    clean = _clean_radar(body.config or {})
    # A phone on an older app doesn't know about the house's own spot: keep the stored one rather
    # than let its save wipe the correction.
    if "home" not in clean:
        try:
            stored = json.loads(db.get_config(f"radar:{code}", "") or "null")
        except Exception:
            stored = None
        if isinstance(stored, dict) and isinstance(stored.get("home"), dict):
            clean["home"] = stored["home"]
    db.set_config(f"radar:{code}", json.dumps(clean))
    return {"ok": True, "config": clean}


# ---- doorbell talkback (play audio to the Aqara speaker) ---------------------

def _require_pairing(code: str) -> str:
    """Talkback actuates hardware (the door speaker), so require the household pairing code.
    If the relay somehow has NO pairing code configured, refuse outright — never fail open on an
    endpoint that makes noise at the front door (and that hands URLs to ffmpeg)."""
    if not PAIRING_CODE:
        raise HTTPException(status_code=503, detail="relay has no pairing code configured")
    code = _canonical_code(code)
    # Constant-time compare so the one secret that gates every ring/talk/mode/suppress action
    # doesn't leak byte-by-byte through response timing.
    if not hmac.compare_digest(code, PAIRING_CODE):
        raise HTTPException(status_code=403, detail="bad pairing code")
    return code


async def _read_clip(upload: UploadFile) -> bytes:
    """Read an uploaded clip, bounded — never buffer an oversized body into RAM before rejecting."""
    data = await upload.read(doorbell.MAX_CLIP_BYTES + 1)
    if not data:
        raise HTTPException(status_code=400, detail="empty audio")
    if len(data) > doorbell.MAX_CLIP_BYTES:
        raise HTTPException(status_code=413, detail="clip too large")
    return data


async def _play_bytes(data: bytes, filename: str) -> int:
    """Write clip bytes to a temp file and play them to the doorbell. Returns frames sent."""
    suffix = os.path.splitext(filename or "")[1][:8] or ".bin"
    tmp = tempfile.NamedTemporaryFile(prefix="apex_talk_", suffix=suffix, delete=False)
    try:
        tmp.write(data)
        tmp.close()
        return await run_in_threadpool(doorbell.play_path, Path(tmp.name))
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


@app.get("/v1/doorbell/status")
async def doorbell_status(pairing_code: str = "", _: None = Depends(rate_limit)) -> dict:
    """Whether talkback is configured + the doorbell is reachable (powers the app's Talk UI)."""
    _require_pairing(pairing_code)
    configured = doorbell.is_configured()
    return {"ok": True, "configured": configured,
            "reachable": (await run_in_threadpool(doorbell.reachable)) if configured else False}


@app.post("/v1/doorbell/clip")
async def doorbell_clip(
    pairing_code: str = Form(""),
    save_as: str = Form(""),
    play: str = Form("1"),
    audio: UploadFile = File(...),
    _: None = Depends(rate_limit),
) -> dict:
    """Play an uploaded clip to the doorbell speaker right now; optionally save it as a preset.
    `play=0` saves WITHOUT playing — adding a preset in Settings must not speak at the front door."""
    _require_pairing(pairing_code)
    should_play = play.strip() not in ("0", "false", "no")
    if should_play and not doorbell.is_configured():
        raise HTTPException(status_code=503, detail="doorbell_ip not set in add-on config")
    if not should_play and not save_as.strip():
        raise HTTPException(status_code=400, detail="nothing to do: play=0 without save_as")
    data = await _read_clip(audio)   # read ONCE, bounded; reuse for both save and play
    saved = None
    if save_as.strip():
        ext = os.path.splitext(audio.filename or "")[1].lstrip(".") or "bin"
        saved = await run_in_threadpool(doorbell.save_clip, save_as.strip(), data, ext)
    if not should_play:
        return {"ok": True, "frames": 0, "saved": saved}
    try:
        frames = await _play_bytes(data, audio.filename or "")
    except aqara_talk.TalkbackError as exc:
        # 409 for "another clip is playing" (retry shortly), 502 for a camera/ffmpeg failure.
        raise HTTPException(status_code=409 if "busy" in str(exc) else 502, detail=str(exc))
    return {"ok": True, "frames": frames, "saved": saved}


@app.get("/v1/doorbell/clips")
async def doorbell_clips(pairing_code: str = "", _: None = Depends(rate_limit)) -> dict:
    _require_pairing(pairing_code)
    return {"ok": True, "clips": await run_in_threadpool(doorbell.list_clips)}


@app.post("/v1/doorbell/play")
async def doorbell_play(body: DoorbellPlayIn, _: None = Depends(rate_limit)) -> dict:
    """Play a saved preset by slug."""
    _require_pairing(body.pairing_code)
    if not doorbell.is_configured():
        raise HTTPException(status_code=503, detail="doorbell_ip not set in add-on config")
    path = doorbell.clip_file(body.slug)
    if not path:
        raise HTTPException(status_code=404, detail="clip not found")
    # Flip the matching Doorpanel screen first so it shows as the voice starts (screen + voice
    # from one soundboard tap). Best-effort — never blocks or fails the actual playback.
    await _fire_panel_screen(body.slug)
    try:
        frames = await run_in_threadpool(doorbell.play_path, path)
    except aqara_talk.TalkbackError as exc:
        # 409 for "another clip is playing" (retry shortly), 502 for a camera/ffmpeg failure.
        raise HTTPException(status_code=409 if "busy" in str(exc) else 502, detail=str(exc))
    return {"ok": True, "frames": frames}


@app.post("/v1/doorbell/delete")
async def doorbell_delete(body: DoorbellPlayIn, _: None = Depends(rate_limit)) -> dict:
    _require_pairing(body.pairing_code)
    return {"ok": True, "deleted": await run_in_threadpool(doorbell.delete_clip, body.slug)}


@app.post("/v1/doorbell/play-url")
async def doorbell_play_url(body: DoorbellUrlIn, request: Request, _: None = Depends(rate_limit)) -> dict:
    """Play audio from an http(s)/rtsp URL to the doorbell speaker. This is what the HA bridge
    calls for `apexsight/doorbell/play_url` — so any HA TTS/media URL can speak at the door."""
    _require_pairing(body.pairing_code)
    if not doorbell.is_configured():
        raise HTTPException(status_code=503, detail="doorbell_ip not set in add-on config")
    url = body.url.strip()
    if not url.lower().startswith(("http://", "https://", "rtsp://")):
        raise HTTPException(status_code=400, detail="url must be http(s) or rtsp")
    # The in-house bridge legitimately plays LAN-hosted HA TTS URLs; every other caller (tunnel app
    # traffic, or anything arriving directly) holds only the low-trust pairing code and must not be
    # able to SSRF into the home network — so SSRF-check all of them, exempting only the bridge.
    if not _is_inhouse_bridge(request):
        _reject_internal_host(url)
    try:
        frames = await run_in_threadpool(
            lambda: aqara_talk.play_audio(
                doorbell.DOORBELL_IP, ["-re", "-i", url],
                volume_gain=doorbell.DOORBELL_GAIN, log=lambda m: print(m, flush=True),
            )
        )
    except aqara_talk.TalkbackError as exc:
        # 409 for "another clip is playing" (retry shortly), 502 for a camera/ffmpeg failure.
        raise HTTPException(status_code=409 if "busy" in str(exc) else 502, detail=str(exc))
    return {"ok": True, "frames": frames}


@app.post("/v1/doorbell/talk-live")
async def doorbell_talk_live(body: DoorbellTalkLiveIn, _: None = Depends(rate_limit)) -> dict:
    """LIVE hold-to-talk: pipe the app's just-published mic stream (go2rtc `apex_talkback` on the
    Frigate host) to the doorbell speaker. Flow: the app starts a WebRTC mic publish into
    apex_talkback, then calls this; releasing the talk button ends the publish, the RTSP stream
    EOFs, and this returns. Blocking for the talk's duration — the app fires-and-forgets it."""
    _require_pairing(body.pairing_code)
    if not doorbell.is_configured():
        raise HTTPException(status_code=503, detail="doorbell_ip not set in add-on config")
    frigate = (os.environ.get("FRIGATE_BASE_URL") or "").strip().rstrip("/")
    if not frigate:
        raise HTTPException(status_code=503, detail="frigate_base_url not set in add-on config")
    # RTSP host for the mic pull. `frigate_base_url` is the PUBLIC hostname the phones use — go2rtc's
    # RTSP port (8554) is NOT exposed there (only 443 via the tunnel, and 8555 for WebRTC), so
    # deriving the RTSP host from it made this endpoint try to reach the mic stream over the
    # internet on a port nothing answers. It hung until ffmpeg gave up, and the resulting failure
    # wasn't a TalkbackError, so it escaped as an opaque 500 — while the soundboard (a local FILE,
    # no RTSP) kept working, which is what made this look like "only live talk is broken".
    # `frigate_rtsp_host` overrides it with the LAN address; empty keeps the old derivation.
    host = (os.environ.get("FRIGATE_RTSP_HOST") or "").strip()
    if not host:
        host = frigate.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    if not host:
        raise HTTPException(status_code=503, detail="frigate_base_url has no host")

    # Wait briefly for the app's publish to actually land in go2rtc before opening the door
    # speaker — the app fires this call the moment its WebRTC connect starts, and racing ahead
    # would play a stream that isn't there yet (speaker warms, then instant EOF).
    stream_url = f"rtsp://{host}:8554/apex_talkback"
    # Ask go2rtc's own API on the same LAN host as the RTSP pull. `frigate_base_url` is the public,
    # login-gated hostname: an unauthenticated GET of /api/go2rtc/streams there is a 401, so the
    # producer never "appeared" and every live talk was refused as 409 (the app's "speaker busy").
    streams_url = f"http://{host}:1984/api/streams"
    async with httpx.AsyncClient(timeout=3.0) as http:
        for _attempt in range(10):   # up to ~3s
            try:
                r = await http.get(streams_url)
                producers = ((r.json() or {}).get("apex_talkback") or {}).get("producers") or []
                if producers:
                    break
            except Exception:
                pass
            await asyncio.sleep(0.3)
        else:
            raise HTTPException(status_code=409, detail="no live mic stream published")

    try:
        frames = await run_in_threadpool(
            lambda: aqara_talk.play_audio(
                doorbell.DOORBELL_IP,
                # TCP: go2rtc's RTSP server refuses UDP SETUP (461 Unsupported transport), and
                # ffmpeg's default UDP attempt failed the pull outright — 0 frames reached the door.
                # NO -re: a live source is already real-time paced.
                ["-rtsp_transport", "tcp", "-i", stream_url],
                volume_gain=doorbell.DOORBELL_GAIN,
                max_seconds=120.0,           # generous backstop; normal end = talk-button release
                log=lambda m: print(m, flush=True),
            )
        )
    except aqara_talk.TalkbackError as exc:
        raise HTTPException(status_code=409 if "busy" in str(exc) else 502, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        # Anything the talkback path doesn't wrap (a socket timeout pulling the RTSP stream, an
        # ffmpeg spawn failure, a parse error) previously escaped as a bare 500 with no body — the
        # app showed a useless error and the log said nothing. Report it as a 502 with the actual
        # reason and print it, so the next failure names itself instead of needing a bisect.
        print(f"[doorbell] talk-live failed pulling {stream_url}: {exc!r}", flush=True)
        raise HTTPException(status_code=502, detail=f"talk-live failed: {exc}") from exc
    if not frames:
        # The pull opened nothing (ffmpeg couldn't read the mic stream) — a silent "ok" here is
        # how the UDP failure above went unnoticed. Say so instead.
        raise HTTPException(status_code=502, detail="no mic audio reached the doorbell")
    return {"ok": True, "frames": frames}


@app.post("/v1/test")
async def test_push(body: TestIn, _: None = Depends(rate_limit)) -> dict:
    """Send a test push to one device token — powers the in-app Test button."""
    if not apns.is_configured():
        raise HTTPException(status_code=503, detail="APNs not configured on relay")
    env = body.environment if body.environment in ("production", "sandbox") else "production"
    payload = apns.build_payload(
        title="\U0001f6a8 ApexSight test alert",
        body="Instant push is working — you'll get alerts with the app closed.",
        camera="relay_test",
        # No review_id: this is a diagnostic, not a real event — so it must not bump the badge
        # (the extension only bumps when review_id is present) and its tap opens the camera wall
        # rather than dead-ending on a synthetic review id that 404s.
        apex_url="apex://cameras",
    )
    ok, detail = await apns.send_to_token(body.device_token, env, payload)
    if not ok:
        raise HTTPException(status_code=502, detail=detail)
    return {"ok": True}


# How many recently-suppressed review ids the dedup state remembers, so their FINAL follow-ups can
# be dropped too. A handful covers the dedup window many times over.
_DEDUP_SUPPRESSED_KEEP = 20


def _dedup_decision(prev: dict, review_id: str, labels, stage: str, silent: bool,
                    now: float, window: float) -> tuple[bool, dict | None]:
    """The duplicate-review verdict for one push: (suppress?, state to write — None writes nothing).

    An ALERT is compared against the last alert delivered for this camera (see the notify comment);
    a suppressed one is remembered by id, with the delivered alert's state left untouched.

    A FINAL is never compared and never re-stamps the state: it replaces its own review's alert in
    place (shared collapse id), so it is not a new visit. Letting a non-silent (AI level >= 1)
    final through the comparison re-stamped the clock with its own time, ~105 s after the alert,
    so a distinct visit minutes later was dropped as a "duplicate"; and a final whose labels had
    grown to match another review could be dropped itself, losing the escalation. The one final
    that IS dropped: one whose own alert was suppressed — with nothing on the phone to replace, it
    would land as a second notification for one activity. Since 1.31.0 that holds for a non-silent
    (AI-escalated) final and for an AI description too: every follow-up is delivered passive in
    place of its alert, so it can no longer alert anyone and has nothing to add but a duplicate.

    Pure (no DB, no APNs) so tests/test_dedup.py can pin it directly.
    """
    suppressed = [r for r in (prev.get("suppressed") or []) if isinstance(r, str)]
    if stage == "final":
        # Every follow-up is now delivered passive in place of its alert (1.31.0), so even an
        # AI-escalated one can't alert anyone; when its alert was suppressed it would only land as a
        # second notification for one activity. Drop it, silent or not.
        return (review_id in suppressed), None
    new_labels = set(labels or [])
    prev_labels = set(prev.get("labels") or [])
    if (prev.get("review_id") and prev.get("review_id") != review_id
            and (now - float(prev.get("ts") or 0)) < window
            and new_labels and new_labels == prev_labels):
        state = dict(prev)
        if review_id not in suppressed:
            state["suppressed"] = (suppressed + [review_id])[-_DEDUP_SUPPRESSED_KEEP:]
        return True, state
    return False, {"ts": now, "review_id": review_id, "labels": sorted(new_labels),
                   "suppressed": suppressed}


def _merge_final(body: NotifyIn, style, title: str, text: str,
                 snapshot_url: str, thumbnail_url: str) -> tuple[str, str, str, str]:
    """Keep the bridge's own values on the FINAL push, over the style renderer's.

    The renderer only knows the EVENT, so its final media is `/api/events/{det}/preview.gif`,
    which starts at the event's start — on a re-linked long-lived track that was ~50 min before the
    review (measured on 2 of 20 alerts), footage with nothing to do with the alert. The bridge
    scoped its GIF to THIS review's window and may have pinned the still into it, and it may carry
    Frigate's AI story, which the renderer can't know. Overwriting all of that on every final push
    meant the AI headline/summary and the bounded GIF never reached a lock screen.

    Style still decides GIF vs still (`finalGif`), and a field the bridge left empty keeps the
    rendered value, so a bridge without the story or the media degrades to exactly the old push.
    Pure (no DB, no APNs) so tests/test_final_merge.py can pin it directly.
    """
    final_gif = style.get("finalGif", True) if isinstance(style, dict) else True
    if body.thumbnail_url:
        thumbnail_url = body.thumbnail_url
    if final_gif and body.snapshot_url:
        snapshot_url = body.snapshot_url
    elif not final_gif and body.thumbnail_url:
        snapshot_url = body.thumbnail_url
    if body.ai_title and body.title:
        title = body.title      # the bridge already prefixed the traffic-light dot
    if body.ai_summary and body.body:
        text = body.body
    return title, text, snapshot_url, thumbnail_url


def _visitor_name(code: str, body: "NotifyIn") -> Optional[str]:
    """Who a review is about, for the Live Activity: Frigate's face / car names, or a plate the app's
    registry knows. Never raises (a name is a nicety; the alert path must not depend on it)."""
    try:
        plate_name = ""
        if body.recognized_license_plate:
            raw = db.get_config(f"style:{code}")
            style = json.loads(raw) if raw else {}
            if isinstance(style, dict):
                plate_name = render._known_plate_name(body.recognized_license_plate, style.get("knownPlates")) or ""
        return liveactivity.who_from(body.labels, body.sub_labels, plate_name)
    except Exception:  # noqa: BLE001
        return None


@app.post("/v1/notify")
async def notify(body: NotifyIn, _: None = Depends(rate_limit)) -> dict:
    if not apns.is_configured():
        raise HTTPException(status_code=503, detail="APNs not configured on relay")
    if not _is_household(body.pairing_code):
        raise HTTPException(status_code=403, detail="bad pairing code")
    code = _canonical_code(body.pairing_code)
    if not db.devices_for(code):
        # Nothing registered under this code yet — not an error the bridge should retry on.
        return {"ok": True, "devices": 0, "sent": 0, "note": "no devices for pairing code"}

    # Live Activities follow who is there (1.37.0), whatever happens to this push below (disarm,
    # snooze, dedup, mutes): a person alert keeps the camera's showing activity up; the review's
    # final may end it.
    la_who = None
    if not body.kind and not body.is_description and body.review_id and body.camera:
        la_who = _visitor_name(code, body)
        if (body.stage or "alert") == "final":
            liveactivity.on_review_final(body.camera, body.review_id, who=la_who,
                                         summary=body.ai_title or body.ai_summary)
        else:
            liveactivity.on_presence(body.camera, body.review_id, body.labels, who=la_who)
            if la_who:
                _keep(asyncio.create_task(liveactivity.push_names()))

    # Household HARD gate — Disarm / global Snooze-all. Set in REAL TIME from six contexts (the app,
    # a widget, Siri, the watch, CarPlay, a Focus) via /v1/gate, so it stays the household source of
    # truth for these two and suppresses for ALL devices at once. (Per-device SOFT prefs are applied
    # below in the delivery loop; disarm/global-snooze deliberately are NOT per-device — see the
    # soft-only note in gate.py.)
    gate_raw = db.get_config(f"gate:{code}")
    if gate_raw:
        try:
            g = json.loads(gate_raw)
        except json.JSONDecodeError:
            g = {}
        if g.get("disarmed"):
            return {"ok": True, "sent": 0, "note": "disarmed"}
        snoozed_until = g.get("snoozed_until") or 0
        if snoozed_until and time.time() < float(snoozed_until):
            return {"ok": True, "sent": 0, "note": "snoozed"}

    # House Mode was removed from the app (v1.7). The per-mode camera mute is gone — delivery now
    # rides ONLY the real-time disarm/snooze gate above + each device's own prefs below. (Left the
    # /v1/mode read + gate.MODE_MUTES in place as inert, tested code; nothing consults the frozen
    # house_mode any more, so a stale mode can never silence a camera.)

    # (Per-camera mute is no longer a household early-return — it now rides inside the per-device
    # soft gate below, so a trigger can re-open it exactly as in the app. The household
    # muted_cameras:{code} list remains only as a fallback for devices that predate /v1/device-prefs.)

    # Per-camera choice (synced from the app): skip AI-description follow-ups for disabled cameras.
    if body.is_description and body.camera:
        raw = db.get_config(f"ai_desc_disabled:{code}", "")
        if raw:
            try:
                disabled = set(json.loads(raw))
            except Exception:
                disabled = set()
            if body.camera in disabled:
                return {"ok": True, "sent": 0, "note": "ai description disabled for camera"}

    # --- Duplicate-review dedup ---
    # Frigate often splits ONE continuous activity (a delivery, a lingering visitor) into TWO
    # overlapping review segments on the same camera, minutes apart, with the SAME objects — and
    # each was pushed, so the user saw a "double notification" for one event. Suppress a DIFFERENT
    # review on the SAME camera whose object set is IDENTICAL to the one we just alerted, within a
    # short window. Deliberately strict (identical set, not subset/overlap): on a security system a
    # missed real alert is worse than a stray buzz, so this only collapses truly-identical repeats.
    # FAIL-OPEN: a new object class, a gap past the window, no prior alert, a same-review re-POST
    # (retry/update — collapse_id already de-dupes those in iOS), or ANY parse error all DELIVER.
    # A FINAL follow-up is never compared and never re-stamps the clock; it is dropped only when it
    # is silent and its own alert was (see _dedup_decision).
    stage = body.stage or "alert"
    # A smart alert is not a review push: comparing it would drop it as a "duplicate" of the person
    # alert minutes earlier, and stamping it would make the NEXT real review on that camera look
    # like a duplicate of it. Skip both the read and the write.
    # A description is a follow-up exactly like the final: it replaces its review's alert, so it is
    # dropped with it when that alert was a suppressed duplicate.
    dedup_stage = "final" if body.is_description else stage
    if (not body.kind and body.review_id and body.camera
            and (dedup_stage == "final" or (body.labels and not body.silent))):
        try:
            window = float(db.get_config(f"dedup_window:{code}", "") or 300)
        except Exception:
            window = 300.0
        if window > 0:
            key = f"recentnotif:{code}:{body.camera}"
            try:
                prev = json.loads(db.get_config(key, "") or "{}")
                if not isinstance(prev, dict):
                    prev = {}
            except Exception:
                prev = {}
            try:
                suppress, state = _dedup_decision(prev, body.review_id, body.labels, dedup_stage,
                                                  bool(body.silent), time.time(), window)
            except Exception:
                suppress, state = False, None
            if state is not None:
                try:
                    db.set_config(key, json.dumps(state))
                except Exception:
                    pass
            if suppress:
                what = ("its alert was a dupe" if dedup_stage == "final"
                        else f"identical dupe of {prev.get('review_id')}, labels {sorted(set(body.labels or []))}")
                label = "description" if body.is_description else stage
                print(f"[dedup] {body.camera}: review {body.review_id} [{label}] suppressed ({what})", flush=True)
                return {"ok": True, "sent": 0, "note": "duplicate review (dedup)"}

    title, text = body.title, body.body
    snapshot_url, thumbnail_url = body.snapshot_url, body.thumbnail_url

    # Raw event present → render here using the household's saved style (or defaults),
    # so the app's GUI controls the content even when the app is closed.
    # NOT for a description follow-up. Its whole payload IS the GenAI sentence, and the renderer
    # emits at least an entity list + timestamp for stage "alert" — so once the bridge started
    # sending `labels` (needed so per-object/zone mutes apply to descriptions too), rendering here
    # would overwrite "A person delivers multiple packages to the porch" with "Person · 3:42 PM".
    # A smart alert (`kind`) arrives finished — re-rendering would turn its words into "Loitering · 4:12 PM".
    if not body.kind and (body.detection_id or body.labels or body.sub_labels) and not body.is_description:
        raw = db.get_config(f"style:{code}")
        style = {}
        if raw:
            try:
                style = json.loads(raw)
            except json.JSONDecodeError:
                style = {}
        # Guard the render: /v1/style only validates that `style` is a dict, not its shape, so a
        # malformed stored style (e.g. a list where a map is expected) could raise here and 500 the
        # whole notify → the bridge would retry 3× and then drop a real alert. On any failure fall
        # back to the bridge-supplied title/body rather than losing the notification.
        try:
            rendered = render.render(
                {
                    "camera": body.camera,
                    "camera_name": body.camera_name,
                    "labels": body.labels,
                    "sub_labels": body.sub_labels,
                    "zones": body.zones,
                    "score": body.score,
                    "severity": body.severity,
                    "detection_id": body.detection_id,
                    "frigate_base_url": body.frigate_base_url,
                    "recognized_license_plate": body.recognized_license_plate,
                },
                style,
                body.stage or "alert",
            )
            title = rendered["title"] or title
            text = rendered["body"] or text
            snapshot_url = rendered["snapshot_url"] or snapshot_url
            thumbnail_url = rendered["thumbnail_url"] or thumbnail_url
            # The instant "alert" stays fully style-rendered; the final push keeps what only the
            # bridge knows (see _merge_final).
            if (body.stage or "alert") == "final":
                title, text, snapshot_url, thumbnail_url = _merge_final(
                    body, style, title, text, snapshot_url, thumbnail_url)
        except Exception as exc:
            print(f"[notify] render failed ({exc}); using bridge-supplied title/body", flush=True)

    # ---- one alert per activity (1.31.0) ----
    # The phase this push is. Everything after the instant alert REPLACES it in place: same collapse
    # id (the review id, which the alert uses too), passive, no sound, no badge. A smart alert is its
    # own phase (it has its own collapse id), keyed by kind so it never collides with the review's.
    if body.kind:
        phase = body.kind
    elif body.is_description:
        phase = "description"
    else:
        phase = body.stage or "alert"
    follow_up = phase not in ("alert",) and not body.kind
    collapse_id = body.collapse_id
    if body.review_id and not body.kind and (follow_up or not collapse_id):
        collapse_id = body.review_id

    payload = apns.build_payload(
        title=title,
        body=text,
        camera=body.camera,
        review_id=body.review_id,
        apex_url=body.apex_url,
        snapshot_url=snapshot_url,
        thumbnail_url=thumbnail_url,
        snapshot_path=body.snapshot_path,
        frigate_token=body.frigate_token,
        silent=body.silent,
        announce=body.announce,
        labels=body.labels,
        zones=body.zones,
        score=body.score,
        threat_level=body.threat_level,
        ai_summary=body.ai_summary,
        ai_concerns=body.ai_concerns,
        time_sensitive=body.time_sensitive,
        detection_id=body.detection_id,
        kind=body.kind,
        follow_up=follow_up,
    )
    content_hash = hashlib.sha256(json.dumps(
        [title, text, snapshot_url, thumbnail_url], ensure_ascii=False).encode()).hexdigest()[:24]
    # Per-device SOFT gate: camera / object / zone / quiet-hours / per-camera-snooze / triggers,
    # each synced per device via /v1/device-prefs and evaluated FAIL-OPEN (see gate.py). The app
    # gates on the review's first object (AppState.handleReview uses `objects.first`), so mirror
    # that here. Disarm + global snooze were already handled household-wide above.
    ev_label = body.labels[0] if body.labels else "object"
    ev_zones = body.zones or []
    ev_score = body.score or 0.0
    now = time.time()

    def _focus_snooze(token: str) -> float:
        """This device's iOS Focus mute, stored apart from the soft-prefs blob (see
        /v1/device-prefs). FAIL-OPEN: any unreadable value reads as "not muted"."""
        raw = db.get_config(f"focus:{token}")
        if not raw:
            return 0.0
        try:
            return float(json.loads(raw).get("until") or 0)
        except Exception:  # noqa: BLE001 — fail-open
            return 0.0

    claimed: list[str] = []
    busy: list[str] = []
    # What the push log is keyed on. A review push: the review. A smart alert: its OWN collapse id
    # (1.31.1) — several smart alerts can share one review (two cars arriving together are one
    # Frigate review; a parked car's arrival and departure hours later are one long event, and
    # /api/review/event/<id> returns the same review for both — measured on this Frigate), so keying
    # them on (review, kind) swallowed the second car and the departure as "already sent". A smart
    # alert with no review (a pickup nobody was reviewed for) is now logged too, so a bridge retry
    # after one phone's transient failure no longer re-buzzes the phones that already got it.
    log_key = (body.collapse_id or body.review_id) if body.kind else body.review_id

    def _cooldown_gate(token: str) -> tuple[bool, str]:
        """The app's per-camera Alert Cooldown (1.41.0): a NEW alert on a camera this phone was
        alerted for less than its cooldown ago is skipped. Only first-stage review alerts; a re-post
        of the same review, follow-ups and smart alerts always pass. Fail-open."""
        if follow_up or body.kind or not body.camera or not body.review_id:
            return True, ""
        try:
            prefs = json.loads(db.get_config(f"prefs:{token}") or "{}")
            per = prefs.get("camera_cooldowns") or {}
            seconds = float(per.get(body.camera, prefs.get("default_cooldown", 0)) or 0)
            if seconds <= 0:
                return True, ""
            last_ts, _, last_review = (db.get_config(f"cooldown:{token}:{body.camera}", "") or "").partition("|")
            if last_review and last_review != body.review_id and now - float(last_ts or 0) < seconds:
                return False, f"cooldown {int(seconds)}s on {body.camera}"
        except Exception:  # noqa: BLE001 — fail-open: a cooldown hiccup never costs an alert
            pass
        return True, ""

    def device_gate(token: str) -> tuple[bool, str]:
        deliver, reason = _prefs_gate(token)
        if deliver:
            cool, why = _cooldown_gate(token)
            if not cool:
                return False, why
        if not deliver or not log_key:
            return deliver, reason
        # Per-phone, per-review history: never the same phase twice (a second AI description for
        # another object in the review, a bridge retry, a re-POST after a relay restart), and never a
        # follow-up that would show exactly what the phone already shows.
        try:
            sent = db.pushes_for(log_key, token)
            if follow_up and sent and sent[-1]["content_hash"] == content_hash:
                return False, f"unchanged {phase} for {log_key}"
            claim = db.claim_push(log_key, token, phase, content_hash)
            if claim == "busy":
                busy.append(token)
                return False, f"{phase} for {log_key} is in flight in another request"
            if claim != "claimed":
                return False, f"{phase} already sent for {log_key}"
        except Exception as exc:  # noqa: BLE001 — a log hiccup must never cost a real alert
            return True, f"{reason} (push log unavailable: {exc!r})"
        claimed.append(token)
        return True, reason

    def _prefs_gate(token: str) -> tuple[bool, str]:
        prefs_raw = db.get_config(f"prefs:{token}")
        focus_until = _focus_snooze(token)
        if prefs_raw:
            try:
                prefs = json.loads(prefs_raw)
                # Merge the separately-stored Focus mute in at evaluation time so gate.py stays the
                # single place that decides delivery (and stays unit-testable on a plain dict).
                if isinstance(prefs, dict) and focus_until:
                    prefs["focus_snoozed_until"] = focus_until
                return gate.would_deliver(
                    prefs, body.camera, ev_label, ev_zones, ev_score, now
                )
            except Exception as exc:  # noqa: BLE001 — FAIL-OPEN: never suppress on a parse error
                return True, f"fail-open: prefs parse {exc!r}"
        # No soft prefs synced yet, but a Focus mute still has to apply — it's set from the widget
        # extension, which can reach the relay before the app ever syncs a full blob.
        if focus_until and now < focus_until:
            return False, "focus snooze"
        # Older app that hasn't synced per-device prefs yet → household per-camera mute fallback.
        if body.camera:
            raw = db.get_config(f"muted_cameras:{code}", "")
            if raw:
                try:
                    if body.camera in set(json.loads(raw)):
                        return False, "household camera muted"
                except Exception:
                    pass
        return True, "no per-device prefs"

    result: dict = {}
    try:
        result = await apns.deliver_to_pairing(
            code, payload, collapse_id=collapse_id, gate=device_gate
        )
    finally:
        # A phone whose send failed — or a send that raised outright — gets its claim back, so the
        # bridge's retry can still reach it (the phones that DID get it are skipped, not re-buzzed).
        delivered_set = set(result.get("delivered") or [])
        if not follow_up and not body.kind and body.camera and body.review_id:
            for token in delivered_set:
                try:
                    db.set_config(f"cooldown:{token}:{body.camera}", f"{now}|{body.review_id}")
                except Exception:  # noqa: BLE001
                    pass
        for token in set(claimed):
            try:
                if token in delivered_set:
                    db.mark_push_sent(log_key, token, phase)
                else:
                    db.release_push(log_key, token, phase)
            except Exception:  # noqa: BLE001
                pass
    # Live Activity for a person on camera — only for phones that just got THIS alert (so every mute,
    # snooze and per-device gate above applies), only on the first stage (not the silent final-GIF or
    # the description follow-ups), and off the request path so it can never delay or fail the alert.
    if (result.get("delivered") and not body.silent and not body.is_description and not body.announce
            and not body.kind and not follow_up):
        _keep(asyncio.create_task(liveactivity.on_person_alert(
            result["delivered"], body.camera, body.camera_name, title, text, body.review_id, body.labels,
            who=la_who, zones=body.zones)))
    # If ANY reachable device failed for a TRANSIENT reason (APNs timeout / 5xx / 429 — NOT a
    # permanent bad-token prune, and NOT a per-device mute), signal failure so the bridge leaves the
    # stage unstamped and retries on the review's next update. Previously this only fired when EVERY
    # device failed, so a single phone's transient APNs blip while the others succeeded permanently
    # dropped that phone's alert. Fail-open (a dropped security alert is the worst outcome) wins.
    # TRADEOFF: the bridge re-POSTs the whole pairing, so phones that already got it are re-sent —
    # collapse_id replaces the banner in place (no visible duplicate), though a non-silent re-send
    # can re-buzz. Bounded: retries only on subsequent MQTT updates of the same review, not a loop.
    transient_failed = result["failed"] - result["pruned"]
    if result["devices"] > 0 and transient_failed > 0:
        raise HTTPException(status_code=503,
                            detail=f"{transient_failed} of {result['devices']} deliveries failed transiently — retry")
    # A phone skipped because ANOTHER request is mid-send for it is not done yet: that send can still
    # fail, and its own caller may be gone (the bridge's 10 s POST timeout fired and this request IS
    # its retry). Reporting success here let the bridge stamp the alert as sent while the only send
    # in flight failed — a missed alert. Ask for a retry; by then it is either sent or released.
    if busy:
        raise HTTPException(status_code=503,
                            detail=f"{len(busy)} deliver{'y' if len(busy) == 1 else 'ies'} still in flight — retry")
    return {"ok": result["sent"] > 0 or result["devices"] == 0, **result}


@app.post("/v1/ai-cameras")
def ai_cameras(body: AICamerasIn, _: None = Depends(rate_limit)) -> dict:
    """The app syncs which cameras have AI descriptions in notifications turned OFF, per household."""
    code = _require_pairing(body.pairing_code)
    db.set_config(f"ai_desc_disabled:{code}", json.dumps(sorted(set(body.disabled))))
    return {"ok": True, "disabled": sorted(set(body.disabled))}


@app.post("/v1/muted-cameras")
def muted_cameras(body: MutedCamerasIn, _: None = Depends(rate_limit)) -> dict:
    """The app syncs which cameras have notifications turned OFF entirely, per household, so
    app-closed pushes for a muted camera are suppressed at the relay (the in-app per-camera
    toggle otherwise only gates foreground delivery)."""
    # Muting cameras suppresses real app-closed alerts, so require the household code (uniform with
    # the mode/ring endpoints and fail-safe: refuse if the relay has no code configured) rather than
    # trusting whatever code the caller names its bucket with.
    code = _require_pairing(body.pairing_code)
    db.set_config(f"muted_cameras:{code}", json.dumps(sorted(set(body.muted))))
    return {"ok": True, "muted": sorted(set(body.muted))}


@app.post("/v1/device-prefs")
def device_prefs(body: DevicePrefsIn, _: None = Depends(rate_limit)) -> dict:
    """Each device syncs its OWN soft notification prefs here (per-camera/object/zone mutes, quiet
    hours, per-camera snoozes, triggers), keyed by device token, so app-closed pushes are gated per
    device exactly as the foreground app would. Fired on any settings change and on foreground."""
    # These prefs are consumed FAIL-CLOSED by gate.py (an affirmative mute/quiet-hours/snooze
    # suppresses delivery) — unlike every sibling mutating endpoint, this one had no pairing check
    # at all, so anyone who obtained a device token (a bearer secret, but not the household secret)
    # could silently mute that phone's real alerts. Require the same household code the storage key
    # (device_token) doesn't otherwise need, uniform with muted-cameras/gate/mode.
    _require_pairing(body.pairing_code)
    token = body.device_token.strip()
    prefs = dict(body.prefs or {})
    # Defense in depth for the soft-only invariant (see gate.py): even if an app build ever includes
    # them, strip Disarm / global Snooze — a stale copy here would suppress live alerts after a
    # household re-arm from a widget/Siri. Those two stay real-time household state via /v1/gate.
    prefs.pop("disarmed", None)
    prefs.pop("snoozed_until", None)
    # The per-device Focus mute lives in its OWN key, never inside this blob — two different
    # writers touch them (the main app POSTs the full prefs blob; the Focus filter, running in the
    # widget extension, knows only the Focus deadline), and this endpoint REPLACES what it stores.
    # Sharing one key would let a Focus-filter write wipe the phone's camera mutes and triggers.
    prefs.pop("focus_snoozed_until", None)
    if body.prefs is not None:
        db.set_config(f"prefs:{token}", json.dumps(prefs))
    if body.focus_snoozed_until is not None:
        # Bound the horizon like /v1/gate does: the Focus filter writes a long backstop deadline in
        # case iOS never delivers the "Focus ended" callback, and an unclamped value would mute
        # this phone indefinitely.
        fs = min(max(float(body.focus_snoozed_until), 0.0), time.time() + 24 * 3600)
        db.set_config(f"focus:{token}", json.dumps({"until": fs}))
    # Keep the per-phone HA entity name fresh (and bump updated_at → "last seen") without needing a
    # full re-register. Name-only update — never touches environment/pairing (see db.set_device_name).
    name = (body.device_name or "").strip()[:64]
    if name:
        db.set_device_name(token, name)
    return {"ok": True}


@app.post("/v1/focus-mute")
def focus_mute(body: FocusMuteIn, _: None = Depends(rate_limit)) -> dict:
    """Set THIS device's iOS Focus mute (Do Not Disturb, Sleep, Driving…).

    A separate endpoint from /v1/device-prefs on purpose. The Focus filter runs in the widget
    extension and knows only the deadline — it can't reconstruct the soft-prefs blob. Posting a
    partial body to /v1/device-prefs would be read by an OLDER relay (<= 1.15.0, where `prefs`
    defaulted to `{}`) as "store an empty blob", wiping that phone's camera mutes, quiet hours and
    triggers. Against an old relay this path simply 404s and does nothing, so the app can be
    installed before or after the add-on update without that hazard.

    Per DEVICE, never household: a Focus belongs to one person's phone and must not silence
    everyone's cameras (see gate.would_deliver / FocusSnooze on the app side).
    """
    _require_pairing(body.pairing_code)
    token = body.device_token.strip()
    # Same clamp as /v1/gate and /v1/device-prefs: the filter writes a long backstop deadline in
    # case iOS never reports the Focus ending, and an unclamped value would mute this phone forever.
    until = min(max(float(body.until or 0), 0.0), time.time() + 24 * 3600)
    db.set_config(f"focus:{token}", json.dumps({"until": until}))
    return {"ok": True, "until": until}


@app.post("/v1/mode")
async def set_mode(body: ModeIn, _: None = Depends(rate_limit)) -> dict:
    """HA syncs the house mode (home / night / away) here on every Alarmo state change. It drives
    the house-level camera filter in /v1/notify. Only a known mode is stored; an unrecognized value
    is ignored so the gate keeps failing open (mode unknown → deliver) rather than muting blindly.
    On an ACTUAL change, fans a silent background push to every phone so the app-closed surfaces
    (Lock Screen widget, Control Center) update within seconds instead of on the next app open."""
    # house_mode drives the household camera mute-filter — an unauthenticated setter could silence
    # every alert. The bridge (the only legitimate caller) already sends the pairing code.
    _require_pairing(body.pairing_code)
    mode = (body.mode or "").strip().lower()
    if mode not in gate.MODE_MUTES:
        return {"ok": False, "note": f"unknown mode '{mode}' ignored (fail-open)"}
    changed = (db.get_config("house_mode", "") or "") != mode
    db.set_config("house_mode", mode)
    woken = 0
    if changed and PAIRING_CODE and apns.is_configured():
        payload = {"aps": {"content-available": 1}, "house_mode": mode}
        for row in db.devices_for(PAIRING_CODE):
            ok, _detail = await apns.send_background(row["device_token"], row["environment"], payload)
            if ok:
                woken += 1
            elif any(k in _detail for k in ("410", "BadDeviceToken", "Unregistered", "BadEnvironmentKeyInToken")):
                # Prune a permanently-dead token here too (parity with deliver_to_pairing) instead of
                # leaving it to fail every silent widget-refresh push until a real alert prunes it.
                # Conditional on this loop's own read of updated_at, same race guard as apns.py.
                db.delete_device_if_unchanged(row["device_token"], row["updated_at"])
        print(f"[mode] {mode} → woke {woken} phones for widget refresh", flush=True)
    return {"ok": True, "mode": mode, "woken": woken}


def _load_mode_map() -> dict | None:
    """The household's custom per-mode mute map ({mode: [cameras]}), or None when unset/corrupt
    (→ gate falls back to the built-in defaults; fail-open all the way down)."""
    raw = db.get_config("mode_map", "")
    if not raw:
        return None
    try:
        m = json.loads(raw)
        return m if isinstance(m, dict) else None
    except json.JSONDecodeError:
        return None


@app.get("/v1/mode")
def get_mode(pairing_code: str = "", _: None = Depends(rate_limit)) -> dict:
    """Current house mode + which cameras it mutes — for the app (to reflect state), the HA bridge,
    and debugging. `armed_by` reports who last requested a change (from the app), for display.
    `map` is the EFFECTIVE per-mode mute matrix (household custom map when set, else defaults) plus
    `map_custom` so the app can show "edited" vs "defaults". When the household `pairing_code` is
    supplied, also reports the household gate (`snoozed_until`/`disarmed`) so the app can SHOW a
    loud "notifications are snoozed/off" banner instead of silently dropping alerts."""
    code = pairing_code.upper().strip()
    code_ok = bool(code and PAIRING_CODE and hmac.compare_digest(code, PAIRING_CODE))
    # Occupancy is sensitive: when REQUIRE_MODE_CODE is enabled, refuse the whole response without a
    # valid household code (see the flag's note for the deploy-ordering constraint).
    if REQUIRE_MODE_CODE and not code_ok:
        raise HTTPException(status_code=403, detail="bad pairing code")
    mode = db.get_config("house_mode", "") or ""
    armed_by = {}
    raw = db.get_config("armed_by", "")
    if raw:
        try:
            armed_by = json.loads(raw)
        except json.JSONDecodeError:
            armed_by = {}
    custom = _load_mode_map()
    mutes_map = {m: gate.resolve_mode_mutes(m, custom) for m in gate.MODE_MUTES}
    out = {"mode": mode, "mutes": gate.resolve_mode_mutes(mode, custom), "armed_by": armed_by,
           "map": mutes_map, "map_custom": custom is not None,
           "cameras": _mode_map_cameras(custom)}
    if code_ok:
        g = {}
        graw = db.get_config(f"gate:{code}")
        if graw:
            try:
                g = json.loads(graw)
            except json.JSONDecodeError:
                g = {}
        snoozed = float(g.get("snoozed_until") or 0)
        active = snoozed > time.time()
        out["snoozed_until"] = snoozed if active else 0
        out["disarmed"] = bool(g.get("disarmed"))
        # Attribution rides along only while the gate is actually suppressing — an expired snooze
        # reports 0 above, so naming who set it then would be noise in the banner.
        if active or out["disarmed"]:
            out["gate_by"] = str(g.get("by") or "")
            try:
                out["gate_at"] = float(g.get("at") or 0)
            except (TypeError, ValueError):
                out["gate_at"] = 0.0
    return out


# Known camera roster fallback for the mode editor — the always-alerting cameras (Front_Driveway,
# doorbell) appear in NO mute list, so a union of the mute lists alone would omit exactly them.
_CAMERA_ROSTER_FALLBACK = ["Front_Driveway", "doorbell", "Side_Gate", "Backyard_Wide", "Garage",
                           "Living_Room_Wide", "Ryleighs_Rm", "movie_room", "zachs_room"]


def _mode_map_cameras(custom: dict | None) -> list:
    """Full camera roster for the mode editor: what the app last sent with the map, else the known
    roster plus every camera named anywhere in the effective map (so the editor always shows every
    camera — including the never-muted ones a mute-list union would miss)."""
    if isinstance(custom, dict) and isinstance(custom.get("_cameras"), list):
        return [c for c in custom["_cameras"] if isinstance(c, str) and c]
    names: list = list(_CAMERA_ROSTER_FALLBACK)
    for m in gate.MODE_MUTES:
        for c in gate.resolve_mode_mutes(m, custom):
            if c not in names:
                names.append(c)
    return names


@app.post("/v1/mode-map")
def set_mode_map(body: ModeMapIn, _: None = Depends(rate_limit)) -> dict:
    """Save the household's per-mode camera alert matrix (from the app's House Mode Alerts editor).
    Household-wide by design — one map per pairing code, every phone follows it. Stored as MUTE
    lists (fail-open: an unlisted/new camera always alerts). Bumps `mode_map_seq` so the bridge
    re-syncs Frigate's per-camera alert switches to match."""
    _require_pairing(body.pairing_code)
    if body.reset:
        db.set_config("mode_map", "")
        db.set_config("mode_map_seq", str(int(time.time())))
        return {"ok": True, "reset": True, "map": dict(gate.MODE_MUTES)}
    if not isinstance(body.mutes, dict):
        raise HTTPException(status_code=400, detail="mutes must be an object of mode → [cameras]")
    clean: dict = {}
    for m in gate.MODE_MUTES:                      # only known modes; ignore junk keys
        v = body.mutes.get(m)
        if isinstance(v, list):
            clean[m] = [str(c) for c in v if isinstance(c, str) and c][:64]
    if not clean:
        raise HTTPException(status_code=400, detail="no valid mode lists in mutes")
    # Modes the app didn't send keep their previous custom list (or defaults if none).
    prev = _load_mode_map() or {}
    merged = {m: clean.get(m, prev.get(m, gate.MODE_MUTES[m])) for m in gate.MODE_MUTES}
    if body.cameras:
        merged["_cameras"] = [str(c) for c in body.cameras if isinstance(c, str) and c][:64]
    elif isinstance(prev.get("_cameras"), list):
        merged["_cameras"] = prev["_cameras"]
    merged["_by"] = (body.by or "")[:64]
    merged["_at"] = time.time()
    db.set_config("mode_map", json.dumps(merged))
    db.set_config("mode_map_seq", str(int(time.time())))
    print(f"[mode-map] updated by {body.by or '?'}: " +
          ", ".join(f"{m} mutes {len(merged[m])}" for m in gate.MODE_MUTES), flush=True)
    return {"ok": True, "map": {m: merged[m] for m in gate.MODE_MUTES}}


@app.post("/v1/set-mode")
def set_mode_request(body: SetModeIn, _: None = Depends(rate_limit)) -> dict:
    """The app requests an arm/disarm. We persist the request (consume-once via a monotonic seq) for
    the bridge to publish to HA over MQTT; HA arms Alarmo, whose resulting state flows back through
    `apexsight/mode` → house_mode → the app + cameras. SECURITY: disarm (mode=home) must carry the
    Alarmo `code` — validated by Alarmo itself, so the public pairing code alone can't disarm."""
    # Actuates the physical alarm — require the household pairing code for ALL modes (the app sends
    # it); disarm additionally requires the Alarmo code below.
    _require_pairing(body.pairing_code)
    mode = (body.mode or "").strip().lower()
    if mode not in ("home", "away", "night"):
        raise HTTPException(status_code=400, detail="unknown mode")
    # Disarm requires the Alarmo code in the request (HA/Alarmo does the actual validation). Reject a
    # code-less disarm here so a bare pairing-code POST can't even form one.
    if mode == "home" and not (body.code or "").strip():
        raise HTTPException(status_code=403, detail="disarm requires the alarm code")

    by = db.device_name_for(body.device_token.strip()) if body.device_token.strip() else ""
    # Atomic seq allocation (see db.next_mode_request_seq) — replaces a read-then-write that let two
    # concurrent requests mint the same seq and drop one command.
    seq = db.next_mode_request_seq()
    now = time.time()
    db.set_config("mode_request", json.dumps(
        {"seq": seq, "mode": mode, "by": by, "code": (body.code or "").strip(), "ts": now}
    ))
    # Record who requested it for the who-armed sensor (the app + HA show this).
    db.set_config("armed_by", json.dumps({"by": by, "mode": mode, "ts": now}))
    # Never log the code.
    print(f"[set-mode] request seq={seq} mode={mode} by={by or '?'}", flush=True)
    return {"ok": True, "seq": seq, "mode": mode, "by": by}


@app.post("/v1/style")
def set_style(body: StyleIn, _: None = Depends(rate_limit)) -> dict:
    """The iOS app saves its notification style here, keyed by pairing code, so the
    relay can render app-closed pushes the way the user configured in the GUI."""
    code = _require_pairing(body.pairing_code)
    db.set_config(f"style:{code}", json.dumps(body.style))
    return {"ok": True}


@app.post("/v1/gate")
def set_gate(body: GateIn, _: None = Depends(rate_limit)) -> dict:
    """The iOS app mirrors its Disarm / Snooze state here so app-closed pushes are
    suppressed while disarmed or snoozed, matching the in-app delivery gate."""
    # Disarm/snooze suppress real alerts — require the household code, and fail safe (refuse) if the
    # relay has none configured, so nothing can silence the house without the secret.
    code = _require_pairing(body.pairing_code)
    # Bound the snooze horizon so a leaked pairing code can't silence the household indefinitely by
    # posting a far-future timestamp. A real in-app snooze is always well under this; `disarmed` is a
    # deliberate toggle the app re-asserts on every foreground, so it self-heals.
    snooze = float(body.snoozed_until or 0)
    max_snooze = time.time() + 24 * 3600
    if snooze > max_snooze:
        snooze = max_snooze
    db.set_config(
        f"gate:{code}",
        json.dumps({
            "disarmed": bool(body.disarmed),
            "snoozed_until": snooze,
            # Attribution, so the app's banner can say WHO silenced the house and WHEN instead of
            # just that it's silent. Only stamped while the gate is actually suppressing something
            # — a plain "resume" shouldn't leave a name behind implying someone muted anything.
            "by": (body.by or "").strip()[:64] if (snooze or body.disarmed) else "",
            "at": time.time() if (snooze or body.disarmed) else 0,
        }),
    )
    return {"ok": True}


@app.post("/v1/recap")
def set_recap(body: RecapIn, _: None = Depends(rate_limit)) -> dict:
    """The iOS app saves its Daily Recap schedule here so the relay can send the
    summary at the chosen local time even when the app is fully closed."""
    code = _require_pairing(body.pairing_code)
    # Clamp to valid ranges: datetime.timezone rejects an offset of >= +-24h, which would make the
    # recap scheduler raise every tick and silently kill the household's daily recap forever; an
    # out-of-range hour/minute would mean it never fires.
    db.set_config(
        f"recap:{code}",
        json.dumps({
            "enabled": bool(body.enabled),
            "hour": max(0, min(23, int(body.hour))),
            "minute": max(0, min(59, int(body.minute))),
            "tz_offset": max(-86399, min(86399, int(body.tz_offset))),
            "morning_enabled": bool(body.morning_enabled),
            "morning_hour": max(0, min(23, int(body.morning_hour))),
            "morning_minute": max(0, min(59, int(body.morning_minute))),
        }),
    )
    return {"ok": True}


# Tapo C246D telephoto pan/tilt: analog joystick, tap-to-aim, live aim box, saved spots (1.32.0).
# Registered last so it can share `_require_pairing` and both limiters defined above.
app.include_router(ptz.build_router(_require_pairing, rate_limit, ptz_rate_limit))
