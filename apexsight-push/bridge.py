#!/usr/bin/env python3
"""ApexSight Push Bridge.

Subscribes to Frigate's MQTT review stream and forwards each new alert to your
ApexSight push relay. Holds NO Apple secrets — just your relay URL + a pairing
code. The relay signs and delivers the actual APNs push.

All configuration comes from environment variables (set by run.sh from the HA
addon options + MQTT service):

  RELAY_URL          e.g. https://relay.plexserver525.com
  PAIRING_CODE       e.g. APEX-7F3K-2Q9P  (shown in the app)
  FRIGATE_BASE_URL   externally-reachable Frigate URL for snapshots/GIFs
  FRIGATE_RTSP_HOST  Frigate's LAN host; the bridge's own API reads go to <host>:5000
  FRIGATE_API_URL    optional override for that LAN API base URL (add-on option frigate_api_url)
  TOPIC              MQTT topic (default frigate/reviews)
  ALERTS_ONLY        "true" → only severity=alert; else also detections
  MQTT_HOST/PORT/USER/PASSWORD
"""
import datetime
import json
import math
import os
import queue
import re
import sqlite3
import sys
import threading
import time

import paho.mqtt.client as mqtt
import requests

# Package pickup / vehicle home-away / lingering (1.31.0). A sibling module: the Dockerfile copies it
# next to /bridge.py, which is on sys.path[0] for `python3 /bridge.py`.
import health
import smart_alerts

RELAY_URL = os.environ.get("RELAY_URL", "").rstrip("/")
PAIRING_CODE = os.environ.get("PAIRING_CODE", "").upper().strip()
FRIGATE_BASE_URL = os.environ.get("FRIGATE_BASE_URL", "").rstrip("/")
# FRIGATE_BASE_URL is the PUBLIC, login-gated hostname the phones use: an unauthenticated GET there
# is a 401 (the same trap as the 1.27.1 talk-live fix). Every server-side read below — the event's
# best frame, the recordings probe, the AI review story — went there and got a 401 on every alert,
# so the AI story never arrived and the follow-up push always waited out the full 25s poll.
# Server-side reads go to Frigate's unauthenticated LAN API port instead. This URL is for the
# bridge's OWN requests only and must never go into a payload: phones can't reach it off-LAN.
_FRIGATE_LAN_HOST = (os.environ.get("FRIGATE_RTSP_HOST") or "").strip().split(":", 1)[0]
FRIGATE_API_URL = (os.environ.get("FRIGATE_API_URL")
                   or (f"http://{_FRIGATE_LAN_HOST}:5000" if _FRIGATE_LAN_HOST else FRIGATE_BASE_URL)
                   ).rstrip("/")
TOPIC = os.environ.get("TOPIC", "frigate/reviews")
ALERTS_ONLY = os.environ.get("ALERTS_ONLY", "true").lower() in ("true", "1", "yes")
# Frigate 0.18 Profiles: activating one applies every camera's alert override atomically, replacing
# 18 Home Assistant switch calls with a single MQTT publish. Off => always use the switch path.
USE_FRIGATE_PROFILES = os.environ.get("USE_FRIGATE_PROFILES", "true").lower() in ("true", "1", "yes")
FRIGATE_PROFILE_TOPIC = os.environ.get("FRIGATE_PROFILE_TOPIC", "frigate/profile/set")

# Frigate's per-object events topic (same prefix as the reviews topic) — accumulated
# into the shared relay DB so the relay can build the daily recap without querying
# Frigate over HTTP. The relay reads from the same SQLite file.
EVENTS_TOPIC = (TOPIC[: -len("/reviews")] + "/events") if TOPIC.endswith("/reviews") else "frigate/events"
FRIGATE_TOPIC_PREFIX = TOPIC[: -len("/reviews")] if TOPIC.endswith("/reviews") else "frigate"
# House mode (home/night/away) — an HA automation publishes it here on Alarmo state change; we
# forward it to the relay's /v1/mode so app-closed pushes follow the mode. Retained, so a bridge
# restart re-reads the current mode immediately.
MODE_TOPIC = os.environ.get("MODE_TOPIC", "apexsight/mode")
# App→HA arm/disarm requests. The app POSTs /v1/set-mode; the relay persists a consume-once request;
# the bridge publishes it here for an HA automation to arm Alarmo. Non-retained (a request is a
# one-shot command, never a state to replay).
MODE_SET_TOPIC = os.environ.get("MODE_SET_TOPIC", "apexsight/mode/set")
# How long an unpublished arm/disarm request may still be retried. Long enough to ride out a broker
# or HA restart, short enough that a command can never surface as a surprise later — an arm/disarm
# firing minutes after the tap is its own safety bug.
MODE_REQUEST_MAX_AGE_S = float(os.environ.get("MODE_REQUEST_MAX_AGE_S", "120"))
# Doorbell ring — an HA automation publishes here on the doorbell button press; we forward it to the
# relay's /v1/doorbell-ring, which sends a VoIP push so the phones ring via CallKit.
DOORBELL_TOPIC = os.environ.get("DOORBELL_TOPIC", "apexsight/doorbell")
DB_PATH = os.path.join(os.environ.get("APEX_DATA_DIR", "/data"), "relay.db")

# Per-phone HA entities (v1.7.0). The relay stores each iPhone's user-set name in the shared DB;
# the bridge (the only process with an MQTT connection) publishes each phone to Home Assistant via
# MQTT discovery, so the user sees every registered phone by name — the foundation for the
# "who armed" / arm-from-app automations. Discovery prefix is HA's default unless overridden.
DISCOVERY_PREFIX = os.environ.get("MQTT_DISCOVERY_PREFIX", "homeassistant")
PHONE_STATE_PREFIX = "apexsight/phone"
PHONE_PUBLISH_INTERVAL = int(os.environ.get("PHONE_PUBLISH_INTERVAL", "30") or "30")
# object_ids we've published discovery for, so a phone that unregisters gets its entity removed.
_published_phones: set[str] = set()
# HA device groupings (tidy the entities under two devices in the HA UI).
PHONES_DEVICE = {"identifiers": ["apexsight_phones"], "name": "ApexSight Phones",
                 "manufacturer": "ApexSight", "model": "Push Relay"}
HOUSE_DEVICE = {"identifiers": ["apexsight_house"], "name": "ApexSight House",
                "manufacturer": "ApexSight", "model": "Push Relay"}

# Doorbell talkback (v1.10.0) — the relay can play audio to the Aqara doorbell speaker. The bridge
# exposes it to HA: a "reachable" connectivity sensor, a "last talkback" sensor, and a press-button
# per saved clip; plus command topics an HA automation can publish to (e.g. a TTS media URL).
DOORBELL_IP = os.environ.get("DOORBELL_IP", "").strip()
DOORBELL_PLAY_URL_TOPIC = "apexsight/doorbell/play_url"     # payload: an http(s)/rtsp audio URL
DOORBELL_PLAY_CLIP_TOPIC = "apexsight/doorbell/play_clip"   # payload: a saved-preset slug
DOORBELL_SAY_TOPIC = "apexsight/doorbell/say"              # payload: plain text → HA TTS → door
DOORBELL_SAY_STATE = "apexsight/doorbell/say_state"
DOORBELL_TALK_STATE = "apexsight/doorbell/last_talk"
# HA TTS: with homeassistant_api:true the add-on gets a SUPERVISOR_TOKEN and can reach HA at
# http://supervisor/core. We synthesize text with tts_get_url, fetch the audio, and play it at the
# door via the relay's clip endpoint — so `say` speaks any text in the household's TTS voice.
HA_CORE_URL = "http://supervisor/core"
SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
DOORBELL_TTS_ENGINE = os.environ.get("DOORBELL_TTS_ENGINE", "cloud").strip() or "cloud"
DOORBELL_REACHABLE_STATE = "apexsight/doorbell/reachable"
DOORBELL_DEVICE = {"identifiers": ["apexsight_doorbell"], "name": "ApexSight Doorbell",
                   "manufacturer": "ApexSight", "model": "Talkback"}
_published_clip_buttons: set[str] = set()

MQTT_HOST = os.environ.get("MQTT_HOST", "core-mosquitto")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883") or "1883")
MQTT_USER = os.environ.get("MQTT_USER", "")
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD", "")

# Per-review notification stages already sent: "alert" (the instant push) and
# "final" (the follow-up push carrying the complete GIF). Keyed by review id so a
# review that emits new→update→end fires at most once per stage. TTL-bounded so
# it can't grow forever.
_notified: dict[str, dict[str, float]] = {}
_NOTIFIED_TTL = 3600
# Stages currently dispatched to a worker thread but not yet confirmed (2xx) or failed — set
# right before a worker starts, cleared in its `finally` regardless of outcome. Bounded by the
# lifetime of an in-flight POST (_post_to_relay's own retry loop, ~33s worst case), so unlike
# `_notified` it needs no separate TTL sweep.
_in_flight: dict[str, set[str]] = {}

# HomeKit-style AI-description follow-up: Frigate writes a GenAI description a few seconds AFTER the
# event (published on `frigate/tracked_object_update`). Send the instant alert first, then a
# follow-up that REPLACES it in place (shared collapse id) once the description lands. The relay
# enforces the household's per-camera opt-out (synced from the app).
DESC_TOPIC = os.environ.get("DESC_TOPIC", "frigate/tracked_object_update")
AI_DESCRIPTIONS = os.environ.get("AI_DESCRIPTIONS", "true").lower() in ("true", "1", "yes")

# tracked-object (detection) id -> {review_id, title, camera, apex_url, media, _t} from the alert,
# so a later description update can be matched back to the same notification.
_pending: dict[str, dict] = {}
_described: dict[str, float] = {}
_PENDING_TTL = 900

# tracked-object id -> (zones it has been in, last seen), from frigate/events. A review lists every
# object on the camera while it was open, not just the one that made it an ALERT: at 13:55 on
# 2026-12-06 the doorbell review began with the Amazon driver on the far sidewalk (no zone, a plain
# detection) and only became an alert 44 s later when he reached the porch. The push's picture and
# its description were taken from the far-sidewalk track — "someone across the street" labelled
# Front Door. Knowing each object's zones lets the push use the one that is actually at the door.
_event_zones: dict[str, tuple[set, float]] = {}
_EVENT_ZONES_TTL = 3600
# review id -> what the last confirmed push for it carried ({"snapshot_url", "thumbnail_url",
# "story"}), so the description follow-up never swaps an older picture back in, and never replaces
# the final push's Frigate review story with a single object's sentence.
_review_media: dict[str, dict] = {}


def _concise(desc: str, limit: int = 180) -> str:
    """Trim a verbose GenAI paragraph to a notification-friendly first sentence."""
    desc = " ".join((desc or "").split())
    if not desc:
        return ""
    for sep in (". ", "! ", "? "):
        i = desc.find(sep)
        if 0 < i <= limit:
            return desc[: i + 1]
    return desc if len(desc) <= limit else desc[: limit - 1].rstrip() + "\u2026"


def _prune_pending() -> None:
    now = time.time()
    for k in [k for k, v in list(_pending.items()) if now - v.get("_t", 0) > _PENDING_TTL]:
        _pending.pop(k, None)
    for k in [k for k, t in list(_described.items()) if now - t > _PENDING_TTL]:
        _described.pop(k, None)
    for k in [k for k, v in list(_event_zones.items()) if now - v[1] > _EVENT_ZONES_TTL]:
        _event_zones.pop(k, None)
    for k in [k for k, v in list(_review_media.items()) if now - v.get("_t", 0) > _NOTIFIED_TTL]:
        _review_media.pop(k, None)


