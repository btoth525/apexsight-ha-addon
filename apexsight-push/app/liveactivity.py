"""Live Activities: one card per visit, up only while someone is there (1.30.0; presence 1.37.0;
visits 1.38.0).

A person alert (or a car whose plate or face Frigate knows) delivered to a phone that has Live
Activities on starts that phone's visit card with its push-to-start token. Further alerts on any camera
keep the same card and, when the camera or the name changes, update it in place: who it is ("Grandma",
"Taylor's Jeep"), where they are now, the cameras they passed through, and when they arrived (the card
counts up from that by itself).

It stays up only while someone is there. The card keeps the reviews still open; when the last one's
final arrives (Frigate saw them leave) it ends GRACE seconds later with a goodbye ("Left · here 3 min",
or the AI line when the final already has one) shown for GOODBYE seconds, then leaves the Lock Screen.
A new alert in between calls the end off. If a final never comes, the sweeper ends it CAP seconds after
the last alert.

Ending needs a way to reach the card. Best (1.39.0): each phone has its own broadcast channel; the
start subscribes the card to it (`input-push-channel`), and updates and the end go out on the
channel, with no token from the phone needed: a phone that never wakes the app in the background
(the wife's did exactly that) still clears. Until the app has the Broadcast capability, the relay
falls back to the activity's own push token, which iOS hands the app when the start push wakes it
(`input-push-token: 1` asks iOS 18+ for one). Ends go out at priority 10, because at 5 iOS may hold
one for hours on a phone that is locked and idle (it did: 2 hours).

The ActivityKit types live in the app (`ApexAlertAttributes`); the JSON keys below must match its
`ContentState` / attribute property names exactly. Every key added after 1.37.0 is optional there,
and `title`/`body` always carry finished human copy, so older apps show names and goodbyes too.
"""
import asyncio
import json
import time
from typing import Optional

from . import apns, db

GRACE = 15                         # after everyone left: a moment for them to come straight back
GOODBYE = 12                       # how long the goodbye stays on the Lock Screen
CAP = 1200                         # backstop: ended this long after the last alert when no review is open
OPEN_CAP = 3600                    # ...and this long when one still is (one long review sends no new alerts)
TOKEN_WAIT = 180                   # an activity whose token never came is given up on this long after it's due
REFRESH = CAP - 300                # an unchanged card is still re-pushed this often, so it never goes stale while someone's there
SWEEP_EVERY = 10
TRAIL = 4                          # cameras remembered on the card
ATTRIBUTES_TYPE = "ApexAlertAttributes"
VISIT = db.LA_VISIT
_GONE = ("410", "BadDeviceToken", "Unregistered", "BadEnvironmentKeyInToken", "ExpiredToken")
# Content-state keys the relay keeps for itself; never sent to the phone.
_PRIVATE = ("_pushed", "_shown", "_endFails")
END_GIVE_UP = 30                   # failed end pushes (one per sweep) before the relay stops trying
# One phone's card is changed by one thing at a time: two cameras alerting together started two
# cards, and a sweep ending a card while an alert updated it left a row with no token (1.39.1).
_locks: dict = {}


def _lock(device: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), device)
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock

# Frigate's delivery-company sub labels (cars), as a person would say them.
_COMPANIES = {"amazon": "Amazon", "ups": "UPS", "fedex": "FedEx", "usps": "USPS", "dhl": "DHL"}


def _base_label(label: str) -> str:
    name = (label or "").lower()
    return name[: -len("-verified")] if name.endswith("-verified") else name


def is_person(labels: Optional[list]) -> bool:
    return any(_base_label(label) == "person" for label in labels or [])


def _pretty(name: str) -> str:
    """'Taylors_Jeep' → "Taylor's Jeep", 'grandma' → 'Grandma': Frigate names are identifiers."""
    words = [w for w in str(name).replace("_", " ").split() if w]
    if not words:
        return ""
    words = [w if any(ch.isupper() for ch in w[1:]) else w[:1].upper() + w[1:] for w in words]
    first = words[0]
    if len(words) > 1 and len(first) > 2 and first.endswith("s") and not first.endswith("ss") and "'" not in first:
        words[0] = first[:-1] + "'s"
    return " ".join(words)


