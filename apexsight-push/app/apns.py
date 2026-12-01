"""APNs token-based (.p8) push sender.

Uses HTTP/2 to Apple's APNs with a provider JWT signed by your .p8 key
(ES256). The same provider token works for both the production and sandbox
endpoints; we pick the host per-device from the environment recorded at
registration.

No secrets live here — the .p8 PEM, Key ID, Team ID and Bundle ID are read
from the DB config table (populated via the admin GUI).
"""
import asyncio
import json
import time
from typing import Optional

import httpx
import jwt

from . import db

PROD_HOST = "https://api.push.apple.com"
SANDBOX_HOST = "https://api.sandbox.push.apple.com"

# Apple requires the provider token be refreshed no more than once every 20
# minutes and treated as stale after 60. Refresh at 45 to stay safely inside.
_TOKEN_TTL = 45 * 60

_cached_token: Optional[str] = None
_cached_at: float = 0.0
_cached_kid: Optional[str] = None


class APNsNotConfigured(Exception):
    pass


def _credentials() -> tuple[str, str, str, str, str]:
    p8 = db.get_config("apns_p8")
    key_id = db.get_config("apns_key_id")
    team_id = db.get_config("apns_team_id")
    bundle_id = db.get_config("apns_bundle_id")
    env_mode = db.get_config("apns_env_mode", "auto")
    if not (p8 and key_id and team_id and bundle_id):
        raise APNsNotConfigured(
            "APNs is not fully configured. Upload your .p8 and set Key ID, "
            "Team ID and Bundle ID in the admin settings page."
        )
    return p8, key_id, team_id, bundle_id, env_mode


def _provider_token(p8: str, key_id: str, team_id: str) -> str:
    global _cached_token, _cached_at, _cached_kid
    now = time.time()
    if _cached_token and _cached_kid == key_id and (now - _cached_at) < _TOKEN_TTL:
        return _cached_token
    token = jwt.encode(
        {"iss": team_id, "iat": int(now)},
        p8,
        algorithm="ES256",
        headers={"kid": key_id},
    )
    _cached_token, _cached_at, _cached_kid = token, now, key_id
    return token


def _host_for(environment: str, env_mode: str) -> str:
    # env_mode "auto" trusts what the device reported at registration;
    # forcing "production"/"sandbox" overrides every device (useful for debugging).
    effective = environment if env_mode == "auto" else env_mode
    return SANDBOX_HOST if effective == "sandbox" else PROD_HOST


def is_configured() -> bool:
    try:
        _credentials()
        return True
    except APNsNotConfigured:
        return False


_shared_client: Optional[httpx.AsyncClient] = None

# httpx's default keepalive_expiry is 5s. Alerts and rings are minutes apart (median gap measured
# ~12 min), so the pooled connection was ALWAYS gone and every ring and alert paid a fresh
# TCP+TLS handshake to APNs first (measured ~108-141 ms cold vs ~33 ms warm). Keep it for 10 min;
# Apple recommends holding the connection open. A person alert usually goes out seconds before the
# doorbell press, so the ring now rides that warm connection.
#
# The short read timeout bounds the one real cost of a long keepalive: a socket a NAT silently
# dropped would otherwise stall a ring for the full old 10s before failing. APNs answers in well
# under a second when it answers at all.
_APNS_TIMEOUT = httpx.Timeout(5.0, connect=3.0, pool=3.0)
_APNS_LIMITS = httpx.Limits(max_connections=10, max_keepalive_connections=4, keepalive_expiry=600.0)
# What a kept-alive socket that APNs or a NAT closed while idle raises on first use (plus a
# reconnect that fails once). httpcore has already discarded that connection, so one immediate
# retry opens a fresh one. Timeouts are deliberately NOT here: a read timeout falls through to the
# caller's 502/503, which the bridge already retries — retrying it here too would stack a second
# 5s stall onto a ring.
_RETRY_ON_STALE = (httpx.ConnectError, httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)


def _apns_client() -> httpx.AsyncClient:
    """One long-lived HTTP/2 client, reused across sends. Fanning an alert to N phones then
    multiplexes over kept-alive connections to APNs — Apple explicitly recommends reusing the
    connection — instead of doing N TLS handshakes + N fresh HTTP/2 connections per push."""
    global _shared_client
    if _shared_client is None or _shared_client.is_closed:
        _shared_client = httpx.AsyncClient(http2=True, timeout=_APNS_TIMEOUT, limits=_APNS_LIMITS)
    return _shared_client