def _note_event_zones(after: dict) -> None:
    """Remember which zones a tracked object has been in (frigate/events `entered_zones` +
    `current_zones`). Union over the track's life: an object that reached the porch and walked
    back out is still the one that made the alert."""
    eid = after.get("id") if isinstance(after, dict) else None
    if not eid:
        return
    zones = {str(z) for z in (after.get("entered_zones") or []) + (after.get("current_zones") or []) if z}
    old = _event_zones.get(eid)
    _event_zones[eid] = ((old[0] if old else set()) | zones, time.time())


def _alert_detections(data: dict) -> list:
    """The review's detections that belong to the ALERT: those seen in one of the review's zones.

    Falls back gracefully — never to an empty list when there are detections:
      * no review zones (a camera without zones)       → every detection, as before;
      * some detection known to be in a review zone     → just those;
      * none known yet, some not seen on frigate/events → the unknown ones (the zone update for the
        object that escalated the review can trail the review message by a frame) rather than the
        ones known to be outside every zone;
      * otherwise                                      → every detection, as before."""
    dets = list(data.get("detections", []) or [])
    review_zones = {str(z) for z in (data.get("zones", []) or []) if z}
    if not dets or not review_zones:
        return dets
    inside = [d for d in dets if d in _event_zones and _event_zones[d][0] & review_zones]
    if inside:
        return inside
    unknown = [d for d in dets if d not in _event_zones]
    if unknown and len(unknown) < len(dets):
        return unknown
    return dets


def log(*a):
    print("[bridge]", *a, file=sys.stdout, flush=True)


def _ensure_recap_table() -> None:
    """The relay's db.init() also creates this — but the bridge may write first."""
    try:
        with sqlite3.connect(DB_PATH, timeout=10) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS recap_events ("
                " pairing_code TEXT NOT NULL, event_id TEXT NOT NULL, camera TEXT,"
                " label TEXT, sub_label TEXT, ts REAL NOT NULL,"
                " PRIMARY KEY (pairing_code, event_id))"
            )
            conn.commit()
    except Exception as exc:
        log("recap table init failed:", exc)


def _record_event(after: dict) -> None:
    """Upsert a Frigate tracked-object event into the shared DB for the daily recap.
    Upserting by id keeps the latest sub-label (e.g. a person resolving to a face)."""
    event_id = after.get("id")
    if not event_id:
        return
    sub = after.get("sub_label")
    if isinstance(sub, list):
        sub = sub[0] if sub else None
    ts = after.get("start_time") or time.time()
    try:
        with sqlite3.connect(DB_PATH, timeout=10) as conn:
            conn.execute(
                "INSERT INTO recap_events(pairing_code, event_id, camera, label, sub_label, ts) "
                "VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(pairing_code, event_id) DO UPDATE SET "
                "  camera=excluded.camera, label=excluded.label, "
                "  sub_label=excluded.sub_label, ts=excluded.ts",
                (PAIRING_CODE, event_id, after.get("camera"), after.get("label"), sub, float(ts)),
            )
            conn.commit()
    except Exception as exc:
        log("recap event write failed:", exc)


def _phone_slug(token: str) -> str:
    """Stable, HA-safe object id fragment from a device token (tokens are hex)."""
    return "".join(ch for ch in token[:16].lower() if ch.isalnum()) or "phone"


def _get_cfg(key: str, default=None):
    """Read a value from the relay's shared config table (bridge has no app.db import)."""
    try:
        with sqlite3.connect(DB_PATH, timeout=10) as conn:
            r = conn.execute("SELECT value FROM config WHERE key = ?", (key,)).fetchone()
            return r[0] if r else default
    except Exception as exc:
        log("cfg read failed:", exc)
        return default


def _set_cfg(key: str, value: str) -> None:
    try:
        with sqlite3.connect(DB_PATH, timeout=10) as conn:
            conn.execute(
                "INSERT INTO config(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            conn.commit()
    except Exception as exc:
        log("cfg write failed:", exc)


def _read_devices() -> list[dict]:
    """Read registered phones from the shared relay DB. Defensive about the device_name column:
    on a just-migrated DB the bridge may query a hair before the relay's ALTER TABLE lands."""
    try:
        with sqlite3.connect(DB_PATH, timeout=10) as conn:
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    "SELECT device_token, pairing_code, environment, platform, device_name, updated_at "
                    "FROM devices"
                ).fetchall()
            except sqlite3.OperationalError:
                rows = conn.execute(
                    "SELECT device_token, pairing_code, environment, platform, updated_at FROM devices"
                ).fetchall()
            return [dict(r) for r in rows]
    except Exception as exc:
        log("device read failed:", exc)
        return []


def _phone_notification_state(code: str, token: str) -> dict:
    """Per-phone notification posture, for the entity's attributes — genuinely automatable state:
    household Disarm/Snooze (from gate:{code}) + this device's muted-camera count and quiet hours
    (from prefs:{token}). Fail-soft: any missing/bad blob → 'Active' (mirrors the relay's fail-open)."""
    out = {"notifications": "Active", "muted_cameras": 0, "quiet_hours": False}
    graw = _get_cfg(f"gate:{code}")
    if graw:
        try:
            g = json.loads(graw)
            if g.get("disarmed"):
                out["notifications"] = "Disarmed"
            elif g.get("snoozed_until", 0) and time.time() < float(g["snoozed_until"]):
                out["notifications"] = "Snoozed"
        except Exception:
            pass
    praw = _get_cfg(f"prefs:{token}")
    if praw:
        try:
            p = json.loads(praw)
            out["muted_cameras"] = len(p.get("cameras_disabled", []) or [])
            out["quiet_hours"] = bool((p.get("quiet_hours", {}) or {}).get("enabled"))
        except Exception:
            pass
    return out


def _publish_house_entities(client) -> None:
    """House-level sensors: the current arm stage (Home/Night/Away) and who last set it. Grouped
    under an 'ApexSight House' device. This is the headline the user asked for — the entity that
    shows 'what stage it's armed at', not just a phone's last-seen."""
    mode = (_get_cfg("house_mode", "") or "").strip().lower()
    label = {"home": "Home", "night": "Night", "away": "Away"}.get(mode, "Unknown")
    # Which cameras this mode mutes — pulled from the relay (single source of truth = gate.MODE_MUTES)
    # so this attribute never drifts from the actual delivery filter. Best-effort.
    mutes = []
    try:
        # The relay requires the household code for /v1/mode (1.40.0): it reports occupancy.
        r = requests.get(f"{RELAY_URL}/v1/mode", params={"pairing_code": PAIRING_CODE}, timeout=5)
        if r.ok:
            mutes = r.json().get("mutes", []) or []
    except Exception:
        pass
    armed_by = {}
    raw = _get_cfg("armed_by")
    if raw:
        try:
            armed_by = json.loads(raw)
        except Exception:
            armed_by = {}

    # Re-publish discovery every cycle (retained, idempotent) so it self-heals across a dropped
    # publish / reconnect — same fix as the phone entities. (The device name already carries
    # "ApexSight House", so the entity names are just "Mode" / "Armed By".)
    client.publish(f"{DISCOVERY_PREFIX}/sensor/apexsight_house_mode/config", json.dumps({
        "name": "Mode", "unique_id": "apexsight_house_mode",
        "state_topic": "apexsight/house/mode", "json_attributes_topic": "apexsight/house/mode_attrs",
        "icon": "mdi:shield-home", "device": HOUSE_DEVICE,
    }), retain=True)
    client.publish(f"{DISCOVERY_PREFIX}/sensor/apexsight_armed_by/config", json.dumps({
        "name": "Armed By", "unique_id": "apexsight_armed_by",
        "state_topic": "apexsight/house/armed_by", "json_attributes_topic": "apexsight/house/armed_by_attrs",
        "icon": "mdi:account-check", "device": HOUSE_DEVICE,
    }), retain=True)

    client.publish("apexsight/house/mode", label, retain=True)
    client.publish("apexsight/house/mode_attrs", json.dumps({
        "raw_mode": mode or "unknown", "muted_cameras": mutes,
    }), retain=True)
    at_iso = ""
    if armed_by.get("ts"):
        at_iso = datetime.datetime.fromtimestamp(
            float(armed_by["ts"]), tz=datetime.timezone.utc
        ).isoformat()
    client.publish("apexsight/house/armed_by", (armed_by.get("by") or "—")[:255], retain=True)
    client.publish("apexsight/house/armed_by_attrs", json.dumps({
        "mode": armed_by.get("mode", ""), "at": at_iso,
    }), retain=True)


def _publish_devices(client) -> None:
    """Reconcile HA MQTT-discovery entities against the current device list. Publishes the house-level
    sensors, then each phone as (1) a last-seen timestamp sensor with rich notification-state
    attributes and (2) an 'online' connectivity binary sensor, grouped under 'ApexSight Phones'.
    Retained + re-published every cycle so entities self-heal; a phone that unregisters is cleared."""
    _publish_house_entities(client)
    _publish_doorbell_entities(client)
    devices = _read_devices()
    current: set[str] = set()
    for d in devices:
        token = d.get("device_token") or ""
        if not token:
            continue
        slug = _phone_slug(token)
        obj = f"apexsight_phone_{slug}"
        current.add(obj)
        name = (d.get("device_name") or "").strip() or f"iPhone {slug[:6]}"
        code = d.get("pairing_code") or ""
        state_topic = f"{PHONE_STATE_PREFIX}/{slug}/state"
        attr_topic = f"{PHONE_STATE_PREFIX}/{slug}/attributes"
        online_topic = f"{PHONE_STATE_PREFIX}/{slug}/online"

        # Re-publish the retained discovery config every cycle (idempotent — HA dedupes). Publishing
        # ONCE was fragile: the first cycle can fire before MQTT finishes connecting, that publish is
        # dropped, and the entity would then never appear. Republishing self-heals across drops,
        # reconnects, and a broker restart — and picks up a renamed phone.
        client.publish(f"{DISCOVERY_PREFIX}/sensor/{obj}/config", json.dumps({
            "name": name, "unique_id": obj, "object_id": obj,
            "state_topic": state_topic, "json_attributes_topic": attr_topic,
            "device_class": "timestamp", "icon": "mdi:cellphone-check", "device": PHONES_DEVICE,
        }), retain=True)
        client.publish(f"{DISCOVERY_PREFIX}/binary_sensor/{obj}_online/config", json.dumps({
            "name": f"{name} Online", "unique_id": f"{obj}_online", "object_id": f"{obj}_online",
            "state_topic": online_topic, "device_class": "connectivity",
            "icon": "mdi:cellphone-wireless", "device": PHONES_DEVICE,
        }), retain=True)
        _published_phones.add(obj)

        updated = int(d.get("updated_at") or 0)
        online = (time.time() - updated) < 900 if updated else False
        last_seen_iso = datetime.datetime.fromtimestamp(
            updated or time.time(), tz=datetime.timezone.utc
        ).isoformat()
        attrs = {
            "name": name,
            "pairing_code": code,
            "environment": d.get("environment") or "",
            "platform": d.get("platform") or "",
            "online": online,
            **_phone_notification_state(code, token),
        }
        client.publish(state_topic, last_seen_iso, retain=True)
        client.publish(attr_topic, json.dumps(attrs), retain=True)
        client.publish(online_topic, "ON" if online else "OFF", retain=True)

    # Remove entities (sensor + online binary_sensor) for phones that unregistered.
    for obj in list(_published_phones - current):
        client.publish(f"{DISCOVERY_PREFIX}/sensor/{obj}/config", "", retain=True)
        client.publish(f"{DISCOVERY_PREFIX}/binary_sensor/{obj}_online/config", "", retain=True)
        _published_phones.discard(obj)