def who_from(labels: Optional[list], sub_labels: Optional[list], plate_name: str = "") -> Optional[str]:
    """Who the alert is about, in words, when Frigate knows: faces on a person ('Grandma',
    'Brandon & Grandma'), a known plate or car ("Taylor's Jeep"), a delivery company ('Amazon
    driver' / 'Amazon van'). None for a stranger."""
    names = []
    for sub in sub_labels or []:
        raw = str(sub or "").strip()
        if not raw or raw.lower() in ("unknown plate", "unknown"):
            continue
        names.append(raw)
    if plate_name:
        names.insert(0, plate_name)
    if not names:
        return None
    person = is_person(labels)
    company = next((_COMPANIES[n.lower()] for n in names if n.lower() in _COMPANIES), None)
    people = [n for n in names if n.lower() not in _COMPANIES]
    if people:
        pretty = list(dict.fromkeys(_pretty(n) for n in people if _pretty(n)))
        return " & ".join(pretty[:2]) if pretty else None
    if company:
        return f"{company} driver" if person else f"{company} van"
    return None


def is_visitor(labels: Optional[list], who: Optional[str]) -> bool:
    """A card is for a person, or for a car Frigate recognised (a stranger's car is just traffic)."""
    if is_person(labels):
        return True
    return bool(who) and any(_base_label(label) in ("car", "truck", "motorcycle") for label in labels or [])


def _place(camera_name: str, zones: Optional[list]) -> str:
    zone = next((str(z) for z in zones or [] if z), "")
    zone = zone.replace("_", " ").strip().title()
    return f"{camera_name} · {zone}" if zone and zone.lower() not in camera_name.lower() else camera_name


def _visit_copy(state: dict) -> tuple[str, str]:
    """The finished words for any app's card: title and body."""
    who = state.get("who") or "Someone"
    where = state.get("cameraName") or ""
    trail = state.get("trail") or []
    if state.get("gone"):
        stayed = max(0, int(state.get("lastSeen", 0) - state.get("arrived", state.get("lastSeen", 0))))
        minutes = max(1, round(stayed / 60))
        title = f"{who} left" if state.get("who") else "All clear"
        body = state.get("summary") or f"Here {minutes} min" + (f" · {' → '.join(trail)}" if len(trail) > 1 else "")
        return title, body
    title = f"{who} · {where}" if where else who
    body = " → ".join(trail) if len(trail) > 1 else (state.get("place") or where)
    return title, body


def content_state(title: str, body: str, review_id: str, now: int, **visit) -> dict:
    """The ActivityKit content-state. `visit` carries the 1.38.0 fields (camera, cameraName, who,
    arrived, trail, place, gone, summary); title and body are then rewritten from them."""
    state = {"title": title[:120], "body": body[:200], "reviewID": review_id, "lastSeen": float(now)}
    for key, value in visit.items():
        if value is not None:
            state[key] = value
    if "camera" in state:
        title, body = _visit_copy(state)
        state["title"], state["body"] = title[:120], body[:200]
    return state


def _public(state: dict) -> dict:
    return {k: v for k, v in state.items() if k not in _PRIVATE}


def _load(raw: Optional[str]) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _gone(detail: str) -> bool:
    return any(k in detail for k in _GONE)


async def on_person_alert(device_tokens: list, camera: str, camera_name: str, title: str, body: str,
                          review_id: str, labels: Optional[list], who: Optional[str] = None,
                          zones: Optional[list] = None) -> None:
    """Fire-and-forget from /v1/notify after the alert went out. Never raises."""
    if not camera or not is_visitor(labels, who):
        return
    now = int(time.time())
    for device in device_tokens:
        try:
            async with _lock(device):
                await _for_device(device, camera, camera_name or camera, title, body, review_id, now, who, zones)
        except Exception as exc:  # a Live Activity must never take the alert path down
            print(f"[liveactivity] {device[:8]}… {camera}: {exc!r}", flush=True)