async def _post(url: str, headers: dict, body: str) -> httpx.Response:
    """POST to APNs, retrying ONCE on a dead kept-alive socket (see _RETRY_ON_STALE)."""
    try:
        return await _apns_client().post(url, headers=headers, content=body)
    except _RETRY_ON_STALE:
        return await _apns_client().post(url, headers=headers, content=body)


async def send_to_token(
    device_token: str, environment: str, payload: dict, collapse_id: str = ""
) -> tuple[bool, str]:
    """Send one push. Returns (ok, detail). detail is APNs' reason on failure."""
    p8, key_id, team_id, bundle_id, env_mode = _credentials()
    headers = {
        "authorization": f"bearer {_provider_token(p8, key_id, team_id)}",
        "apns-topic": bundle_id,
        "apns-push-type": "alert",
        "apns-priority": "10",
    }
    if collapse_id:
        # APNs caps the collapse identifier at 64 bytes. Reusing it across the
        # instant alert and the follow-up full-GIF push makes the second one
        # replace the first in place instead of stacking a duplicate.
        headers["apns-collapse-id"] = collapse_id[:64]
    url = f"{_host_for(environment, env_mode)}/3/device/{device_token}"
    try:
        resp = await _post(url, headers, json.dumps(payload))
    except httpx.HTTPError as exc:
        return False, f"network error: {exc}"

    if resp.status_code == 200:
        return True, "ok"
    reason = ""
    try:
        reason = resp.json().get("reason", "")
    except Exception:
        reason = resp.text.strip()
    return False, f"{resp.status_code} {reason}".strip()


# A Live Activity subscribed to a broadcast channel (relay 1.39.0) is stored with this prefix instead
# of a per-activity token, so every caller of send_liveactivity reaches it the same way.
CHANNEL_PREFIX = "channel:"
_MANAGE_HOSTS = {"production": "https://api-manage-broadcast.push.apple.com:2196",
                 "sandbox": "https://api-manage-broadcast.sandbox.push.apple.com:2195"}
# Apple documents api.push.apple.com for broadcasts; its own examples use api-broadcast.*. Try both.
_BROADCAST_HOSTS = {"production": ("https://api.push.apple.com", "https://api-broadcast.push.apple.com"),
                    "sandbox": ("https://api.sandbox.push.apple.com", "https://api-broadcast.sandbox.push.apple.com")}


def _effective(environment: str, env_mode: str) -> str:
    effective = environment if env_mode == "auto" else env_mode
    return "sandbox" if effective == "sandbox" else "production"


async def create_broadcast_channel(environment: str) -> tuple[Optional[str], str]:
    """A new Live Activity broadcast channel that keeps the latest message for an offline phone.
    Returns (channel id, detail); (None, reason) when broadcast isn't enabled for the app (the
    Broadcast capability in the developer portal) or APNs refused."""
    p8, key_id, team_id, bundle_id, env_mode = _credentials()
    url = f"{_MANAGE_HOSTS[_effective(environment, env_mode)]}/1/apps/{bundle_id}/channels"
    headers = {"authorization": f"bearer {_provider_token(p8, key_id, team_id)}"}
    try:
        resp = await _apns_client().post(url, headers=headers,
                                         content=json.dumps({"message-storage-policy": 1, "push-type": "LiveActivity"}))
    except httpx.HTTPError as exc:
        return None, f"network error: {exc}"
    channel = resp.headers.get("apns-channel-id")
    if resp.status_code in (200, 201) and channel:
        return channel, "ok"
    try:
        reason = resp.json().get("reason", "")
    except Exception:
        reason = resp.text.strip()
    return None, f"{resp.status_code} {reason}".strip()


