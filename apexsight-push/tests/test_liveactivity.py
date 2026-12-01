"""Live Activities (1.30.0): start / update / end decisions and the two registration endpoints.

APNs is mocked (no network); the DB is a throwaway temp dir.

Run:  PYTHONPATH=. PAIRING_CODE=APEX-TEST-0000 python3 tests/test_liveactivity.py
"""
import asyncio
import importlib
import os
import tempfile

os.environ["APEX_DATA_DIR"] = tempfile.mkdtemp(prefix="apextest_la_")
os.environ.setdefault("PAIRING_CODE", "APEX-TEST-0000")
os.environ["APEX_SECRET_KEY"] = "testsecret"

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
importlib.reload(m)
from app import apns, db, liveactivity  # noqa: E402

ok = []


def check(name, cond):
    ok.append(bool(cond))
    print(("PASS" if cond else "FAIL"), name)


sent = []
reply = {"result": (True, "ok")}


async def fake_send(token, environment, payload, priority=10):
    sent.append((token, payload, priority))
    return reply.get(token, reply["result"])

apns.send_liveactivity = fake_send
liveactivity.apns.send_liveactivity = fake_send

DEV = "a" * 64
OTHER = "b" * 64
START = "c" * 64
ACT = "d" * 64
CODE = os.environ["PAIRING_CODE"]