async def _for_device(device: str, camera: str, camera_name: str, title: str, body: str,
                      review_id: str, now: int, who: Optional[str], zones: Optional[list]) -> None:
    start = db.la_start_token_for(device)
    if start is None:
        return
    row = db.la_activity_for(device, VISIT)
    # A card is still up while its backstop hasn't passed: an hour with a review open (1.39.2), else
    # 20 min. Using 20 min here started a second card on a long visit's next camera.
    showing = row is not None and now - int(row["last_alert"]) < _cap(row)
    previous = _load(row["state"]) if showing else {}

    trail = list(previous.get("trail") or [])
    if not trail or trail[-1] != camera_name:
        trail = (trail + [camera_name])[-TRAIL:]
    # Every camera the visit touched (ids), for the card's "That's family" (mutes them all).
    cameras = list(previous.get("cameras") or [])
    if camera not in cameras:
        cameras = (cameras + [camera])[-8:]
    # A push without zones says nothing about where on the camera they are: keep what we knew.
    place = (_place(camera_name, zones) if zones
             else previous.get("place") if previous.get("camera") == camera and previous.get("place") else camera_name)
    state = content_state(title, body, review_id, now,
                          camera=camera, cameraName=camera_name, who=who or previous.get("who"),
                          arrived=float(previous.get("arrived") or now), trail=trail, place=place,
                          cameras=cameras)
    for key in _PRIVATE:
        if previous.get(key):
            state[key] = previous[key]
    # Compared with what the phone is SHOWING, not with what the relay has stored: the presence hook
    # stores a name the moment it arrives, before this runs.
    shown = previous.get("_shown") or {}
    showing_now = {"camera": camera, "who": state.get("who"), "place": state.get("place")}
    changed = shown != showing_now

    if showing and row["activity_token"]:
        pushed = int(previous.get("_pushed") or 0)
        if not changed and now - pushed < REFRESH:
            # Nothing on the card would change: no push (the hourly budget is for real changes).
            state["_pushed"] = pushed
            db.touch_la_activity(device, VISIT, row["environment"], now, json.dumps(state), review_id)
            return
        payload = {"aps": {"timestamp": now, "event": "update", "content-state": _public(state),
                           "stale-date": now + CAP}}
        ok, detail = await apns.send_liveactivity(row["activity_token"], row["environment"], payload)
        if ok:
            state["_pushed"], state["_shown"] = now, showing_now
            db.touch_la_activity(device, VISIT, row["environment"], now, json.dumps(state), review_id)
            print(f"[liveactivity] {device[:8]}… visit: updated ({state['title']})", flush=True)
            return
        print(f"[liveactivity] {device[:8]}… visit: update failed {detail}", flush=True)
        if not _gone(detail):
            db.touch_la_activity(device, VISIT, row["environment"], now, json.dumps(state), review_id)
            return                      # transient: don't stack a second activity on the first
        db.delete_la_activity(device, VISIT)
    elif showing:
        # Started seconds ago and the app hasn't reported its update token yet: one is on screen
        # already, so don't start another.
        db.touch_la_activity(device, VISIT, row["environment"], now, json.dumps(state), review_id)
        return
    elif row is not None:
        db.delete_la_activity(device, VISIT)   # an old visit: its token is dead weight

    if not showing:
        # A fresh visit starts here.
        state = content_state(title, body, review_id, now, camera=camera, cameraName=camera_name, who=who,
                              arrived=float(now), trail=[camera_name], place=_place(camera_name, zones),
                              cameras=[camera])
    channel = await channel_for(device, start["environment"])
    aps = {
        "timestamp": now,
        "event": "start",
        "content-state": _public(state),
        "attributes-type": ATTRIBUTES_TYPE,
        "attributes": {"camera": camera, "cameraName": camera_name},
        # No sound: the alert notification itself already rang. This only presents the activity.
        "alert": {"title": state["title"], "body": state["body"]},
        "stale-date": now + CAP,
    }
    if channel:
        # iOS 18+: the card listens on this phone's broadcast channel, so the relay can update and
        # end it with no token from the phone at all (a phone that never wakes the app still clears).
        aps["input-push-channel"] = channel
    else:
        # iOS 18+: give the activity its own push token (and wake the app to report it), without
        # which the relay can never end it.
        aps["input-push-token"] = 1
    ok, detail = await apns.send_liveactivity(start["start_token"], start["environment"], {"aps": aps})
    if ok:
        state["_pushed"] = now
        state["_shown"] = {"camera": camera, "who": state.get("who"), "place": state.get("place")}
        db.touch_la_activity(device, VISIT, start["environment"], now, json.dumps(state), review_id)
        if channel:
            db.set_la_activity_token(device, VISIT, apns.CHANNEL_PREFIX + channel, start["environment"])
        print(f"[liveactivity] {device[:8]}… visit: started ({state['title']})", flush=True)
    else:
        print(f"[liveactivity] {device[:8]}… visit: start failed {detail}", flush=True)
        if _gone(detail):
            db.delete_la_start_token(device)