# Built-in per-mode mute defaults — MUST mirror app/gate.py MODE_MUTES (the relay is the source of
# truth; this copy only covers the fallback when no custom map is stored, since bridge.py doesn't
# import the app package). Mute-lists, fail-open: unlisted camera → alerts.
_MODE_MUTES_DEFAULT = {
    "home":  ["Backyard_Wide", "Garage", "Living_Room_Wide", "Ryleighs_Rm",
              "Side_Gate", "movie_room", "zachs_room"],
    "night": ["Living_Room_Wide", "Ryleighs_Rm", "movie_room", "zachs_room"],
    "away":  [],
}
_ALL_CAMERAS_FALLBACK = ["Front_Driveway", "doorbell", "Side_Gate", "Backyard_Wide", "Garage",
                         "Living_Room_Wide", "Ryleighs_Rm", "movie_room", "zachs_room"]


def _ha_switch(entities, on: bool) -> bool:
    """Flip HA switches via the Core API (batch). Returns True only on a confirmed 2xx — the
    caller must NOT mark the sync complete on failure, or Frigate's alert switches could sit
    WRONG (including fail-closed: cameras left muted in Away) until the next heartbeat."""
    if not entities:
        return True
    if not SUPERVISOR_TOKEN:
        return False
    try:
        r = requests.post(
            f"{HA_CORE_URL}/api/services/switch/turn_{'on' if on else 'off'}",
            headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"},
            json={"entity_id": entities}, timeout=15,
        )
        if not (200 <= r.status_code < 300):
            log(f"frigate switch turn_{'on' if on else 'off'} → HTTP {r.status_code} {r.text[:120]}")
            return False
        return True
    except Exception as exc:
        log(f"frigate switch turn_{'on' if on else 'off'} failed:", exc)
        return False


def _effective_mutes(mode: str) -> tuple[list, list, bool]:
    """(muted, roster, is_default) for `mode`. `is_default` is True only when the household has NOT
    customised this mode's list in the app — which is what decides whether a Frigate PROFILE can
    represent it (profiles are static config; the app's matrix is live household state)."""
    custom = {}
    raw = _get_cfg("mode_map", "")
    if raw:
        try:
            custom = json.loads(raw) or {}
        except json.JSONDecodeError:
            custom = {}
    default = _MODE_MUTES_DEFAULT.get(mode, [])
    if isinstance(custom.get(mode), list):
        muted = custom[mode]
        is_default = sorted(str(c) for c in muted) == sorted(default)
    else:
        muted, is_default = default, True
    roster = custom.get("_cameras") if isinstance(custom.get("_cameras"), list) else []
    return list(muted), (roster or _ALL_CAMERAS_FALLBACK), is_default


def _set_frigate_profile(client, mode: str) -> bool:
    """Activate the matching Frigate profile with ONE MQTT publish.

    Replaces 18 Home Assistant switch calls (2 per camera x 9) with a single message. Frigate
    applies the profile's per-camera `review.alerts.enabled` overrides atomically, so there is no
    window where half the cameras have flipped — which the switch path always had.

    Returns False if the publish can't be made, so the caller falls back to the switch path.
    """
    if not client or not client.is_connected():
        return False
    try:
        info = client.publish(FRIGATE_PROFILE_TOPIC, mode, qos=1, retain=False)
        # rc 0 == queued for delivery; qos1 means the broker will retry the handoff itself.
        if getattr(info, "rc", 1) != 0:
            log(f"frigate profile publish rejected (rc={getattr(info, 'rc', '?')})")
            return False
        log(f"frigate profile set → '{mode}' (1 MQTT publish, replaces 18 switch calls)")
        return True
    except Exception as exc:  # noqa: BLE001
        log("frigate profile publish failed:", exc)
        return False


def _frigate_active_profile():
    """Frigate's active profile name (`GET /api/profiles` → `active_profile`), or None when it
    can't be read. Lets the 10-minute heartbeat skip a publish that would change nothing: every
    activation — even of the profile already active — makes Frigate rebuild its config and re-probe
    camera streams."""
    if not FRIGATE_API_URL:
        return None
    try:
        r = requests.get(f"{FRIGATE_API_URL}/api/profiles", timeout=4)
        if r.status_code != 200:
            return None
        active = (r.json() or {}).get("active_profile")
        return str(active).strip().lower() if active else None
    except Exception:  # noqa: BLE001
        return None


def _sync_frigate_alert_switches() -> bool:
    """Make Frigate's per-camera review_alerts/review_detections switches match the current house
    mode + the household's custom mode map (edited in the app). This is what keeps 'relay and Home
    Assistant in sync': the relay map is the source of truth, and Frigate stops CREATING alerts for
    muted cameras so the PWA, HA and the app all agree. Returns True only when BOTH batches were
    confirmed applied — the watcher retries on the next tick otherwise."""
    mode = (_get_cfg("house_mode", "") or "").strip().lower()
    if mode not in _MODE_MUTES_DEFAULT:
        return True                 # unknown mode → leave switches alone (fail-open, nothing to do)
    muted, roster, _ = _effective_mutes(mode)
    on_entities, off_entities = [], []
    for cam in roster:
        slug = str(cam).strip().lower()
        if not slug:
            continue
        pair = [f"switch.{slug}_review_alerts", f"switch.{slug}_review_detections"]
        (off_entities if cam in muted else on_entities).extend(pair)
    ok = _ha_switch(on_entities, True)
    ok = _ha_switch(off_entities, False) and ok
    if ok:
        log(f"frigate alert switches synced for mode '{mode}': "
            f"{len(on_entities)//2} alerting, {len(off_entities)//2} muted")
    return ok


def _frigate_switch_watcher(client=None) -> None:
    """Keep Frigate's per-camera alerting in step with the house mode + the household's mode map
    (checked every 3s), plus a 10-minute heartbeat so a manual flip or an HA restart self-heals.
    A FAILED sync does NOT advance the change marker, so it retries every tick until it lands.

    Two mechanisms, preferred in order:

      1. **Frigate profile** — ONE `frigate/profile/set` publish. Frigate applies that profile's
         per-camera `review.alerts.enabled` overrides atomically, so there is no window where half
         the cameras have flipped. Only usable when the mode's mute list matches the built-in
         defaults, because the profiles in Frigate's config encode exactly those defaults.
      2. **HA switches** — the original 18 calls (2 per camera x 9). Still the path whenever the
         household has CUSTOMISED that mode's matrix in the app, since a static profile can't
         represent a list the user edits at runtime, and it's the fallback if the publish fails.

    Keeping both is deliberate: profiles are new, and a security app should not have a single
    untested path to "which cameras are allowed to alert".
    """
    # Give MQTT a moment to connect before the first sync. Without this the very first tick after
    # every restart runs pre-connection, the publish is impossible, and it falls back to switches —
    # then marks the sync done, so the profile path wouldn't be retried until the next mode change.
    # Bounded, and the loop proceeds regardless: switches are a valid outcome, just not the fast one.
    for _ in range(30):
        if client is not None and client.is_connected():
            break
        time.sleep(1)

    last = None
    last_forced = 0.0
    while True:
        try:
            mode = (_get_cfg("house_mode", "") or "").strip().lower()
            seq = _get_cfg("mode_map_seq", "") or ""
            key = f"{mode}|{seq}"
            now = time.time()
            if key != last or now - last_forced > 600:
                ok = False
                if mode in _MODE_MUTES_DEFAULT:
                    _, _, is_default = _effective_mutes(mode)
                    if is_default and USE_FRIGATE_PROFILES:
                        # Heartbeat only (nothing changed here): if Frigate already has this
                        # profile active, there's nothing to heal. A failed read still publishes.
                        if key == last and _frigate_active_profile() == mode:
                            ok = True
                        else:
                            ok = _set_frigate_profile(client, mode)
                    elif not is_default:
                        log(f"mode '{mode}' has a CUSTOM camera matrix — using HA switches "
                            f"(a static profile can't represent an app-edited list)")
                if not ok:
                    ok = _sync_frigate_alert_switches()
                if ok:
                    last = key
                    last_forced = now
        except Exception as exc:
            log("frigate alert sync failed:", exc)
        time.sleep(3)


def _mode_request_watcher(client) -> None:
    """Poll the relay's consume-once arm/disarm request and publish it to HA over MQTT.

    Consume-once via a monotonic seq persisted in the DB: we act only on a seq greater than the last
    one we published, and remember it across restarts. That's the safety property the advisor called
    out — a bridge restart must NOT re-fire a stale 'disarm' that would drop an alarm someone armed
    by keypad in the meantime. After publishing we scrub the Alarmo code from the stored request so
    the disarm code isn't left sitting at rest."""
    while True:
        try:
            if client.is_connected():
                _consume_mode_request(client)
        except Exception as exc:
            log("mode request watch failed:", exc)
        time.sleep(1)   # snappy arm/disarm — the request is tiny and rare


def _consume_mode_request(client) -> bool:
    """One consume-once step: publish a not-yet-seen arm/disarm request to HA and mark it consumed.
    Returns True if a request was published. Restart-safe (seq persisted); scrubs the code after."""
    raw = _get_cfg("mode_request")
    if not raw:
        return False
    req = json.loads(raw)
    seq = int(req.get("seq", 0))
    consumed = int(_get_cfg("mode_request_consumed_seq", "0") or "0")
    if seq <= consumed:
        return False
    # An old request is dropped rather than fired. This is what makes the rc gate below safe: a
    # command that never published can be retried for a couple of minutes, but must never sit in
    # the DB and then arm/disarm the house long afterwards (the stale-disarm hazard in the docstring
    # above). Requests predating this field have no `ts` and are treated as current, exactly as before.
    ts = req.get("ts")
    if ts:
        age = time.time() - float(ts)
        if age > MODE_REQUEST_MAX_AGE_S:
            _set_cfg("mode_request_consumed_seq", str(seq))
            log(f"mode request seq {seq} expired after {age:.0f}s — dropped rather than replayed")
            return False

    # qos=1: paho only QUEUES QoS>=1 while the socket is down. `is_connected()` can still be True
    # for a socket that has just dropped (broker restart, HA restart), and a qos=0 publish in that
    # window is discarded with rc=MQTT_ERR_NO_CONN. Marking it consumed anyway lost the command
    # outright: the app had already been told {"ok": true}, so the house stayed unarmed with no
    # error anywhere. Same pattern `_set_frigate_profile` already uses.
    info = client.publish(MODE_SET_TOPIC, json.dumps({
        "mode": req.get("mode", ""), "by": req.get("by", ""), "code": req.get("code", ""),
    }), qos=1, retain=False)
    rc = getattr(info, "rc", 1)
    if rc != 0:
        # Leave it unconsumed (and the code intact) — the watcher retries in a second, and the age
        # bound above stops it retrying forever.
        log(f"mode request seq {seq} publish failed (rc={rc}) — leaving unconsumed for retry")
        return False
    _set_cfg("mode_request_consumed_seq", str(seq))
    if req.get("code"):
        req["code"] = ""
        _set_cfg("mode_request", json.dumps(req))
    log(f"mode request → {req.get('mode')} by {req.get('by') or '?'} (seq {seq})")
    return True


def _device_publisher(client) -> None:
    """Background loop: keep the per-phone HA entities in sync with the DB. Only publishes while the
    MQTT socket is actually up (a publish issued mid-connect is silently dropped), and re-publishes
    the retained discovery each cycle so entities self-heal across reconnects."""
    last_count = -1
    while True:
        try:
            if client.is_connected():
                before = set(_published_phones)
                _publish_devices(client)
                if len(_published_phones) != last_count or set(_published_phones) != before:
                    last_count = len(_published_phones)
                    log(f"published {last_count} phone entit{'y' if last_count == 1 else 'ies'} to HA")
        except Exception as exc:
            log("device publish failed:", exc)
        time.sleep(PHONE_PUBLISH_INTERVAL)


LABEL_EMOJI = {
    "person": "\U0001f9cd", "car": "\U0001f697", "truck": "\U0001f69a",
    "dog": "\U0001f415", "cat": "\U0001f408", "package": "\U0001f4e6",
    "bicycle": "\U0001f6b2", "motorcycle": "\U0001f3cd", "bird": "\U0001f426",
}