with TestClient(m.app) as c:
    db.upsert_device(DEV, m._canonical_code(CODE), "production", "ios")

    # --- registration endpoints
    r = c.post("/v1/liveactivity/register", json={"pairing_code": "WRONG-CODE", "device_token": DEV, "start_token": START})
    check("register refuses a wrong pairing code", r.status_code == 403)
    r = c.post("/v1/liveactivity/register", json={"pairing_code": CODE, "device_token": OTHER, "start_token": START})
    check("register refuses a phone that isn't registered for push", r.status_code == 404)
    r = c.post("/v1/liveactivity/register", json={"pairing_code": CODE, "device_token": DEV, "start_token": "zz-not-hex"})
    check("register refuses a non-hex token", r.status_code == 422)
    r = c.post("/v1/liveactivity/register", json={"pairing_code": CODE, "device_token": DEV, "start_token": START})
    check("register stores the push-to-start token", r.status_code == 200 and db.la_start_token_for(DEV)["start_token"] == START)

    def alert(labels, camera="doorbell", title="Person at Doorbell", review="rev1"):
        asyncio.run(liveactivity.on_person_alert([DEV], camera, "Doorbell", title, "3:42 PM", review, labels))

    # --- start
    sent.clear()
    alert(["car"])
    check("no Live Activity for a car-only alert", not sent)
    alert(["person-verified"])
    check("a person alert starts one", len(sent) == 1 and sent[0][0] == START)
    aps = sent[0][1]["aps"]
    check("start payload names the ActivityKit type", aps.get("attributes-type") == "ApexAlertAttributes"
          and aps.get("attributes") == {"camera": "doorbell", "cameraName": "Doorbell"})
    check("start content-state keys match the Swift ContentState",
          set(aps["content-state"]) == {"title", "body", "reviewID", "lastSeen"})
    check("start carries a stale-date and a silent alert", aps.get("stale-date", 0) > aps["timestamp"]
          and "sound" not in aps.get("alert", {}) and aps.get("event") == "start")
    check("start asks iOS for the activity's own token (else it can never be ended)", aps.get("input-push-token") == 1)

    sent.clear()
    alert(["person"], review="rev2")
    check("a second person alert before the app reports its token doesn't start a duplicate", not sent)

    # --- update via the per-activity token
    r = c.post("/v1/liveactivity/activity", json={"pairing_code": CODE, "device_token": DEV, "camera": "doorbell",
                                                   "activity_token": ACT})
    check("activity token stored", r.status_code == 200 and db.la_activity_for(DEV, "doorbell")["activity_token"] == ACT)
    sent.clear()
    alert(["person"], title="Person still at Doorbell", review="rev3")
    check("next person alert updates the showing activity", len(sent) == 1 and sent[0][0] == ACT
          and sent[0][1]["aps"]["event"] == "update"
          and sent[0][1]["aps"]["content-state"]["title"] == "Person still at Doorbell")

    # --- a dead activity token: start a fresh one
    sent.clear()
    reply[ACT] = (False, "410 Unregistered")      # the activity is gone; the start token is fine
    alert(["person"], review="rev4")
    del reply[ACT]
    check("410 on update falls back to a fresh start", [p[1]["aps"]["event"] for p in sent] == ["update", "start"])

    # --- a different camera is its own activity
    sent.clear()
    alert(["person"], camera="Side_Gate", review="rev5")
    check("another camera gets its own activity", len(sent) == 1 and sent[0][1]["aps"]["attributes"]["camera"] == "Side_Gate")

    # --- sweeper: the backstop ends activities whose final never came
    c.post("/v1/liveactivity/activity", json={"pairing_code": CODE, "device_token": DEV, "camera": "doorbell",
                                              "activity_token": ACT})
    sent.clear()
    closed = asyncio.run(liveactivity.sweep_once(now=10**10))
    ends = [p for p in sent if p[1]["aps"]["event"] == "end"]
    check("backstop ends a long-quiet activity at once, priority 10", len(ends) == 1 and ends[0][0] == ACT
          and ends[0][1]["aps"]["dismissal-date"] <= ends[0][1]["aps"]["timestamp"] and ends[0][2] == 10)
    check("...and forgets every quiet row", closed == 2 and db.la_activity_for(DEV, "doorbell") is None
          and db.la_activity_for(DEV, "Side_Gate") is None)

    sent.clear()
    closed = asyncio.run(liveactivity.sweep_once())
    check("sweeper leaves nothing to do right after", closed == 0 and not sent)

    # --- presence: up while someone's there, gone soon after they leave
    import time as _t
    now = int(_t.time())
    sent.clear()
    alert(["person"], review="visit1")
    c.post("/v1/liveactivity/activity", json={"pairing_code": CODE, "device_token": DEV, "camera": "doorbell",
                                              "activity_token": ACT})
    sent.clear()
    check("still there 10 minutes later: not ended", asyncio.run(liveactivity.sweep_once(now=now + 600)) == 0 and not sent)
    liveactivity.on_review_final("doorbell", "someone-else", now=now + 610)
    check("a final for another review changes nothing", db.la_activity_for(DEV, "doorbell")["ending_at"] is None)
    liveactivity.on_review_final("doorbell", "visit1", now=now + 620)
    check("final of the only open review sets the end", db.la_activity_for(DEV, "doorbell")["ending_at"] == now + 620 + liveactivity.GRACE)
    check("not ended inside the grace", asyncio.run(liveactivity.sweep_once(now=now + 625)) == 0 and not sent)
    liveactivity.on_presence("doorbell", "visit2", ["person"], now=now + 628)
    check("back within the grace: the end is called off", db.la_activity_for(DEV, "doorbell")["ending_at"] is None
          and asyncio.run(liveactivity.sweep_once(now=now + 700)) == 0)
    liveactivity.on_presence("doorbell", "carvisit", ["car"], now=now + 701)
    check("a car alone doesn't count as someone there", "carvisit" not in db.la_activity_for(DEV, "doorbell")["open_reviews"])
    liveactivity.on_review_final("doorbell", "visit1", now=now + 705)
    check("one of two visits over: still up", db.la_activity_for(DEV, "doorbell")["ending_at"] is None)
    liveactivity.on_review_final("doorbell", "visit2", now=now + 710)
    sent.clear()
    closed = asyncio.run(liveactivity.sweep_once(now=now + 710 + liveactivity.GRACE))
    check("everyone gone: ended right after the grace, at priority 10, off the Lock Screen at once",
          closed == 1 and len(sent) == 1 and sent[0][0] == ACT and sent[0][2] == 10
          and sent[0][1]["aps"]["event"] == "end"
          and sent[0][1]["aps"]["dismissal-date"] <= sent[0][1]["aps"]["timestamp"]
          and db.la_activity_for(DEV, "doorbell") is None)

    # --- a transient APNs failure retries; a tokenless activity waits for its token, then gives up
    alert(["person"], review="visit3")
    c.post("/v1/liveactivity/activity", json={"pairing_code": CODE, "device_token": DEV, "camera": "doorbell",
                                              "activity_token": ACT})
    liveactivity.on_review_final("doorbell", "visit3", now=now)
    reply[ACT] = (False, "500 InternalServerError")
    check("transient failure keeps the row for the next sweep",
          asyncio.run(liveactivity.sweep_once(now=now + 60)) == 0 and db.la_activity_for(DEV, "doorbell") is not None)
    del reply[ACT]
    check("...and the next sweep ends it", asyncio.run(liveactivity.sweep_once(now=now + 70)) == 1)

    alert(["person"], review="visit4")             # no token reported this time
    liveactivity.on_review_final("doorbell", "visit4", now=now)
    sent.clear()
    check("no token yet: waits for it", asyncio.run(liveactivity.sweep_once(now=now + 60)) == 0
          and db.la_activity_for(DEV, "doorbell") is not None)
    c.post("/v1/liveactivity/activity", json={"pairing_code": CODE, "device_token": DEV, "camera": "doorbell",
                                              "activity_token": ACT})
    check("token arrives late: ended on the next sweep", asyncio.run(liveactivity.sweep_once(now=now + 70)) == 1
          and len(sent) == 1 and sent[0][0] == ACT)
    alert(["person"], review="visit5")
    liveactivity.on_review_final("doorbell", "visit5", now=now)
    sent.clear()
    check("never comes: given up after the wait", asyncio.run(liveactivity.sweep_once(
          now=now + liveactivity.GRACE + liveactivity.TOKEN_WAIT + 1)) == 1 and not sent
          and db.la_activity_for(DEV, "doorbell") is None)

    # --- the phone reporting an ended activity doesn't wipe a newer one
    NEW = "e" * 64
    alert(["person"], review="visit6")
    c.post("/v1/liveactivity/activity", json={"pairing_code": CODE, "device_token": DEV, "camera": "doorbell",
                                              "activity_token": NEW})
    c.post("/v1/liveactivity/activity", json={"pairing_code": CODE, "device_token": DEV, "camera": "doorbell",
                                              "activity_token": "", "ended_token": ACT})
    check("an older activity's end leaves the current row", db.la_activity_for(DEV, "doorbell")["activity_token"] == NEW)
    c.post("/v1/liveactivity/activity", json={"pairing_code": CODE, "device_token": DEV, "camera": "doorbell",
                                              "activity_token": ""})
    check("an end report right after a fresh alert (old app, no token) leaves it too",
          db.la_activity_for(DEV, "doorbell") is not None)
    c.post("/v1/liveactivity/activity", json={"pairing_code": CODE, "device_token": DEV, "camera": "doorbell",
                                              "activity_token": "", "ended_token": NEW})
    check("its own end report clears it", db.la_activity_for(DEV, "doorbell") is None)

    # --- turning it off
    r = c.post("/v1/liveactivity/register", json={"pairing_code": CODE, "device_token": DEV, "start_token": ""})
    check("empty start token turns Live Activities off", r.status_code == 200 and db.la_start_token_for(DEV) is None)
    sent.clear()
    alert(["person"], review="rev6")
    check("no Live Activity once it's off", not sent)

    # --- notify hook: only first-stage alerts, only delivered phones
    called = []

    async def fake_on_alert(*args):
        called.append(args)

    liveactivity.on_person_alert = fake_on_alert
    m.liveactivity.on_person_alert = fake_on_alert

    async def fake_deliver(code, payload, collapse_id="", gate=None):
        return {"devices": 1, "sent": 1, "failed": 0, "pruned": 0, "suppressed": 0, "errors": [], "delivered": [DEV]}

    m.apns.deliver_to_pairing = fake_deliver
    m.apns.is_configured = lambda: True
    base = {"pairing_code": CODE, "title": "Person", "body": "x", "camera": "doorbell", "review_id": "r9",
            "labels": ["person"]}
    c.post("/v1/notify", json=base)
    c.post("/v1/notify", json={**base, "review_id": "r10", "silent": True})
    c.post("/v1/notify", json={**base, "review_id": "r11", "is_description": True})
    check("notify hands only the first-stage alert to Live Activities",
          len(called) == 1 and called[0][0] == [DEV] and called[0][1] == "doorbell")

    # --- notify: finals end it even when the push itself goes nowhere (disarmed)
    r = c.post("/v1/liveactivity/register", json={"pairing_code": CODE, "device_token": DEV, "start_token": START})
    db.touch_la_activity(DEV, "doorbell", "production", int(_t.time()), "{}", "r20")
    db.set_config(f"gate:{m._canonical_code(CODE)}", '{"disarmed": true}')
    c.post("/v1/notify", json={**base, "review_id": "r21"})
    check("a person alert counts as presence even while disarmed",
          "r21" in db.la_activity_for(DEV, "doorbell")["open_reviews"])
    c.post("/v1/notify", json={**base, "review_id": "r20", "stage": "final", "silent": True})
    c.post("/v1/notify", json={**base, "review_id": "r21", "stage": "final", "silent": True})
    check("finals end it even while disarmed", db.la_activity_for(DEV, "doorbell")["ending_at"] is not None)
    db.set_config(f"gate:{m._canonical_code(CODE)}", "{}")

print(f"\n{sum(ok)}/{len(ok)} passed")
raise SystemExit(0 if all(ok) else 1)
