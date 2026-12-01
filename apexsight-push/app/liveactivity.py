"""Live Activities for person alerts — one per camera per phone (1.30.0; presence 1.37.0).

When a person alert is delivered to a phone that has Live Activities on, the relay starts a Live
Activity for that camera with the phone's push-to-start token, or — if one is already showing for that
camera — updates it with the per-activity token the app reported.

It stays up only while someone is there (1.37.0). Each activity keeps the camera's reviews that are
still open; when the last one's final arrives (Frigate saw them leave) it ends GRACE seconds later and
leaves the Lock Screen at once. A new person alert in between calls the end off. If a final never
comes, the sweeper ends it CAP seconds after the camera's last person alert.

Ending needs the activity's own push token, which iOS hands the app when the start push wakes it.
`input-push-token: 1` on the start asks iOS 18+ for that token; the end goes out at priority 10,
because at 5 iOS may hold it for hours on a phone that is locked and idle (it did: 2 hours).

The ActivityKit types live in the app (`ApexAlertAttributes`); the JSON keys below must match its
`ContentState` / attribute property names exactly.
"""
import asyncio
import json
import time
from typing import Optional

from . import apns, db

GRACE = 15                         # after everyone left: a moment for them to come straight back
CAP = 1200                         # backstop: ended this long after the last person alert, final or not
TOKEN_WAIT = 180                   # an activity whose token never came is given up on this long after it's due
SWEEP_EVERY = 10
ATTRIBUTES_TYPE = "ApexAlertAttributes"
_GONE = ("410", "BadDeviceToken", "Unregistered", "BadEnvironmentKeyInToken", "ExpiredToken")


def is_person(labels: Optional[list]) -> bool:
    for label in labels or []:
        name = (label or "").lower()
        if name.endswith("-verified"):
            name = name[: -len("-verified")]
        if name == "person":
            return True
    return False


def content_state(title: str, body: str, review_id: str, now: int) -> dict:
    return {"title": title[:120], "body": body[:200], "reviewID": review_id, "lastSeen": float(now)}


def _gone(detail: str) -> bool:
    return any(k in detail for k in _GONE)


async def on_person_alert(device_tokens: list, camera: str, camera_name: str, title: str, body: str,
                          review_id: str, labels: Optional[list]) -> None:
    """Fire-and-forget from /v1/notify after the alert went out. Never raises."""
    if not camera or not is_person(labels):
        return
    now = int(time.time())
    for device in device_tokens:
        try:
            await _for_device(device, camera, camera_name, title, body, review_id, now)
        except Exception as exc:  # a Live Activity must never take the alert path down
            print(f"[liveactivity] {device[:8]}… {camera}: {exc!r}", flush=True)


async def _for_device(device: str, camera: str, camera_name: str, title: str, body: str,
                      review_id: str, now: int) -> None:
    start = db.la_start_token_for(device)
    if start is None:
        return
    state = content_state(title, body, review_id, now)
    row = db.la_activity_for(device, camera)
    showing = row is not None and now - int(row["last_alert"]) < CAP

    if showing and row["activity_token"]:
        payload = {"aps": {"timestamp": now, "event": "update", "content-state": state,
                           "stale-date": now + CAP}}
        ok, detail = await apns.send_liveactivity(row["activity_token"], row["environment"], payload)
        if ok:
            db.touch_la_activity(device, camera, row["environment"], now, json.dumps(state), review_id)
            print(f"[liveactivity] {device[:8]}… {camera}: updated", flush=True)
            return
        print(f"[liveactivity] {device[:8]}… {camera}: update failed {detail}", flush=True)
        if not _gone(detail):
            return                      # transient: don't stack a second activity on the first
        db.delete_la_activity(device, camera)
    elif showing:
        # Started seconds ago and the app hasn't reported its update token yet: one is on screen
        # already, so don't start another.
        db.touch_la_activity(device, camera, row["environment"], now, json.dumps(state), review_id)
        return
    elif row is not None:
        db.delete_la_activity(device, camera)   # an old one for this camera: its token is dead weight

    payload = {"aps": {
        "timestamp": now,
        "event": "start",
        "content-state": state,
        "attributes-type": ATTRIBUTES_TYPE,
        "attributes": {"camera": camera, "cameraName": camera_name or camera},
        # iOS 18+: give the activity its own push token (and wake the app to report it), without
        # which the relay can never end it.
        "input-push-token": 1,
        # No sound: the alert notification itself already rang. This only presents the activity.
        "alert": {"title": title[:120], "body": body[:200]},
        "stale-date": now + CAP,
    }}
    ok, detail = await apns.send_liveactivity(start["start_token"], start["environment"], payload)
    if ok:
        db.touch_la_activity(device, camera, start["environment"], now, json.dumps(state), review_id)
        print(f"[liveactivity] {device[:8]}… {camera}: started", flush=True)
    else:
        print(f"[liveactivity] {device[:8]}… {camera}: start failed {detail}", flush=True)
        if _gone(detail):
            db.delete_la_start_token(device)