def _titleize(s: str) -> str:
    return s.replace("_", " ").title() if s else s


def _epoch(eid: str) -> float:
    """Start epoch baked into a Frigate event id (`1783198550.714144-xxxx`)."""
    try:
        return float(eid.split("-")[0])
    except (ValueError, IndexError):
        return float("inf")


def _primary_detection(data: dict, candidates: list | None = None) -> str | None:
    """The detection whose moment matches the review's canonical thumbnail (`thumb_time`).
    Frigate re-links long-lived parked tracks into fresh reviews, so `detections[0]` (raw MQTT
    order) is frequently the WRONG moment — the "wrong snapshot on the notification" bug. Mirror
    of the iOS app's FrigateClient.primaryDetectionID: the latest detection starting at/just
    before thumb_time; nearest, then earliest, as fallbacks.

    `candidates` narrows the choice (see `_alert_detections`): the alert's picture must come from
    an object that is in the alert's zone, not one on the far sidewalk that opened the review."""
    dets = (candidates if candidates else data.get("detections", [])) or []
    if not dets:
        return None
    tt = data.get("thumb_time")
    if tt is not None:
        at_or_before = [d for d in dets if _epoch(d) <= tt + 1]
        if at_or_before:
            return max(at_or_before, key=_epoch)
        return min(dets, key=lambda d: abs(_epoch(d) - tt))
    return min(dets, key=_epoch)


# Every server-side read degrades quietly by design (no story, no pinned frame — the alert still
# goes out), which is exactly how the public-URL 401s went unnoticed. Say so ONCE per process.
# A 404 is not a fault (an event can be gone), so it never trips this.
_frigate_read_warned = False


def _note_frigate_problem(what: str, detail: str) -> None:
    global _frigate_read_warned
    if not _frigate_read_warned:
        _frigate_read_warned = True
        log(f"WARNING: Frigate {what} read failed ({detail}) at {FRIGATE_API_URL} — AI stories and "
            "pinned frames need it; check frigate_rtsp_host. (Logged once.)")


def _event_frame_time(det: str) -> float | None:
    """The event's own highest-scoring frame time (`snapshot_frame_time`), unclamped.

    ONE fetch feeds both the GIF window (`_best_frame_time`) and the pinned still
    (`_pinned_frame_time`) — they used to GET the same event twice. Returns None if the event can't
    be read, so every caller falls back to review-window defaults.
    """
    if not FRIGATE_API_URL or not det:
        return None
    try:
        r = requests.get(f"{FRIGATE_API_URL}/api/events/{det}", timeout=4)
        if r.status_code != 200:
            if r.status_code != 404:
                _note_frigate_problem("event", f"HTTP {r.status_code}")
            return None
        sft = ((r.json() or {}).get("data") or {}).get("snapshot_frame_time")
        return float(sft) if sft else None
    except Exception as exc:  # noqa: BLE001 — image quality is never worth failing an alert over
        _note_frigate_problem("event", repr(exc))
        return None


def _best_frame_time(sft: float | None, start: float, end: float) -> float | None:
    """The event's own highest-scoring frame time, CLAMPED into this review's window.

    Frigate re-chooses that frame while the event lives, so it is the best available answer to
    "which moment is this review actually about" — verified by eye: on a person+package review the
    frame it picked showed the delivery, while the review's `thumb_time` showed an empty porch.
    Clamping bounds the long tail (a parked-car track kept alive for hours points hours away).

    `sft` is `_event_frame_time`'s answer; None (event unreadable) passes straight through.
    """
    if sft is None:
        return None
    return min(max(float(sft), float(start)), float(end))


def _gif_window(best: float | None, start: float, end: float,
                span: float = 20.0) -> tuple[int, int]:
    """A bounded GIF window for the follow-up push, CENTERED on the review's key moment.

    The GIF used to span the whole review. Measured on a 95-second doorbell review that is
    **780 KB**, against 203 KB for 20 seconds — and the notification service extension has a
    bounded window to download it, so the difference is real on cellular.

    Naively taking the FIRST 20 seconds would be wrong in exactly the case that matters: on that
    same review the delivery happened ~70s in, so a head-truncated GIF would have shown an empty
    porch. So center the window on the event's best frame (see `_best_frame_time`) and clamp it to
    the review's own bounds — slightly back-weighted, since the approach matters more than the
    departure. Falls back to the full review window when the best frame is unknown.
    """
    s, e = float(start), float(end)
    # The endpoint takes whole seconds. Truncating the END would drop up to a second — enough to
    # cut off a best frame landing in that final fraction — so the end is always rounded UP.
    if e - s <= span or best is None:
        return int(s), math.ceil(e)
    lead = span * 0.4                       # a bit of run-up, most of the window after the moment
    gs = max(s, best - lead)
    ge = min(e, gs + span)
    gs = max(s, ge - span)                  # re-anchor if we hit the review's end
    return int(gs), math.ceil(ge)


def _gif_centre(sft: float | None, thumb_time, start: float, end: float) -> float | None:
    """Where to centre the final push's GIF: the event's best frame, else the review's own
    thumbnail moment (`thumb_time`), both clamped into the review window.

    Without the fallback an unreadable event (frigate_rtsp_host unset → 401, a 404, a timeout, or
    no `snapshot_frame_time`) handed `_gif_window` no centre, and it returned the WHOLE review —
    unbounded, now that the relay keeps the bridge's final GIF instead of the event preview.gif
    Frigate caps at 20 s. `thumb_time` is on every review (50 of 50 checked live).
    """
    best = _best_frame_time(sft, start, end)
    if best is None and thumb_time is not None:
        try:
            best = _best_frame_time(float(thumb_time), start, end)
        except (TypeError, ValueError):
            best = None
    return best


def _pinned_frame_time(sft: float | None, camera: str, start: float, end: float) -> float | None:
    """A FIXED moment inside this review to render the notification image from.

    `/api/events/{id}/snapshot.jpg` returns the event's HIGHEST-SCORING frame, and Frigate keeps
    re-choosing that frame while the event lives. The URL therefore re-resolves on every fetch —
    so the follow-up push (sent when the review ENDS, and which replaces the first one via the
    shared collapse id) could show a moment far from the alert. Measured on this household: 38%
    of alerts were >5s off the review start, 19% >10s, one verified case 70s off — the phone
    buzzed at 18:58:07 and the picture was from 18:59:17.

    So take the event's chosen frame time but CLAMP it into the review's own window, then render
    that exact frame from recordings. Clamping is what kills the long tail: a parked-car track
    that Frigate keeps alive for hours has a best frame hours away, and clamping pulls it back to
    the alert. `sft` is `_event_frame_time`'s answer; None (event unreadable) returns None, so
    callers fall back to the old URL.

    Deliberately NOT `thumb_time`: it reads as the review's canonical moment but rendering that
    frame from recordings produced an empty porch on a verified person+package review, while the
    event's clamped frame produced the right image.

    Returns None unless the clamp ACTUALLY moved the time — i.e. the event's frame was outside
    this review. Measured across 14 real reviews, the clamp changed only 1: normally the best
    frame already sits inside the window, and "late within the review" is usually the BEST image
    (the 70s-late doorbell frame showed the delivery; the early one showed an empty porch). So
    this deliberately does not second-guess Frigate's choice — it only rescues the outlier where
    a long-lived track (a parked car Frigate keeps alive for hours) points hours from the alert.
    """
    if sft is None or not FRIGATE_API_URL:
        return None
    try:
        sft = float(sft)
        pinned = min(max(sft, float(start)), float(end))
        # Frigate's own frame is already inside the review — leave it alone.
        if abs(pinned - sft) < 1.0:
            return None
        # Only offer the pinned frame if recordings can actually render it. Retention gaps and
        # a camera whose recording is broken both make this 404, and a 404 means the push lands
        # with NO image at all — strictly worse than a drifted one.
        probe = requests.get(
            f"{FRIGATE_API_URL}/api/{camera}/recordings/{pinned}/snapshot.jpg?height=720",
            timeout=4,
        )
        if probe.status_code != 200 or not probe.content[:2] == b"\xff\xd8":
            return None
        return pinned
    except Exception:  # noqa: BLE001 — image quality is never worth failing an alert over
        return None


# A track this much older than its review may carry a picture from another time of day.
_OLD_TRACK_S = 30.0


def _is_old_track(det: str | None, start) -> bool:
    """Whether this tracked object was already being followed well before the review began."""
    return bool(det and start) and _epoch(det) < float(start) - _OLD_TRACK_S


def _picture_predates(sft: float | None, start) -> bool:
    """True when an OLD track's own picture was taken before this review: `/api/events/{id}/snapshot.jpg`
    is the best frame of the track's whole LIFE, and Frigate re-links long-lived tracks into new
    reviews. 2026-12-22 18:17: a track 88 minutes old put a 16:50 daylight picture on a night alert.

    `sft` is `_event_frame_time`'s answer. An unreadable event counts as out of date, because the
    camera's current frame is never wrong about WHEN."""
    return sft is None or sft < float(start) - _OLD_TRACK_S


def _story_summary(story: dict) -> str:
    """The best COMPLETE sentence from a review's GenAI metadata.

    Frigate hard-clamps `shortSummary` to 140 characters, slicing mid-word. Measured across 61
    rated reviews on the live server, 22 of them (36%) ended mid-sentence — "…instead moving ",
    "…entering through the". This function is why the push body no longer does: in all 22 cases the
    `scene` field held the same narrative, finished.

    Preferring the LONGER complete field rather than a fixed order, because either one can be the
    finished one. Falls back to the longest available text with the dangling part-word trimmed and
    an ellipsis, so a summary that must be cut at least reads as abbreviated.
    """
    candidates = [(story.get("scene") or "").strip(), (story.get("shortSummary") or "").strip()]
    candidates = [c for c in candidates if c]
    if not candidates:
        return ""
    complete = [c for c in candidates if c.endswith((".", "!", "?"))]
    if complete:
        return max(complete, key=len)
    text = max(candidates, key=len)
    # Only tidy when it actually looks CLAMPED — a short summary that merely lacks a full stop is
    # not truncated, and chopping its last word would be vandalism. Frigate's clamp is 140.
    if len(text) < 139:
        return text
    trimmed = text if text.endswith(" ") else text.rsplit(" ", 1)[0]
    trimmed = trimmed.strip().rstrip(",;:")
    return (trimmed + "…") if trimmed else text


def _review_ai_story(review_id: str, wait_s: float = 25.0) -> dict | None:
    """Frigate's GenAI review summary (`review.data.metadata`) for `review_id`, waiting briefly.

    The summary is only generated once the review ENDS, and the local model takes ~10-20s, so the
    follow-up push would otherwise always race it and find nothing. This runs on `_forward_stages`'
    worker thread, never the bridge's MQTT loop, so waiting here can't stall anything else.

    Returns None on timeout — the caller then sends exactly the alert it would have sent before, so
    a slow or disabled model degrades to the old behaviour rather than delaying or dropping alerts.
    """
    if not FRIGATE_API_URL or not review_id:
        return None
    deadline = time.time() + wait_s
    delay = 1.5
    while time.time() < deadline:
        try:
            r = requests.get(f"{FRIGATE_API_URL}/api/review/{review_id}", timeout=6)
            if r.status_code in (401, 403):
                # An auth failure won't fix itself inside the wait — polling it out only made
                # every follow-up push ~26s late for a story that could never arrive.
                _note_frigate_problem("review", f"HTTP {r.status_code}")
                return None
            if r.status_code == 200:
                meta = ((r.json() or {}).get("data") or {}).get("metadata")
                # Require real prose — Frigate writes the key before the model has filled it in.
                if isinstance(meta, dict) and (meta.get("title") or meta.get("shortSummary")):
                    return meta
        except Exception:  # noqa: BLE001 — never let this path fail an alert
            pass
        # Never sleep past the deadline: the uncapped last sleep let a 25s wait run to ~29s.
        time.sleep(max(0.0, min(delay, deadline - time.time())))
        delay = min(delay * 1.5, 5.0)
    return None