BROADCAST_RETRY = 3600             # after Apple refuses a channel (capability off), ask again this much later


async def channel_for(device: str, environment: str) -> Optional[str]:
    """This phone's broadcast channel, made on first use; None when broadcast is off (the
    Broadcast capability isn't enabled for the app yet, or `la_broadcast` is set to "off"), and then
    the relay falls back to per-activity tokens. Never raises."""
    try:
        if (db.get_config("la_broadcast", "") or "").lower() == "off":
            return None
        key = f"la_channel:{environment}:{device}"
        stored = db.get_config(key, "")
        if stored:
            return stored
        retry_at = int(db.get_config("la_broadcast_retry_at", "0") or 0)
        if int(time.time()) < retry_at:
            return None
        channel, detail = await apns.create_broadcast_channel(environment)
        if not channel:
            db.set_config("la_broadcast_retry_at", str(int(time.time()) + BROADCAST_RETRY))
            print(f"[liveactivity] broadcast channels unavailable ({detail}); using per-phone tokens", flush=True)
            return None
        db.set_config(key, channel)
        print(f"[liveactivity] {device[:8]}… has its own broadcast channel now", flush=True)
        return channel
    except Exception as exc:
        print(f"[liveactivity] broadcast channel: {exc!r}", flush=True)
        return None


def on_presence(camera: str, review_id: str, labels: Optional[list], now: Optional[int] = None,
                who: Optional[str] = None) -> None:
    """Someone on a camera, delivered or not (dedup keeps a split visit off the phones): any visit
    already showing stays up, and learns the name if this push has one. Never raises."""
    if not camera or not review_id or not is_visitor(labels, who):
        return
    try:
        db.la_present(camera, review_id, int(now if now is not None else time.time()), who)
    except Exception as exc:
        print(f"[liveactivity] {camera}: presence not recorded: {exc!r}", flush=True)


async def push_names(now: Optional[int] = None) -> int:
    """Send any visit card a name it has learned but not shown yet (a name usually arrives on a later
    push of the visit, often one dedup kept off the phones, so no alert path carries it). Never
    raises. Returns how many cards were updated."""
    now = int(now if now is not None else time.time())
    updated = 0
    try:
        rows = db.la_visits_with_tokens()
    except Exception as exc:
        print(f"[liveactivity] names: {exc!r}", flush=True)
        return 0
    for listed in rows:
        device = listed["device_token"]
        try:
            async with _lock(device):
                row = db.la_activity_for(device, VISIT)
                if row is None or not row["activity_token"] or row["ending_at"] is not None:
                    continue
                state = _load(row["state"])
                shown = state.get("_shown") or {}
                if not shown or not state.get("who") or shown.get("who") == state.get("who"):
                    continue
                state["lastSeen"] = float(now)
                state["title"], state["body"] = (t[:n] for t, n in zip(_visit_copy(state), (120, 200)))
                payload = {"aps": {"timestamp": now, "event": "update", "content-state": _public(state),
                                   "stale-date": now + CAP}}
                ok, detail = await apns.send_liveactivity(row["activity_token"], row["environment"], payload)
                if not ok:
                    continue
                # Only this push's own facts go back: a presence or final written during the await
                # (camera, trail, the goodbye's AI line) stays.
                latest = db.la_activity_for(device, VISIT)
                if latest is None:
                    continue
                fresh = _load(latest["state"])
                fresh["_pushed"] = now
                fresh["_shown"] = {**(fresh.get("_shown") or shown), "who": state.get("who")}
                db.la_set_state(device, VISIT, json.dumps(fresh))
                updated += 1
                print(f"[liveactivity] {device[:8]}… visit: it's {state['who']}", flush=True)
        except Exception as exc:
            print(f"[liveactivity] names: {exc!r}", flush=True)
    return updated