async def _send_broadcast(channel: str, environment: str, payload: dict, priority: int) -> tuple[bool, str]:
    p8, key_id, team_id, bundle_id, env_mode = _credentials()
    aps = payload.get("aps") or {}
    # Kept for a phone that's offline: an end for up to an hour, an update for ten minutes.
    expiration = int(time.time()) + (3600 if aps.get("event") == "end" else 600)
    headers = {
        "authorization": f"bearer {_provider_token(p8, key_id, team_id)}",
        "apns-push-type": "liveactivity",
        "apns-channel-id": channel,
        "apns-priority": str(priority),
        "apns-expiration": str(expiration),
    }
    detail = "no broadcast host"
    for host in _BROADCAST_HOSTS[_effective(environment, env_mode)]:
        try:
            resp = await _apns_client().post(f"{host}/4/broadcasts/apps/{bundle_id}", headers=headers,
                                             content=json.dumps(payload))
        except httpx.HTTPError as exc:
            detail = f"network error: {exc}"
            continue
        if resp.status_code == 200:
            return True, "ok"
        try:
            reason = resp.json().get("reason", "")
        except Exception:
            reason = resp.text.strip()
        detail = f"{resp.status_code} {reason}".strip()
        if resp.status_code != 404:
            break
    return False, detail


async def send_liveactivity(token: str, environment: str, payload: dict, priority: int = 10) -> tuple[bool, str]:
    """Send one ActivityKit push (start / update / end) to a push-to-start or per-activity token, or
    (a token stored as `channel:<id>`) on that activity's broadcast channel.

    Same provider token as alerts; Live Activity pushes go to `<bundle>.push-type.liveactivity` with
    `apns-push-type: liveactivity`. Returns (ok, detail) like `send_to_token`."""
    if token.startswith(CHANNEL_PREFIX):
        return await _send_broadcast(token[len(CHANNEL_PREFIX):], environment, payload, priority)
    p8, key_id, team_id, bundle_id, env_mode = _credentials()
    headers = {
        "authorization": f"bearer {_provider_token(p8, key_id, team_id)}",
        "apns-topic": f"{bundle_id}.push-type.liveactivity",
        "apns-push-type": "liveactivity",
        "apns-priority": str(priority),
    }
    url = f"{_host_for(environment, env_mode)}/3/device/{token}"
    try:
        resp = await _apns_client().post(url, headers=headers, content=json.dumps(payload))
    except httpx.HTTPError as exc:
        return False, f"network error: {exc}"
    if resp.status_code == 200:
        return True, "ok"
    reason = ""
    try:
        reason = resp.json().get("reason", "")
    except Exception:
        reason = resp.text.strip()
    return False, f"{resp.status_code} {reason}".strip()


async def send_background(device_token: str, environment: str, payload: dict) -> tuple[bool, str]:
    """Send a SILENT background push (content-available) — wakes the app briefly with no banner.
    APNs requires push-type `background` + priority `5` for these (a 10 gets rejected/throttled).
    Used to tell every phone "the house mode changed" so widgets/Lock Screen update app-closed."""
    p8, key_id, team_id, bundle_id, env_mode = _credentials()
    headers = {
        "authorization": f"bearer {_provider_token(p8, key_id, team_id)}",
        "apns-topic": bundle_id,
        "apns-push-type": "background",
        "apns-priority": "5",
    }
    url = f"{_host_for(environment, env_mode)}/3/device/{device_token}"
    try:
        resp = await _post(url, headers, json.dumps(payload))
    except httpx.HTTPError as exc:
        return False, f"network error: {exc}"
    if resp.status_code == 200:
        return True, "ok"
    try:
        reason = resp.json().get("reason", "")
    except Exception:
        reason = resp.text.strip()
    return False, f"{resp.status_code} {reason}".strip()