# Traffic-light dot prefixed to the notification title. iOS has no API to colour a notification,
# so the colour is a character. Index == Frigate's clamped potential_threat_level.
_LEVEL_DOT = {0: "\U0001F7E2", 1: "\U0001F7E1", 2: "\U0001F534"}   # green, yellow, red


def _threat_level(meta: dict | None) -> int:
    """Frigate's `potential_threat_level`, clamped. FAIL-QUIET: anything unparseable reads as 0.

    A language model produced this number and it decides whether a phone interrupts someone, so the
    only safe direction to fail is "routine".
    """
    try:
        return max(0, min(2, int((meta or {}).get("potential_threat_level") or 0)))
    except (TypeError, ValueError):
        return 0


# Below this, the model's own stated confidence is too low for an ESCALATION to be believed.
# Measured over 61 rated reviews: every legitimate Level 1 sat at 0.5-1.0, while the one Level 2 —
# a fabricated "Forced Entry Attempt" complete with an imagined crowbar, raised against two
# RECOGNISED RESIDENTS carrying a package — sat at 0.02. 0.35 is the empty gap between them.
CONFIDENCE_FLOOR = float(os.environ.get("AI_CONFIDENCE_FLOOR", "0.35"))


def _trusted_threat_level(meta: dict | None, objects: list | None = None) -> int | None:
    """The rating to act on, or None when it shouldn't be believed.

    None means UNRATED — no dot, no escalation — which is deliberately different from 0. Level 0 is
    a positive statement ("the model looked and this is normal", shown as a green dot); an untrusted
    rating is an absence of information and must not be dressed up as an all-clear.

    Mirrors `ThreatLevel.trusted` in the iOS app — if you change one, change both.

    This only ever REDUCES an escalation. The notification is already going out by this point; this
    decides how loudly it lands, never whether it lands.
    """
    level = _threat_level(meta)
    if level == 0:
        return 0
    # A recognised face is a household member. The rubric already says a verified person is Level 0
    # "regardless of time or activity" and the model overrode it anyway, so it's enforced here where
    # a prompt can't argue back.
    for obj in (objects or []):
        if "verified" in str(obj).lower():
            return None
    try:
        confidence = float((meta or {}).get("confidence"))
    except (TypeError, ValueError):
        return None
    return level if confidence >= CONFIDENCE_FLOOR else None


def _build_alert(after: dict, final: bool = False) -> dict | None:
    review_id = after.get("id")
    camera = after.get("camera", "")
    severity = after.get("severity", "")
    if not review_id or not camera:
        return None
    if ALERTS_ONLY and severity != "alert":
        return None

    data = after.get("data", {}) or {}
    objects = data.get("objects", []) or []
    sublabels = [s for s in (data.get("sub_labels", []) or []) if s]
    zones = data.get("zones", []) or []
    detections = data.get("detections", []) or []
    alert_dets = _alert_detections(data)
    det = _primary_detection(data, alert_dets)   # in-zone detection at the review's thumbnail moment

    obj = objects[0] if objects else "motion"
    emoji = LABEL_EMOJI.get(obj, "\U0001f4f9")
    title = f"{emoji} " + (_titleize(sublabels[0]) if sublabels else ", ".join(_titleize(o) for o in objects) or "Camera activity")

    body_parts = [_titleize(camera)]
    if sublabels:
        body_parts.append(", ".join(_titleize(s) for s in sublabels))
    if zones:
        body_parts.append("Zone: " + ", ".join(_titleize(z) for z in zones))
    body = " • ".join(body_parts)

    payload = {
        "pairing_code": PAIRING_CODE,
        # title/body are a fallback — the relay re-renders from the raw fields below
        # using the household's saved style, so the in-app GUI controls the content.
        "title": title,
        "body": body,
        "camera": camera,
        "review_id": review_id,
        "apex_url": f"apex://review?id={review_id}",
        # Reuse the review id as the APNs collapse id so the follow-up full-GIF
        # push replaces the instant alert in place rather than stacking a dup.
        "collapse_id": review_id,
        # The final update swaps in the complete GIF silently (no second buzz).
        "silent": final,
        # Raw event fields for relay-side, style-driven rendering.
        "camera_name": _titleize(camera),
        "labels": objects,
        "sub_labels": sublabels,
        "zones": zones,
        "severity": severity,
        "stage": "final" if final else "alert",
        "frigate_base_url": FRIGATE_BASE_URL,
    }
    plate = data.get("recognized_license_plate") or ""
    if plate:
        payload["recognized_license_plate"] = plate
    # An old track whose picture was taken before this alert: name no detection, so neither the relay's
    # renderer nor the phone's panel builds a picture from it, and show the camera as it is now.
    # Only an old track costs this read; a new object's picture can't predate it, and nothing may hold
    # up a first alert.
    old_track = _is_old_track(det, after.get("start_time"))
    old_sft = _event_frame_time(det) if old_track else None
    stale = old_track and _picture_predates(old_sft, after.get("start_time"))
    if det and not stale:
        payload["detection_id"] = det
    # Rich media, two-stage (matches the SgtBatten blueprint feel):
    #   • instant alert  → a tight CROPPED snapshot (bbox) that reads great on the
    #     lock screen the moment the event starts;
    #   • final update   → the now-complete animated GIF, swapped in place via the
    #     shared collapse id (no duplicate notification).
    if FRIGATE_BASE_URL and det:
        # quality=70 roughly halves the crop (measured 196 KB → 112 KB on the doorbell, 43-46%
        # across every camera) at no visible cost on a lock screen; Frigate's stored snapshots stay
        # at 90. MUST stay byte-identical to render.py's `cropped` — the phone's notification
        # media cache keys on the exact URL, which is what lets the follow-up push reuse the
        # instant push's picture instead of downloading it again.
        cropped = f"{FRIGATE_BASE_URL}/api/events/{det}/snapshot.jpg?bbox=1&crop=1&quality=70"
        gif = f"{FRIGATE_BASE_URL}/api/events/{det}/preview.gif"
        full_snapshot = f"{FRIGATE_BASE_URL}/api/events/{det}/snapshot.jpg"
        if stale:
            # `t` only makes the address this alert's own: the phone caches pictures by exact URL.
            cropped = full_snapshot = (f"{FRIGATE_BASE_URL}/api/{camera}/latest.jpg?height=720&quality=70"
                                       f"&t={int(float(after.get('start_time') or 0))}")
            gif = cropped
            log(f"review {review_id}: {det} is an old track with an older picture, using the camera's own frame")
        if final:
            # The follow-up push REPLACES the instant one (shared collapse id), so whatever it
            # carries is the image the user is left looking at. Pin both to the review's own
            # window so neither can drift to a later moment:
            #   • GIF     → the camera's preview for exactly this review's start→end, instead of
            #               the event's preview.gif, which starts at the EVENT's start (Frigate 0.18
            #               caps it at 20s from there). A re-linked long-lived track's event can
            #               start long before the review — measured ~50 min early on 2 of 20
            #               alerts — so that GIF showed none of what the alert was about.
            #   • still   → the event's best frame CLAMPED into the review window (see
            #               _pinned_frame_time), rendered from recordings at that fixed instant.
            #               height=720 keeps it ~57KB instead of ~262KB, so the notification
            #               service extension downloads it well inside its bounded window.
            # ---- AI story: turn "🧍 Person — Doorbell" into what actually happened ----
            # The follow-up push already REPLACES the instant one (shared collapse id), so whatever
            # it carries is what the user is left looking at. Frigate's review summary is ready by
            # now (the review has ended), so use its words.
            story = _review_ai_story(review_id)
            if story:
                level = _trusted_threat_level(story, objects)
                headline = (story.get("title") or "").strip()
                summary = _story_summary(story)
                if headline:
                    # iOS gives no API to colour a notification banner, so the colour has to BE a
                    # character. A traffic-light dot at the head of the title reads instantly on a
                    # lock screen without opening anything:
                    #   🟢 routine   🟡 worth a glance   🔴 worth acting on
                    # Green is deliberately shown rather than left blank — it says "the model
                    # looked at this and it's normal", which is different from an unrated alert
                    # (those carry no dot at all).
                    # No dot when the rating isn't believed — an unrated alert must never
                    # masquerade as one the model cleared.
                    payload["title"] = (
                        f"{_LEVEL_DOT[level]} {headline}" if level is not None else headline
                    )
                if summary:
                    payload["body"] = summary
                payload["ai_title"] = headline
                payload["ai_summary"] = summary
                payload["threat_level"] = level if level is not None else 0
                if story.get("other_concerns"):
                    payload["ai_concerns"] = str(story["other_concerns"])[:300]
                # A routine delivery upgrades quietly — one buzz, then better words. NOTE (1.31.0):
                # the relay now delivers EVERY follow-up passive in place of the alert (one activity,
                # one alert — build 291 buzzed four times for one dog), so the flags below only
                # survive as the rating carried in the payload (the title's dot, the app's badge).
                if level is not None and level >= 1:
                    payload["silent"] = False
                    payload["announce"] = True
                log(f"review {review_id} AI story: level={level if level is not None else 'untrusted'} "
                    f"conf={story.get('confidence')} title={headline[:60]!r}")

            rs, re_ = after.get("start_time"), after.get("end_time")
            if rs and re_:
                # ONE event fetch feeds both the GIF window and the still, so this costs the same
                # as before despite doing more with the answer.
                sft = old_sft if old_track else _event_frame_time(det)
                best = _gif_centre(sft, data.get("thumb_time"), rs, re_)
                gs, ge = _gif_window(best, rs, re_)
                payload["snapshot_url"] = (
                    f"{FRIGATE_BASE_URL}/api/{camera}/start/{gs}/end/{ge}/preview.gif"
                )
                # Only override the still when the clamp actually MOVED the frame — i.e. the
                # event's own choice pointed outside this review. Across 20 real alerts that never
                # fired, which is the intent: Frigate's pick is normally right, and a recordings
                # 404 (retention gap, broken camera) would mean no image at all.
                pinned = _pinned_frame_time(sft, camera, rs, re_)
                payload["thumbnail_url"] = (
                    f"{FRIGATE_BASE_URL}/api/{camera}/recordings/{pinned}/snapshot.jpg?height=720"
                    # By the final push "now" is after the event, so an old track with no recorded
                    # frame falls back to the review's own GIF, never to the current view.
                    if pinned else (payload["snapshot_url"] if stale else cropped)
                )
            else:
                payload["snapshot_url"] = gif
                payload["thumbnail_url"] = cropped
        else:
            payload["snapshot_url"] = cropped
            payload["thumbnail_url"] = full_snapshot
        if AI_DESCRIPTIONS and not final:
            _prune_pending()
            record = {
                "review_id": review_id,
                "title": title,
                "camera": camera,
                "apex_url": payload["apex_url"],
                "snapshot_url": gif,
                "thumbnail_url": cropped,
                # Carried so the follow-up description inherits THIS alert's gate decision. Without
                # them the relay fell back to label "object" and zones [], which pass every
                # per-object and per-zone mute — so a phone that had muted "person" still got a
                # time-sensitive banner titled "Person" moments after the instant alert was
                # correctly suppressed for it.
                "labels": objects,
                "zones": zones,
                "_t": time.time(),
            }
            # Only the alert's own objects: a description of the walker on the far sidewalk is not
            # what this alert is about (2026-12-06 13:55, see _alert_detections).
            # Nor is a description of a track from long before it: that tells an older story.
            for _d in alert_dets or detections:
                if not _is_old_track(_d, after.get("start_time")):
                    _pending[_d] = record
    return payload