def on_review_final(camera: str, review_id: str, now: Optional[int] = None, who: Optional[str] = None,
                    summary: Optional[str] = None) -> None:
    """A review finished. A card with nothing else open on it ends in GRACE seconds (the next sweep
    after that), saying goodbye with `summary` when the final carries Frigate's AI line. Never raises."""
    if not review_id:
        return
    try:
        line = (summary or "").strip()
        n = db.la_review_closed(review_id, int(now if now is not None else time.time()) + GRACE, who,
                                line[:200] if line else None)
        if n:
            print(f"[liveactivity] {camera}: everyone left (review {review_id}), ending {n} in {GRACE}s", flush=True)
    except Exception as exc:
        print(f"[liveactivity] {camera}: final not recorded: {exc!r}", flush=True)


def _goodbye(row, now: int) -> dict:
    state = _load(row["state"])
    if not state:
        return content_state("", "", "", int(row["last_alert"]))
    state["gone"] = True
    state["lastSeen"] = float(min(now, int(row["ending_at"]) - GRACE) if row["ending_at"] is not None
                              else int(row["last_alert"]))
    if "camera" in state:
        state["title"], state["body"] = (t[:n] for t, n in zip(_visit_copy(state), (120, 200)))
    return _public(state)


async def sweep_once(now: Optional[int] = None) -> int:
    """End activities whose people left (or that hit the backstop), and keep a long visit's card from
    going stale. Returns how many rows were closed."""
    now = int(now if now is not None else time.time())
    closed = 0
    for listed in db.la_due_activities(now, now - CAP, now - OPEN_CAP):
        device, key = listed["device_token"], listed["camera"]
        async with _lock(device):
            row = db.la_activity_for(device, key)
            if row is None:
                continue
            due = int(row["ending_at"]) if row["ending_at"] is not None else int(row["last_alert"]) + _cap(row)
            if now < due:
                continue            # someone came back while this sweep was busy
            if await _end(row, now, due):
                closed += 1
    await _refresh_long_visits(now)
    return closed


def _cap(row) -> int:
    """How long a card may go without an alert: longer while one of its reviews is still open."""
    return OPEN_CAP if db._reviews(row["open_reviews"]) else CAP