def on_presence(camera: str, review_id: str, labels: Optional[list], now: Optional[int] = None) -> None:
    """A person alert on this camera, delivered or not (dedup keeps a split visit off the phones):
    any activity already showing for it stays up. Never raises."""
    if not camera or not review_id or not is_person(labels):
        return
    try:
        db.la_camera_present(camera, review_id, int(now if now is not None else time.time()))
    except Exception as exc:
        print(f"[liveactivity] {camera}: presence not recorded: {exc!r}", flush=True)


def on_review_final(camera: str, review_id: str, now: Optional[int] = None) -> None:
    """A review on this camera finished. An activity with nothing else open on it ends in GRACE
    seconds (the next sweep after that). Never raises."""
    if not camera or not review_id:
        return
    try:
        n = db.la_camera_review_closed(camera, review_id, int(now if now is not None else time.time()) + GRACE)
        if n:
            print(f"[liveactivity] {camera}: everyone left (review {review_id}), ending {n} in {GRACE}s", flush=True)
    except Exception as exc:
        print(f"[liveactivity] {camera}: final not recorded: {exc!r}", flush=True)


async def sweep_once(now: Optional[int] = None) -> int:
    """End activities whose people left (or that hit the backstop). Returns how many rows were closed."""
    now = int(now if now is not None else time.time())
    closed = 0
    for row in db.la_due_activities(now, now - CAP):
        device, camera = row["device_token"], row["camera"]
        token = row["activity_token"]
        due = int(row["ending_at"]) if row["ending_at"] is not None else int(row["last_alert"]) + CAP
        if not token:
            # The app hasn't reported this activity's token (yet): nothing can end it from here. It
            # may still come (the app reports it when iOS wakes it), so wait a little before letting go.
            if now - due < TOKEN_WAIT:
                continue
            print(f"[liveactivity] {device[:8]}… {camera}: can't end, the phone never sent its token", flush=True)
            db.delete_la_activity(device, camera)
            closed += 1
            continue
        state = json.loads(row["state"]) if row["state"] else content_state("", "", "", int(row["last_alert"]))
        # Off the Lock Screen at once: it only belongs there while someone is.
        payload = {"aps": {"timestamp": now, "event": "end", "content-state": state, "dismissal-date": now}}
        ok, detail = await apns.send_liveactivity(token, row["environment"], payload, priority=10)
        if not ok and not _gone(detail):
            print(f"[liveactivity] {device[:8]}… {camera}: end failed {detail}, retrying", flush=True)
            continue                # transient: try again next sweep
        why = "everyone left" if row["ending_at"] is not None else f"no final in {CAP // 60} min"
        print(f"[liveactivity] {device[:8]}… {camera}: ended ({why})" if ok
              else f"[liveactivity] {device[:8]}… {camera}: already gone ({detail})", flush=True)
        db.delete_la_activity(device, camera)
        closed += 1
    return closed


async def sweeper() -> None:
    while True:
        await asyncio.sleep(SWEEP_EVERY)
        try:
            await sweep_once()
        except Exception as exc:
            print(f"[liveactivity] sweep failed: {exc!r}", flush=True)