def _stages_to_send(after: dict, msg_type: str) -> list[str]:
    """Decide which notification stages to send for this MQTT update.

    Returns any of "alert" (the instant push) and "final" (the follow-up push
    carrying the complete GIF, sent once the review has ended).
    """
    review_id = after.get("id")
    if not review_id:
        return []
    now = time.time()
    # prune anything past the TTL
    for k in [k for k, v in list(_notified.items()) if now - max(v.values(), default=0) > _NOTIFIED_TTL]:
        _notified.pop(k, None)
    sent = _notified.get(review_id, {})
    # Stages a PRIOR MQTT update already dispatched to a worker thread but hasn't confirmed
    # (2xx) yet — see _in_flight / _forward_stages. Excluding these (not just `sent`) stops a
    # rapid run of "update" messages from each spawning a duplicate concurrent "alert" POST for
    # the same review before the first one confirms.
    pending = _in_flight.get(review_id, set())
    detections = (after.get("data", {}) or {}).get("detections", []) or []
    severity = after.get("severity", "")

    stages: list[str] = []
    # Instant alert as soon as there's a detection (so we have a GIF), or at the
    # very latest when the review ends. With ALERTS_ONLY, gate on "alert" severity to
    # match _build_alert's own filter: otherwise a review first seen as a plain
    # "detection" would get its "alert" stage stamped as sent below while _build_alert
    # posts nothing — and when it LATER escalates to "alert", it'd be deduped and the
    # real alert silently dropped (a missed alert).
    alert_allowed = (not ALERTS_ONLY) or severity == "alert"
    alert_ready = "alert" in sent or "alert" in pending
    if not alert_ready and alert_allowed and (detections or msg_type == "end"):
        stages.append("alert")
        alert_ready = True   # queued in THIS call — _forward_stages sends it first, in order
    # A separate "final" update only makes sense if the instant alert already went out (or is
    # queued to go out in this same dispatch — see below) *earlier than the review ending*, while
    # the event was still in progress — only then is its GIF partial. If the review ends in the
    # same update that first fires the alert, that GIF is already complete, so no follow-up is
    # needed. Checking `alert_ready` (sent OR in-flight OR just queued above), not only `"alert"
    # in sent`, closes a real gap: if `end` arrived before an EARLIER dispatch's alert POST had
    # confirmed, "final" used to never queue — and the review having ended, nothing ever retried
    # it, silently losing the GIF upgrade forever.
    if (msg_type == "end" and detections and alert_ready
            and "final" not in sent and "final" not in pending):
        stages.append("final")

    # NB: stages are NOT stamped as "sent" here — the caller stamps a stage only after the relay
    # confirms it with a 2xx. Stamping before delivery meant a relay restart / 429 permanently
    # dropped the alert (its later updates saw "alert" in sent and skipped it). See on_message.
    return stages


def _post_to_relay(payload: dict, stage: str, attempts: int = 3) -> bool:
    """POST one alert to the relay, retrying transient failures with backoff. Returns True only on
    a confirmed 2xx — the caller stamps the stage as sent only then, so a failed delivery retries on
    the review's next update instead of being lost.

    A missed alert is the worst failure mode for a security app: 5xx, 429 (rate limited) and network
    errors are all retried. Only a non-429 4xx is a final client error we shouldn't hammer.
    """
    delay = 1.0
    for attempt in range(1, attempts + 1):
        try:
            r = requests.post(f"{RELAY_URL}/v1/notify", json=payload, timeout=10)
            log(f"forwarded review {payload['review_id']} [{stage}] → {r.status_code} {r.text[:120]}")
            if 200 <= r.status_code < 300:
                return True
            if r.status_code < 500 and r.status_code != 429:
                return False   # final client error (e.g. 400) — retrying won't help
            log(f"relay {r.status_code}, retrying ({attempt}/{attempts})")
        except Exception as exc:
            log(f"relay POST failed ({attempt}/{attempts}):", exc)
        if attempt < attempts:
            time.sleep(delay)
            delay *= 2
    return False


def _forward_stages(after: dict, stages, review_id, now: float) -> None:
    """Build + POST each alert stage to the relay, stamping a stage as sent ONLY after a confirmed
    2xx — a failed/429'd delivery is left unstamped so the review's next MQTT update retries it
    instead of silently dropping it. Runs on a worker thread so a slow relay can't block the bridge's
    single network-loop thread (see the dispatch site). Concurrent workers only ever write distinct
    review_id/stage keys of `_notified`, which is safe under the GIL.

    Marks `stages` in-flight for the duration so `_stages_to_send` won't let a rapid follow-up MQTT
    message re-queue a duplicate concurrent dispatch of the same stage for this review."""
    if review_id:
        _in_flight.setdefault(review_id, set()).update(stages)
    try:
        for stage in stages:
            payload = _build_alert(after, final=(stage == "final"))
            if not payload:
                continue
            ok = _post_to_relay(payload, stage)
            if ok and review_id:
                _notified.setdefault(review_id, {})[stage] = now
                _review_media[review_id] = {
                    "snapshot_url": payload.get("snapshot_url", ""),
                    "thumbnail_url": payload.get("thumbnail_url", ""),
                    "story": bool(payload.get("ai_title")) or _review_media.get(review_id, {}).get("story", False),
                    "_t": time.time(),
                }
            elif stage == "alert" and "final" in stages:
                # The instant alert didn't confirm — don't also send the silent GIF-swap "final"
                # for an alert the phone may never have received. Leave both unstamped so a
                # future dispatch (or _post_to_relay's own internal retry) can still deliver them.
                break
    finally:
        if review_id:
            _in_flight.get(review_id, set()).difference_update(stages)
            if not _in_flight.get(review_id):
                _in_flight.pop(review_id, None)


def _post_mode(mode: str) -> None:
    """Forward the house mode to the relay's /v1/mode. Best-effort with a couple of retries — a
    missed mode update just leaves the previous mode in place (fail-open on the relay side)."""
    mode = (mode or "").strip().lower()
    if not mode:
        return
    for attempt in range(1, 3):
        try:
            r = requests.post(f"{RELAY_URL}/v1/mode", json={"mode": mode, "pairing_code": PAIRING_CODE}, timeout=10)
            log(f"house mode → {mode}: relay {r.status_code} {r.text[:80]}")
            if r.status_code < 500:
                return
        except Exception as exc:
            log(f"mode POST failed ({attempt}/2):", exc)
        time.sleep(1.0)


# Ring debounce: a visitor mashing the button must ring the phones ONCE, not restart the CallKit
# call over and over (what Ring/Nest do). The first press in a window rings; re-presses inside the
# window are dropped HERE so no VoIP push ever reaches the phones (the safest place — the app never
# has to juggle a duplicate call). The window ≈ how long a CallKit ring lasts (app times out at 45s).
try:
    RING_DEBOUNCE_SECONDS = float(os.environ.get("DOORBELL_RING_DEBOUNCE", "30"))
except ValueError:
    RING_DEBOUNCE_SECONDS = 30.0
_last_ring_ts = 0.0


def _post_doorbell() -> None:
    """Forward a doorbell press to the relay's /v1/doorbell-ring (VoIP push → CallKit ring).
    Debounced: re-presses within RING_DEBOUNCE_SECONDS of the last SUCCESSFULLY forwarded ring are
    dropped. The window is only charged on a 2xx — a failed forward (relay restarting, network
    blip) must NOT start the window, or a visitor's retry press would be silently eaten and the
    doorbell would ring nobody for the whole window."""
    global _last_ring_ts
    now = time.time()
    if RING_DEBOUNCE_SECONDS > 0 and now - _last_ring_ts < RING_DEBOUNCE_SECONDS:
        log(f"doorbell ring debounced ({now - _last_ring_ts:.0f}s since last — window {RING_DEBOUNCE_SECONDS:.0f}s)")
        return
    # Bounded retry. A ring is a ONE-SHOT, time-critical event: the visitor presses once and walks
    # away, so a single failed POST (relay mid-restart, a momentary blip) used to lose the call
    # entirely with nothing to recover it — "the doorbell rang and my phone never rang", and no
    # trace once the log rolled. Three quick attempts stay well under a second of added latency in
    # the normal case and cost nothing when the first succeeds.
    delays = (0.4, 1.2)
    for attempt in range(3):
        try:
            r = requests.post(
                f"{RELAY_URL}/v1/doorbell-ring",
                json={"pairing_code": PAIRING_CODE, "camera": "doorbell"},
                timeout=10,
            )
            log(f"doorbell ring → relay {r.status_code} {r.text[:100]}"
                + (f" (attempt {attempt + 1})" if attempt else ""))
            if 200 <= r.status_code < 300:
                _last_ring_ts = now
                return
            # 4xx won't fix itself on a retry (bad pairing code, etc.) — don't hammer it.
            if 400 <= r.status_code < 500:
                log(f"doorbell ring rejected ({r.status_code}) — not retrying")
                return
        except Exception as exc:
            log(f"doorbell POST failed (attempt {attempt + 1}):", exc)
        if attempt < len(delays):
            time.sleep(delays[attempt])
    log("doorbell ring LOST — all 3 attempts failed; no CallKit call was sent")


def _publish_last_talk(client, what: str) -> None:
    """Update the 'Last Talkback' HA sensor after we send audio to the door."""
    now = datetime.datetime.now(tz=datetime.timezone.utc).isoformat()
    client.publish(DOORBELL_TALK_STATE, (what or "audio")[:255], retain=True)
    client.publish(DOORBELL_TALK_STATE + "_attrs", json.dumps({"at": now}), retain=True)


def _post_doorbell_play_url(url: str) -> None:
    """Play an audio URL at the door (HA TTS / media URL → doorbell speaker)."""
    if not url:
        return
    try:
        r = requests.post(f"{RELAY_URL}/v1/doorbell/play-url",
                          json={"pairing_code": PAIRING_CODE, "url": url}, timeout=30)
        log(f"doorbell play_url → relay {r.status_code} {r.text[:120]}")
    except Exception as exc:
        log("doorbell play_url POST failed:", exc)


def _post_doorbell_play_clip(slug: str) -> None:
    """Play a saved preset clip at the door."""
    if not slug:
        return
    try:
        r = requests.post(f"{RELAY_URL}/v1/doorbell/play",
                          json={"pairing_code": PAIRING_CODE, "slug": slug}, timeout=30)
        log(f"doorbell play_clip[{slug}] → relay {r.status_code} {r.text[:120]}")
    except Exception as exc:
        log("doorbell play_clip POST failed:", exc)


def _post_doorbell_say(text: str) -> None:
    """Speak arbitrary text at the door: HA TTS (tts_get_url) → fetch audio → relay clip endpoint.
    Best-effort — if TTS isn't reachable, logs a pointer to the play_url path (which always works)."""
    text = (text or "").strip()
    if not text:
        return
    if not SUPERVISOR_TOKEN:
        log("say: no SUPERVISOR_TOKEN (needs homeassistant_api:true) — publish a URL to "
            f"{DOORBELL_PLAY_URL_TOPIC} instead")
        return
    hdr = {"Authorization": f"Bearer {SUPERVISOR_TOKEN}"}
    # A modern TTS entity (Wyoming/Piper) is addressed by engine_id (e.g. "tts.piper"); the old
    # built-ins by platform (e.g. "google_translate"). Pick by whether it looks like an entity_id.
    engine = {"engine_id": DOORBELL_TTS_ENGINE} if "." in DOORBELL_TTS_ENGINE \
        else {"platform": DOORBELL_TTS_ENGINE}
    try:
        r = requests.post(f"{HA_CORE_URL}/api/tts_get_url", headers=hdr,
                          json={**engine, "message": text, "cache": True}, timeout=20)
        if not r.ok:
            log(f"say: tts_get_url {r.status_code} {r.text[:150]} — check doorbell_tts_engine")
            return
        path = (r.json() or {}).get("path") or ""
        if not path:
            log("say: tts_get_url returned no path")
            return
        audio = requests.get(f"{HA_CORE_URL}{path}", headers=hdr, timeout=25)
        if not audio.ok or not audio.content:
            log(f"say: fetch tts audio failed {audio.status_code}")
            return
        files = {"audio": ("say.mp3", audio.content, "audio/mpeg")}
        pr = requests.post(f"{RELAY_URL}/v1/doorbell/clip",
                           data={"pairing_code": PAIRING_CODE}, files=files, timeout=40)
        log(f"say[{text[:40]!r}] → door {pr.status_code} {pr.text[:120]}")
    except Exception as exc:
        log("say failed:", exc)