async def _end(row, now: int, due: int) -> bool:
    """One due row: ended (True), or kept for the next sweep (False). Caller holds the lock."""
    device, key = row["device_token"], row["camera"]
    token = row["activity_token"]
    if not token:
        # The app hasn't reported this activity's token (yet): nothing can end it from here. It
        # may still come (the app reports it when iOS wakes it), so wait a little before letting go.
        # Meanwhile ask the APP to take the card down: a silent push wakes it, and it ends its own
        # card with the goodbye (1.43.2; needs app build 323). One phone on iOS 27.3 has never been
        # given a card token by iOS, so every card of hers stayed up until she opened the app.
        if key == VISIT and not _load(row["state"]).get("_bgEnd"):
            state = _goodbye(row, now)
            try:
                ok, detail = await apns.send_background(device, row["environment"], {
                    "aps": {"content-available": 1},
                    "la_end": {"visit": state.get("arrived") or 0, "state": state, "dismiss": now + GOODBYE}})
            except Exception as exc:  # noqa: BLE001 — a fallback must never break the sweep
                ok, detail = False, repr(exc)
            db.la_set_state(device, key, db._merge_state(row["state"], _bgEnd=now))
            print(f"[liveactivity] {device[:8]}… {key}: no card token; asked the app to end it "
                  f"({'sent' if ok else detail})", flush=True)
        if now - due < TOKEN_WAIT:
            return False
        print(f"[liveactivity] {device[:8]}… {key}: can't end, the phone never sent its token", flush=True)
        db.delete_la_activity(device, key)
        return True
    state = _goodbye(row, now)
    # The goodbye for a moment, then off the Lock Screen: it only belongs there while someone is.
    payload = {"aps": {"timestamp": now, "event": "end", "content-state": state,
                       "dismissal-date": now + (GOODBYE if key == VISIT else 0)}}
    ok, detail = await apns.send_liveactivity(token, row["environment"], payload, priority=10)
    channel = token.startswith(apns.CHANNEL_PREFIX)
    if not ok and channel and detail.startswith(("400", "404", "410")):
        # The channel itself is bad (deleted, or broadcast was switched off): forget it, so the
        # next card falls back to a token instead of naming a dead channel again.
        db.set_config(f"la_channel:{row['environment']}:{device}", "")
        print(f"[liveactivity] {device[:8]}… broadcast channel refused ({detail}); forgotten", flush=True)
    elif not ok and not _gone(detail):
        fails = int(_load(row["state"]).get("_endFails") or 0) + 1
        if fails < END_GIVE_UP:
            db.la_set_state(device, key, db._merge_state(row["state"], _endFails=fails))
            print(f"[liveactivity] {device[:8]}… {key}: end failed {detail}, retrying ({fails})", flush=True)
            return False        # transient: try again next sweep
        print(f"[liveactivity] {device[:8]}… {key}: end failed {fails} times ({detail}); giving up", flush=True)
    why = "everyone left" if row["ending_at"] is not None else f"no final in {_cap(row) // 60} min"
    print(f"[liveactivity] {device[:8]}… {key}: ended ({why}: {state.get('title', '')})" if ok
          else f"[liveactivity] {device[:8]}… {key}: not ended ({detail})", flush=True)
    db.delete_la_activity(device, key)
    return True


async def _refresh_long_visits(now: int) -> None:
    """A visit that goes on and on under one review sends nothing new (only first alerts push), so
    its stale date would pass with someone still there and the phone would end it. Move it on."""
    for listed in db.la_visits_with_tokens():
        device = listed["device_token"]
        async with _lock(device):
            row = db.la_activity_for(device, VISIT)
            if row is None or not row["activity_token"] or row["ending_at"] is not None:
                continue
            state = _load(row["state"])
            if not state.get("_pushed") or now - int(state["_pushed"]) < REFRESH or now - int(row["last_alert"]) >= _cap(row):
                continue
            state["lastSeen"] = float(int(row["last_alert"]))
            payload = {"aps": {"timestamp": now, "event": "update", "content-state": _public(state),
                               "stale-date": now + CAP}, }
            # Priority 10: at 5 iOS may sit on it, and a card left stale gets ended by the phone. One
            # push per 15 min is nothing against the budget.
            ok, _ = await apns.send_liveactivity(row["activity_token"], row["environment"], payload, priority=10)
            if ok:
                latest = db.la_activity_for(device, VISIT)
                if latest is not None:
                    db.la_set_state(device, VISIT, db._merge_state(latest["state"], _pushed=now))
                print(f"[liveactivity] {device[:8]}… visit: still there, card kept fresh", flush=True)


async def sweeper() -> None:
    while True:
        await asyncio.sleep(SWEEP_EVERY)
        try:
            await sweep_once()
        except Exception as exc:
            print(f"[liveactivity] sweep failed: {exc!r}", flush=True)