async def send_voip(voip_token: str, environment: str, payload: dict) -> tuple[bool, str, str]:
    """Send a PushKit VoIP push (rings the phone via CallKit). Uses the same .p8 provider token,
    but the topic is `<bundle>.voip` and the push type is `voip`. Returns (ok, detail, apns_id).

    `apns-expiration: 0` is deliberate. With the header absent, APNs STORES an undeliverable push
    and retries it later — which for a doorbell means the phone can start ringing minutes after
    the visitor gave up and left, for a doorstep that is now empty. A ring is a one-shot event
    about this moment: deliver it now or not at all. The bridge already retries a genuinely failed
    forward three times, so nothing is lost by refusing Apple's store-and-forward.

    The returned `apns-id` is what Apple's own delivery logs are keyed on, so a ring that APNs
    accepted but the phone never showed can be chased past our own logs.
    """
    p8, key_id, team_id, bundle_id, env_mode = _credentials()
    headers = {
        "authorization": f"bearer {_provider_token(p8, key_id, team_id)}",
        "apns-topic": f"{bundle_id}.voip",
        "apns-push-type": "voip",
        "apns-priority": "10",
        "apns-expiration": "0",
    }
    url = f"{_host_for(environment, env_mode)}/3/device/{voip_token}"
    try:
        resp = await _post(url, headers, json.dumps(payload))
    except httpx.HTTPError as exc:
        return False, f"network error: {exc}", ""
    apns_id = resp.headers.get("apns-id", "")
    if resp.status_code == 200:
        return True, "ok", apns_id
    reason = ""
    try:
        reason = resp.json().get("reason", "")
    except Exception:
        reason = resp.text.strip()
    return False, f"{resp.status_code} {reason}".strip(), apns_id


def build_payload(
    *,
    title: str,
    body: str,
    camera: str = "",
    review_id: str = "",
    apex_url: str = "",
    snapshot_url: str = "",
    thumbnail_url: str = "",
    snapshot_path: str = "",
    frigate_token: str = "",
    silent: bool = False,
    announce: bool = False,
    labels: list | None = None,
    zones: list | None = None,
    score: float = 0.0,
    threat_level: int = 0,
    ai_summary: str = "",
    ai_concerns: str = "",
    time_sensitive: bool = False,
    detection_id: str = "",
    kind: str = "",
    follow_up: bool = False,
) -> dict:
    """Build the APNs payload the ApexSight NotificationService extension expects.

    `mutable-content: 1` lets the extension run and attach the snapshot/GIF, so
    the alert renders rich media even when the app is fully closed.

    `silent=True` is used for the follow-up full-event GIF update: it keeps the
    alert visible (so the extension still runs and swaps in the complete GIF via
    the shared collapse-id) but drops the sound and uses a passive interruption
    level so the user isn't buzzed a second time.
    """
    aps = {
        "alert": {"title": title, "body": body},
        "mutable-content": 1,
        "category": "APEX_FRIGATE_ALERT",
    }
    # (Through /v1/notify every follow-up is `follow_up` and passive — see above; this branch is the
    # payload-level rule for a caller that isn't replacing an alert.)
    # An AI rating above routine OVERRIDES `silent`. The follow-up push is normally a quiet
    # in-place upgrade (better GIF, better words) that must not buzz a second time — but when the
    # model flagged the activity as worth a look, that quiet upgrade is exactly the notification
    # the user needs pulled out of their pocket. Time-sensitive breaks through Focus.
    if follow_up:
        # A follow-up (AI description, final GIF, any later phase) REPLACES the alert already on the
        # phone via the shared collapse id. It must never buzz or banner again: one activity, one
        # alert (build 291: a dog + person on the driveway produced four alerting banners). The
        # better words and media still land in Notification Center and the long-press view.
        aps["interruption-level"] = "passive"
    elif time_sensitive:
        # A smart alert that needs someone now (an unknown person took the package, someone has been
        # lingering at the door): breaks through Focus AND makes a sound.
        aps["interruption-level"] = "time-sensitive"
        aps["sound"] = "default"
    elif threat_level >= 1:
        aps["interruption-level"] = "time-sensitive"
        if threat_level >= 2:
            aps["sound"] = "default"
    elif silent:
        aps["interruption-level"] = "passive"
    elif announce:
        # Announce-able (read aloud by iOS "Announce Notifications" in CarPlay/AirPods) but no
        # second buzz — used for the AI-description follow-up.
        aps["interruption-level"] = "time-sensitive"
    else:
        aps["sound"] = "default"
    if camera:
        aps["thread-id"] = f"apex-{camera}"

    payload: dict = {"aps": aps}
    # The NotificationService extension bumps the app-icon badge per push; a follow-up that REPLACES
    # an existing alert (the silent final GIF, or the announce-only AI description) must not add to
    # the count. Flag those so the extension skips the bump (it also only bumps when review_id is set,
    # which already excludes the recap summary).
    if silent or announce or follow_up:
        payload["no_badge"] = True
    # Mirror the local-notification userInfo contract exactly.
    if review_id:
        payload["review_id"] = review_id
    if camera:
        payload["camera"] = camera
    if apex_url:
        payload["apex_url"] = apex_url
    elif review_id:
        payload["apex_url"] = f"apex://review?id={review_id}"
    if snapshot_url:
        payload["snapshot_url"] = snapshot_url
    if snapshot_path:
        # Relative path; the extension resolves it against the app-group base URL.
        payload["snapshot_path"] = snapshot_path
    if thumbnail_url:
        payload["thumbnail_url"] = thumbnail_url
    if frigate_token:
        payload["frigate_token"] = frigate_token
    # Lets the app's foreground re-check (NotificationResponseDelegate.willPresent) evaluate the
    # SAME per-object/zone mutes the server-side per-device gate already used to decide delivery —
    # without this, foreground presentation could only honor camera-level mutes (a muted object/zone
    # would still show a banner while foregrounded). Mirrors the app's own objects.first convention.
    # Surfaced to the app so the Review tab / banners can show the same rating the push used,
    # and so the foreground re-check can reason about it.
    if threat_level:
        payload["threat_level"] = threat_level
    if ai_summary:
        payload["ai_summary"] = ai_summary[:400]
    if ai_concerns:
        payload["ai_concerns"] = ai_concerns[:300]
    if labels:
        payload["label"] = labels[0]
        # Every label (1.30.1): a delivery reads ["car", "ups"], and the app's notification extension
        # needs the carrier to show its logo — the first label alone was "car".
        payload["labels"] = [str(label) for label in labels][:8]
    if zones:
        payload["zones"] = zones
    # The tracked object the push is about, so the long-press view can follow it in a panoramic
    # frame (fetches /api/events/<id> for its path) without first resolving the review.
    if detection_id:
        payload["detection_id"] = detection_id
    if kind:
        payload["kind"] = kind
    if score:
        payload["score"] = score
    return payload