def _publish_doorbell_entities(client) -> None:
    """Expose the doorbell talkback to HA: a Reachable connectivity sensor, a Last Talkback sensor,
    and a press-button per saved clip. Retained + republished every cycle so they self-heal."""
    if not DOORBELL_IP:
        return
    client.publish(f"{DISCOVERY_PREFIX}/binary_sensor/apexsight_doorbell_reachable/config", json.dumps({
        "name": "Reachable", "unique_id": "apexsight_doorbell_reachable",
        "state_topic": DOORBELL_REACHABLE_STATE, "device_class": "connectivity",
        "icon": "mdi:bullhorn", "device": DOORBELL_DEVICE,
    }), retain=True)
    client.publish(f"{DISCOVERY_PREFIX}/sensor/apexsight_doorbell_talkback/config", json.dumps({
        "name": "Last Talkback", "unique_id": "apexsight_doorbell_talkback",
        "state_topic": DOORBELL_TALK_STATE, "json_attributes_topic": DOORBELL_TALK_STATE + "_attrs",
        "icon": "mdi:message-badge", "device": DOORBELL_DEVICE,
    }), retain=True)
    # A text box you can type into (HA UI / dashboard / automation) → the door speaks it via TTS.
    client.publish(f"{DISCOVERY_PREFIX}/text/apexsight_doorbell_say/config", json.dumps({
        "name": "Say", "unique_id": "apexsight_doorbell_say",
        "command_topic": DOORBELL_SAY_TOPIC, "state_topic": DOORBELL_SAY_STATE,
        "max": 255, "icon": "mdi:bullhorn", "device": DOORBELL_DEVICE,
    }), retain=True)

    reachable = False
    try:
        r = requests.get(f"{RELAY_URL}/v1/doorbell/status",
                         params={"pairing_code": PAIRING_CODE}, timeout=8)
        if r.ok:
            reachable = bool(r.json().get("reachable"))
    except Exception:
        pass
    client.publish(DOORBELL_REACHABLE_STATE, "ON" if reachable else "OFF", retain=True)

    clips = []
    try:
        r = requests.get(f"{RELAY_URL}/v1/doorbell/clips",
                         params={"pairing_code": PAIRING_CODE}, timeout=8)
        if r.ok:
            clips = r.json().get("clips", []) or []
    except Exception:
        pass
    current: set[str] = set()
    for c in clips:
        slug = c.get("slug")
        if not slug:
            continue
        name = c.get("name", slug)
        obj = "apexsight_doorbell_clip_" + re.sub(r"[^a-z0-9_]", "_", slug.lower())
        current.add(obj)
        client.publish(f"{DISCOVERY_PREFIX}/button/{obj}/config", json.dumps({
            "name": f"Say: {name}", "unique_id": obj, "object_id": obj,
            "command_topic": DOORBELL_PLAY_CLIP_TOPIC, "payload_press": slug,
            "icon": "mdi:bullhorn-variant", "device": DOORBELL_DEVICE,
        }), retain=True)
        _published_clip_buttons.add(obj)
    # Clear buttons for clips the user deleted.
    for obj in list(_published_clip_buttons - current):
        client.publish(f"{DISCOVERY_PREFIX}/button/{obj}/config", "", retain=True)
        _published_clip_buttons.discard(obj)


def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        log(f"connected to MQTT {MQTT_HOST}:{MQTT_PORT}, subscribing {TOPIC} + {EVENTS_TOPIC}")
        client.subscribe(TOPIC)
        client.subscribe(EVENTS_TOPIC)
        client.subscribe(MODE_TOPIC)
        log(f"subscribing {MODE_TOPIC} for house mode")
        client.subscribe(DOORBELL_TOPIC)
        log(f"subscribing {DOORBELL_TOPIC} for doorbell ring")
        if DOORBELL_IP:
            client.subscribe(DOORBELL_PLAY_URL_TOPIC)
            client.subscribe(DOORBELL_PLAY_CLIP_TOPIC)
            client.subscribe(DOORBELL_SAY_TOPIC)
            log(f"subscribing {DOORBELL_PLAY_URL_TOPIC} + {DOORBELL_PLAY_CLIP_TOPIC} + "
                f"{DOORBELL_SAY_TOPIC} for talkback")
        if AI_DESCRIPTIONS:
            client.subscribe(DESC_TOPIC)
            log(f"subscribing {DESC_TOPIC} for AI descriptions")
        # Publish the per-phone HA entities immediately on (re)connect so they appear at once rather
        # than after the first periodic tick; the background thread then keeps them fresh. On a
        # WORKER thread — the publish makes blocking HTTP calls to the relay (mode/status/clips),
        # and this callback runs on paho's network-loop thread right as queued messages arrive.
        def _initial_publish() -> None:
            try:
                _publish_devices(client)
            except Exception as exc:
                log("initial device publish failed:", exc)
        threading.Thread(target=_initial_publish, daemon=True).start()
    else:
        log(f"MQTT connect failed rc={rc}")


def _handle_description(event: dict) -> None:
    """A GenAI description landed for a tracked object — send a follow-up that replaces the
    original alert with the description. The relay applies the household's per-camera choice."""
    if event.get("type") != "description":
        return
    eid = event.get("id")
    desc = _concise(event.get("description", ""))
    if not eid or not desc:
        return
    rec = _pending.get(eid)
    if not rec:
        return  # no recent alert for this object
    now = time.time()
    # ONE description per REVIEW, not per object. The pending record is stored under every detection
    # of the review, so a review with several objects (build 291: two dogs and a person on the
    # driveway) got a GenAI description — and a follow-up push — for each of them. Keyed by review id.
    key = rec["review_id"]
    if key in _described and now - _described[key] < _PENDING_TTL:
        return
    _described[key] = now
    payload = {
        "pairing_code": PAIRING_CODE,
        "title": rec["title"],
        "body": desc,
        "camera": rec["camera"],
        "review_id": rec["review_id"],
        "apex_url": rec.get("apex_url", ""),
        "collapse_id": rec["review_id"],   # replace the original alert in place
        "is_description": True,            # relay honors the per-camera opt-out
        "announce": True,                  # read aloud in CarPlay (no second buzz)
        # The gate needs the same facts the instant alert was judged on, or a muted object/zone
        # slips through as a time-sensitive push. Empty lists are the pre-existing behaviour for
        # any record written before this field existed.
        "labels": rec.get("labels", []) or [],
        "zones": rec.get("zones", []) or [],
    }
    if rec.get("snapshot_url"):
        payload["snapshot_url"] = rec["snapshot_url"]
    if rec.get("thumbnail_url"):
        payload["thumbnail_url"] = rec["thumbnail_url"]
    # Off paho's network-loop thread (1.31.1): _post_to_relay can retry for ~33 s, and inline it
    # stalled every other message for that long — a doorbell ring, the next review's alert.
    _run_in_background(_forward_description, payload, rec["review_id"])


# How long a description waits for its review's alert to be confirmed before going out anyway.
# Covers the alert's own retry budget (3 attempts, 10 s timeouts, 1 + 2 s back-off).
_DESC_WAIT_FOR_ALERT_S = 45.0


def _run_in_background(fn, *args) -> None:
    threading.Thread(target=fn, args=args, daemon=True).start()


def _forward_description(payload: dict, review_id: str) -> None:
    """Send a description follow-up AFTER its review's alert. The description is built from a record
    written when the alert was BUILT, before its POST confirmed, so it could reach the relay first —
    and then the alert, arriving second with the same collapse id, replaced the AI sentence on the
    phone with the plain "Person · Front Door" (the description is sent once per review, so the
    better words were gone for good). Waiting is bounded: if the alert never confirms, the
    description still goes out (passive), and the alert's own retry replaces it later."""
    deadline = time.time() + _DESC_WAIT_FOR_ALERT_S
    while "alert" not in _notified.get(review_id, {}) and time.time() < deadline:
        time.sleep(0.5)
    last = _review_media.get(review_id) or {}
    if last.get("story"):
        # The final push already replaced the alert with Frigate's story of the whole review; one
        # object's sentence arriving after it would overwrite that with less (and older media).
        log(f"review {review_id}: description skipped, the final push already told the story")
        return
    # If the final went out first, keep ITS review-window GIF on screen rather than swapping the
    # record's (older, single-object) one back in.
    if "final" in _notified.get(review_id, {}):
        for key in ("snapshot_url", "thumbnail_url"):
            if last.get(key):
                payload[key] = last[key]
    _post_to_relay(payload, "description")


def on_message(client, userdata, msg):
    """paho callback. Never lets an exception out: paho re-raises it from loop_forever, which drops
    the MQTT connection for the 10 s reconnect pause — every alert published in that gap is lost
    (QoS 0). One malformed message (a JSON `null`, a non-object `after`) must cost only itself."""
    try:
        _on_message(client, userdata, msg)
    except Exception as exc:  # noqa: BLE001
        log(f"message on {getattr(msg, 'topic', '?')} failed: {exc!r}")


_mode_queue: "queue.Queue[str]" = queue.Queue()


def _mode_worker() -> None:
    while True:
        mode = _mode_queue.get()
        try:
            _post_mode(mode)
        except Exception as exc:  # noqa: BLE001
            log(f"mode post failed: {exc!r}")


threading.Thread(target=_mode_worker, daemon=True, name="mode-poster").start()


def _on_message(client, userdata, msg):
    # House mode arrives as a plain string ("home"/"night"/"away"), not JSON — handle it before the
    # JSON decode below (which would otherwise reject it).
    if msg.topic == MODE_TOPIC:
        # Off the MQTT thread (1.41.0): the relay answers a mode change only after pushing it to every
        # phone, and with APNs slow that held every alert and doorbell ring 10-20 s. One worker, in
        # order, so home -> away -> home can't land out of order.
        _mode_queue.put(msg.payload.decode("utf-8", "ignore"))
        return
    # Doorbell ring — any message on this topic fires the VoIP push (payload content ignored).
    # Worker thread, like the talkback handlers: the ring's own POST must not block the loop, and it
    # must not sit behind an in-flight alert forward either (both are now off-thread).
    if msg.topic == DOORBELL_TOPIC:
        threading.Thread(target=_post_doorbell, daemon=True).start()
        return
    # Doorbell talkback — play an audio URL (HA TTS/media) or a saved preset clip at the door.
    # CRITICAL: these run on WORKER THREADS, never inline. A play blocks until the clip finishes
    # (paced at real time), and this callback runs on paho's single network-loop thread — doing it
    # inline would stall ALL message handling, including the doorbell RING → CallKit push, for the
    # length of the clip (and a long stall would blow the MQTT keepalive entirely).
    if msg.topic == DOORBELL_PLAY_URL_TOPIC:
        url = msg.payload.decode("utf-8", "ignore").strip()
        _publish_last_talk(client, url[:80] or "URL")
        threading.Thread(target=_post_doorbell_play_url, args=(url,), daemon=True).start()
        return
    if msg.topic == DOORBELL_PLAY_CLIP_TOPIC:
        slug = msg.payload.decode("utf-8", "ignore").strip()
        _publish_last_talk(client, slug)
        threading.Thread(target=_post_doorbell_play_clip, args=(slug,), daemon=True).start()
        return
    if msg.topic == DOORBELL_SAY_TOPIC:
        text = msg.payload.decode("utf-8", "ignore").strip()
        _publish_last_talk(client, f"say: {text[:60]}")
        # Clear the text box state so it's ready for the next phrase (Last Talkback keeps the text).
        client.publish(DOORBELL_SAY_STATE, "", retain=True)
        threading.Thread(target=_post_doorbell_say, args=(text,), daemon=True).start()
        return
    try:
        event = json.loads(msg.payload.decode("utf-8"))
    except Exception as exc:
        log("bad payload:", exc)
        return
    if not isinstance(event, dict):
        return
    if AI_DESCRIPTIONS and msg.topic == DESC_TOPIC:
        _handle_description(event)
        return
    after = event.get("after") or event.get("before") or {}
    if not isinstance(after, dict):
        return
    # The events topic feeds the daily-recap tally and the smart alerts (memory only here — every
    # Frigate read and relay POST they need happens on the smart-alert worker thread).
    if msg.topic == EVENTS_TOPIC:
        _note_event_zones(after)
        _record_event(after)
        try:
            _smart().on_event(event.get("type", ""), after)
        except Exception as exc:  # noqa: BLE001 — a smart-alert bug must never stop the bridge
            log("smart alerts: event failed:", exc)
        return
    msg_type = event.get("type", "")
    stages = _stages_to_send(after, msg_type)
    if not stages:
        return
    review_id = after.get("id")
    now = time.time()
    # Forward on a WORKER THREAD, like the talkback handlers. _post_to_relay retries transient
    # failures with backoff (up to ~33s), and doing that inline on paho's single network-loop thread
    # stalls EVERY other message — including a time-critical doorbell RING — for the whole duration
    # (and risks blowing the MQTT keepalive). Dispatch and let the loop keep pumping messages.
    threading.Thread(target=_forward_stages, args=(after, stages, review_id, now), daemon=True).start()


# ---- smart alerts (1.31.0) ---------------------------------------------------------------------

def _frigate_json(path: str):
    """GET a Frigate API path on the LAN API, JSON or None. Bridge-only URL, never in a payload."""
    if not FRIGATE_API_URL:
        return None
    try:
        r = requests.get(f"{FRIGATE_API_URL}{path}", timeout=6)
        if r.status_code != 200:
            if r.status_code != 404:
                _note_frigate_problem("smart-alert", f"HTTP {r.status_code}")
            return None
        return r.json()
    except Exception as exc:  # noqa: BLE001
        _note_frigate_problem("smart-alert", repr(exc))
        return None


def _frigate_bytes(path: str):
    if not FRIGATE_API_URL:
        return None
    try:
        r = requests.get(f"{FRIGATE_API_URL}{path}", timeout=8)
        return r.content if r.status_code == 200 else None
    except Exception:  # noqa: BLE001
        return None


def _post_smart(payload: dict) -> None:
    # Own thread: _post_to_relay retries for up to ~33 s, which must not hold up the next check.
    threading.Thread(target=_post_to_relay, args=(payload, payload.get("kind", "smart")),
                     daemon=True).start()


_smart_instance = None
_smart_lock = threading.Lock()


def _smart():
    global _smart_instance
    with _smart_lock:
        if _smart_instance is None:
            _smart_instance = smart_alerts.SmartAlerts(
                smart_alerts.Options.from_env(os.environ),
                post=_post_smart, frigate_json=_frigate_json, frigate_bytes=_frigate_bytes,
                store_get=_get_cfg, store_set=_set_cfg, public_base=FRIGATE_BASE_URL,
                pairing_code=PAIRING_CODE, log=log)
        return _smart_instance


def _smart_ticker() -> None:
    """Every 5 s: confirm pending pickups/departures, fire due linger alerts, refresh known vehicles."""
    while True:
        try:
            _smart().tick()
        except Exception as exc:  # noqa: BLE001
            log("smart alerts: tick failed:", exc)
        time.sleep(5)


def _recording_check(names: list, config_at: float) -> tuple:
    """For each camera set to record around the clock: was anything saved in the last 5 minutes?
    The camera list comes from Frigate's config, re-read every 10 minutes. A check that can't be made
    says nothing about that camera (never a false alarm from our own failure)."""
    now = time.time()
    if now - config_at > 600:
        try:
            cfg = requests.get(f"{FRIGATE_API_URL}/api/config", timeout=10).json()
            names = [n for n, c in (cfg.get("cameras") or {}).items()
                     if (c.get("record") or {}).get("enabled")
                     and float(((c.get("record") or {}).get("continuous") or {}).get("days") or 0) > 0]
            config_at = now
        except Exception:  # noqa: BLE001
            pass
    saved = {}
    for name in names:
        try:
            r = requests.get(f"{FRIGATE_API_URL}/api/{name}/recordings",
                             params={"after": int(now - 300), "before": int(now)}, timeout=6)
            if r.status_code == 200:
                saved[name] = len(r.json()) > 0
        except Exception:  # noqa: BLE001
            pass
    return saved, names, config_at


# The Owlet bridge's own health report (bridge image 2026-12-03+): picture, the camera's sound vs
# silence being filled in, how many readers its audio feed has. Same LAN host as Frigate unless
# OWLET_HEALTH_URL says otherwise; "off" disables the check.
OWLET_HEALTH_URL = (os.environ.get("OWLET_HEALTH_URL")
                    or (f"http://{_FRIGATE_LAN_HOST}:8088/api/health" if _FRIGATE_LAN_HOST else "")).strip()


def monitor_sound_states(report: dict) -> dict:
    """Bridge health report -> {camera: is its own sound arriving}. Only cameras whose PICTURE is up
    are judged (a camera with no picture is the camera-offline alert, not this one). Sound counts as
    missing when the bridge has been filling silence for 2 minutes or more, when its audio pump is
    not running, or when more than one process reads the audio feed (they split the sound)."""
    out = {}
    for name, cam in ((report or {}).get("cameras") or {}).items():
        video = cam.get("video") or {}
        audio = cam.get("audio") or {}
        if video.get("alive") is not True:
            continue
        filling = audio.get("camera_sound") is False and (audio.get("silence_for") or 0) >= 120
        out[name] = bool(audio.get("pump_running")) and not filling and (audio.get("readers") or 0) <= 1
    return out


def _monitor_sound():
    """None when there is no bridge to ask or it didn't answer (never an alarm from our own failure)."""
    if not OWLET_HEALTH_URL or OWLET_HEALTH_URL.lower() == "off":
        return None
    try:
        r = requests.get(OWLET_HEALTH_URL, timeout=6)
        if r.status_code != 200:
            return None
        return monitor_sound_states(r.json())
    except Exception:  # noqa: BLE001
        return None


HEAL_AFTER = 180        # live with nothing saved this long: restart that camera's stream
HEAL_EVERY = 300        # and at most this often
_heal_state: dict = {}  # camera -> {"since": first seen not saving, "healed": last restart}


def _heal_recording(client, cameras, recording) -> None:
    """A camera that is live but saving nothing gets its stream restarted (off, then on again).

    Frigate records and detects with one ffmpeg per camera. When the camera's stream advertises an
    audio track that carries nothing at the moment ffmpeg connects, the recording output waits for a
    first audio frame forever: detection runs, nothing is saved, nothing is logged (reproduced
    2026-12-02 with Frigate's own arguments; the Owlet bridge's audio is what went quiet). A fresh
    connection once the audio is back records normally, so reconnect, and keep trying."""
    now = time.time()
    for name, saved in (recording or {}).items():
        live = ((cameras or {}).get(name) or 0) > 0
        if saved or not live:
            _heal_state.pop(name, None)
            continue
        entry = _heal_state.setdefault(name, {"since": now, "healed": 0.0})
        if now - entry["since"] < HEAL_AFTER or now - entry["healed"] < HEAL_EVERY:
            continue
        entry["healed"] = now
        topic = f"{FRIGATE_TOPIC_PREFIX}/{name}/enabled/set"
        log(f"health: {name} is live but nothing has been saved for {int(now - entry['since'])}s; restarting its stream")
        try:
            client.publish(topic, "OFF", qos=1)
            time.sleep(8)
        finally:
            # Never leave a camera off: ON goes out whatever happened above, twice.
            client.publish(topic, "ON", qos=1)
            time.sleep(2)
            client.publish(topic, "ON", qos=1)


def _health_ticker(client) -> None:
    """Every minute: is Frigate answering, is every camera delivering frames, is the alert feed
    connected? `health.HealthWatch` decides what is worth telling the phones (1.42.0)."""
    watch = health.HealthWatch()
    time.sleep(120)     # let a fresh start settle before judging anything
    always_recording: list = []     # cameras Frigate records around the clock
    config_at = 0.0
    while True:
        try:
            cameras = None
            recording = None
            frigate_ok = False
            if FRIGATE_API_URL:
                try:
                    r = requests.get(f"{FRIGATE_API_URL}/api/stats", timeout=8)
                    if r.status_code == 200:
                        frigate_ok = True
                        cameras = {name: (c or {}).get("camera_fps", 0)
                                   for name, c in (r.json().get("cameras") or {}).items()}
                        recording, always_recording, config_at = _recording_check(always_recording, config_at)
                except Exception:  # noqa: BLE001
                    frigate_ok = False
            else:
                frigate_ok = True   # no LAN API configured: nothing to judge
            _heal_recording(client, cameras, recording)
            for message in watch.feed(time.time(), frigate_ok, cameras, client.is_connected(), recording,
                                      _monitor_sound()):
                log(f"health: {message['title']} — {message['body']}")
                _post_smart({"pairing_code": PAIRING_CODE, "title": message["title"], "body": message["body"],
                             "camera": "", "review_id": "", "kind": "system_health",
                             # Unique per push: the relay sends a given collapse id to a phone only once, and
                             # a reminder or a second outage must still arrive.
                             "collapse_id": f"health-{int(time.time())}-{message['key']}"[:64],
                             "time_sensitive": True})
        except Exception as exc:  # noqa: BLE001
            log("health: check failed:", exc)
        time.sleep(60)


def main():
    if not RELAY_URL or not PAIRING_CODE:
        log("FATAL: relay_url and pairing_code are required in the addon options.")
        sys.exit(1)
    if not FRIGATE_BASE_URL:
        log("WARNING: frigate_base_url is empty — notifications will have no image.")
    elif FRIGATE_API_URL == FRIGATE_BASE_URL:
        log("WARNING: frigate_rtsp_host is empty — Frigate reads go to the public URL, where they "
            "401 behind the login, so pushes get no AI story or pinned frame.")

    _ensure_recap_table()

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2) if hasattr(mqtt, "CallbackAPIVersion") else mqtt.Client()
    if MQTT_USER:
        client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
    client.on_connect = on_connect
    client.on_message = on_message

    # Publish/refresh the per-phone HA entities in the background (paho's publish is thread-safe and
    # queues until the socket is up, so this is safe to start before connect + survives reconnects).
    threading.Thread(target=_device_publisher, args=(client,), daemon=True).start()
    # Watch for app arm/disarm requests and forward them to HA (consume-once, restart-safe).
    threading.Thread(target=_mode_request_watcher, args=(client,), daemon=True).start()
    threading.Thread(target=_frigate_switch_watcher, args=(client,), daemon=True).start()
    o = _smart().opts
    log(f"smart alerts: package={o.package_alerts} vehicles={o.vehicle_alerts} linger={o.linger_alerts}")
    threading.Thread(target=_smart_ticker, daemon=True).start()
    threading.Thread(target=_health_ticker, args=(client,), daemon=True, name="health").start()

    while True:
        try:
            client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
            client.loop_forever()
        except Exception as exc:
            log("MQTT loop error, retrying in 10s:", exc)
            time.sleep(10)


if __name__ == "__main__":
    main()