async def deliver_to_pairing(pairing_code: str, payload: dict, collapse_id: str = "", gate=None) -> dict:
    """Fan a payload out to every device registered under a pairing code.

    `gate`, if given, is called per device token → (deliver: bool, reason: str). A device the gate
    suppresses is skipped (its per-device notification prefs muted this event); the reason is logged
    so the decision is auditable in the add-on logs. The gate is FAIL-OPEN by contract, so a device
    is only ever skipped on an affirmative, confident mute.

    Prunes tokens APNs reports as permanently gone (410 / BadDeviceToken /
    Unregistered) so the table stays clean.
    """
    rows = db.devices_for(pairing_code)
    sent, failed, pruned, suppressed = 0, 0, 0, 0
    errors: list[str] = []
    delivered: list[str] = []
    deliverable = []
    for row in rows:
        token = row["device_token"]
        if gate is not None:
            deliver, reason = gate(token)
            print(f"[gate] {token[:8]}… {'deliver' if deliver else 'SUPPRESS'}: {reason}", flush=True)
            if not deliver:
                suppressed += 1
                continue
        deliverable.append(row)
    # Every phone AT ONCE: serially, each later phone waited out the previous one's APNs round
    # trip. They multiplex over the shared HTTP/2 client, and gather() keeps results in row order.
    results = await asyncio.gather(
        *(send_to_token(row["device_token"], row["environment"], payload, collapse_id)
          for row in deliverable))
    for row, (ok, detail) in zip(deliverable, results):
        token = row["device_token"]
        if ok:
            sent += 1
            delivered.append(token)
            continue
        failed += 1
        errors.append(detail)
        # BadEnvironmentKeyInToken = token registered under the wrong APNs environment for this
        # relay's key — permanent for that registration, never deliverable → prune like 410.
        if any(k in detail for k in ("410", "BadDeviceToken", "Unregistered",
                                     "BadEnvironmentKeyInToken")):
            # Conditional on the row's updated_at from our earlier read — a concurrent
            # re-register between then and now would have already bumped updated_at, so this
            # prune no-ops instead of deleting the device's fresh registration out from under it.
            db.delete_device_if_unchanged(token, row["updated_at"])
            pruned += 1
    return {"devices": len(rows), "sent": sent, "failed": failed,
            "pruned": pruned, "suppressed": suppressed, "errors": errors, "delivered": delivered}
