"""Live Activities (1.30.0): start / update / end decisions and the two registration endpoints.

APNs is mocked (no network); the DB is a throwaway temp dir.

Run:  PYTHONPATH=. PAIRING_CODE=APEX-TEST-0000 python3 tests/test_liveactivity.py
"""
import asyncio
import importlib
import json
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


background = []


async def fake_background(device_token, environment, payload):
    background.append((device_token, payload))
    return True, "ok"


apns.send_background = fake_background
liveactivity.apns.send_background = fake_background


async def fake_send(token, environment, payload, priority=10):
    sent.append((token, payload, priority))
    return reply.get(token, reply["result"])

apns.send_liveactivity = fake_send
liveactivity.apns.send_liveactivity = fake_send

channels = {"next": None, "made": 0}


async def fake_channel(environment):
    channels["made"] += 1
    return (channels["next"], "ok") if channels["next"] else (None, "400 BroadcastFeatureNotEnabled")

apns.create_broadcast_channel = fake_channel
liveactivity.apns.create_broadcast_channel = fake_channel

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

    V = liveactivity.VISIT

    def alert(labels, camera="doorbell", title="Person at Doorbell", review="rev1", who=None, zones=None, name=None):
        asyncio.run(liveactivity.on_person_alert([DEV], camera, name or camera.replace("_", " ").title(), title,
                                                 "3:42 PM", review, labels, who=who, zones=zones))

    def report(token, camera="doorbell", ended=""):
        return c.post("/v1/liveactivity/activity", json={"pairing_code": CODE, "device_token": DEV, "camera": camera,
                                                         "activity_token": token, "ended_token": ended})

    # --- names
    check("faces read as names", liveactivity.who_from(["person"], ["Grandma"]) == "Grandma")
    check("two faces", liveactivity.who_from(["person"], ["Brandon", "Grandma"]) == "Brandon & Grandma")
    check("Frigate car names read naturally", liveactivity.who_from(["car"], ["Taylors_Jeep"]) == "Taylor's Jeep"
          and liveactivity.who_from(["car"], ["Grandmas_Tesla"]) == "Grandma's Tesla")
    check("delivery companies", liveactivity.who_from(["car"], ["amazon"]) == "Amazon van"
          and liveactivity.who_from(["person"], ["ups"]) == "UPS driver")
    check("a known plate from the app's registry", liveactivity.who_from(["car"], [], "Mom's Van") == "Mom's Van")
    check("strangers have no name", liveactivity.who_from(["person"], []) is None
          and liveactivity.who_from(["car"], ["Unknown Plate"]) is None)
    check("a stranger's car is not a visitor; a known one is",
          not liveactivity.is_visitor(["car"], None) and liveactivity.is_visitor(["car"], "Taylor's Jeep"))

    # --- start
    sent.clear()
    alert(["car"])
    check("no Live Activity for a stranger's car", not sent)
    alert(["person-verified"], zones=["porch"])
    check("a person alert starts one", len(sent) == 1 and sent[0][0] == START)
    aps = sent[0][1]["aps"]
    check("start payload names the ActivityKit type and the first camera", aps.get("attributes-type") == "ApexAlertAttributes"
          and aps.get("attributes") == {"camera": "doorbell", "cameraName": "Doorbell"})
    st = aps["content-state"]
    check("start content-state has every Swift field and no private ones",
          {"title", "body", "reviewID", "lastSeen", "camera", "cameraName", "arrived", "trail", "place"} <= set(st)
          and not any(k.startswith("_") for k in st))
    check("finished copy for older apps", st["title"] == "Someone · Doorbell" and st["place"] == "Doorbell · Porch")
    check("start carries a stale-date and a silent alert", aps.get("stale-date", 0) > aps["timestamp"]
          and "sound" not in aps.get("alert", {}) and aps.get("event") == "start")
    check("start asks iOS for the activity's own token (else it can never be ended)", aps.get("input-push-token") == 1)
    arrived = st["arrived"]

    sent.clear()
    alert(["person"], review="rev2")
    check("a second alert before the app reports its token doesn't start a duplicate", not sent)

    # --- the phone reports its token for the camera the card started on
    r = report(ACT)
    check("token lands on the visit", r.status_code == 200 and db.la_activity_for(DEV, V)["activity_token"] == ACT)

    sent.clear()
    alert(["person"], review="rev3")
    check("same camera, nothing new: no push", not sent)
    alert(["person"], review="rev3b", who="Grandma")
    check("a name learned: the card updates", len(sent) == 1 and sent[0][0] == ACT
          and sent[0][1]["aps"]["event"] == "update"
          and sent[0][1]["aps"]["content-state"]["title"] == "Grandma · Doorbell")
    sent.clear()
    alert(["person"], camera="Front_Driveway", review="rev3c")
    st = sent[0][1]["aps"]["content-state"] if sent else {}
    check("moving to another camera: the same card follows, keeps the name, the arrival and the trail",
          len(sent) == 1 and sent[0][0] == ACT and st.get("camera") == "Front_Driveway"
          and st.get("who") == "Grandma" and st.get("arrived") == arrived
          and st.get("trail") == ["Doorbell", "Front Driveway"] and st.get("body") == "Doorbell → Front Driveway"
          and st.get("cameras") == ["doorbell", "Front_Driveway"])
    check("a camera's own report still finds the visit", db.la_activity_reported(DEV, "Front_Driveway")["camera"] == V)

    # --- a dead activity token: start a fresh one
    sent.clear()
    reply[ACT] = (False, "410 Unregistered")      # the activity is gone; the start token is fine
    alert(["person"], camera="Side_Gate", review="rev4")
    del reply[ACT]
    check("410 on update falls back to a fresh start", [p[1]["aps"]["event"] for p in sent] == ["update", "start"])

    # --- backstop
    report(ACT)
    sent.clear()
    closed = asyncio.run(liveactivity.sweep_once(now=10**10))
    ends = [p for p in sent if p[1]["aps"]["event"] == "end"]
    check("backstop ends a long-quiet visit, priority 10, with a goodbye", len(ends) == 1 and ends[0][0] == ACT
          and ends[0][2] == 10 and ends[0][1]["aps"]["content-state"].get("gone") is True)
    check("...and forgets it", closed == 1 and db.la_activity_for(DEV, V) is None)
    sent.clear()
    check("sweeper leaves nothing to do right after", asyncio.run(liveactivity.sweep_once()) == 0 and not sent)

    # --- presence: up while someone's there, a goodbye soon after they leave
    import time as _t
    now = int(_t.time())
    sent.clear()
    alert(["person"], review="visit1")
    report(ACT)
    sent.clear()
    check("still there 10 minutes later: not ended", asyncio.run(liveactivity.sweep_once(now=now + 600)) == 0 and not sent)
    liveactivity.on_review_final("doorbell", "someone-else", now=now + 610)
    check("a final for another review changes nothing", db.la_activity_for(DEV, V)["ending_at"] is None)
    liveactivity.on_review_final("doorbell", "visit1", now=now + 620)
    check("final of the only open review sets the end", db.la_activity_for(DEV, V)["ending_at"] == now + 620 + liveactivity.GRACE)
    check("not ended inside the grace", asyncio.run(liveactivity.sweep_once(now=now + 625)) == 0 and not sent)
    liveactivity.on_presence("Backyard_Wide", "kids", ["person"], now=now + 627)
    check("someone on a camera the visit never touched doesn't hold it up",
          db.la_activity_for(DEV, V)["ending_at"] is not None and "kids" not in db.la_activity_for(DEV, V)["open_reviews"])
    liveactivity.on_presence("doorbell", "visit2", ["person"], now=now + 628)
    check("back on the visit's camera within the grace: the end is called off", db.la_activity_for(DEV, V)["ending_at"] is None
          and asyncio.run(liveactivity.sweep_once(now=now + 700)) == 0)
    liveactivity.on_presence("doorbell", "carvisit", ["car"], now=now + 701)
    check("a stranger's car doesn't count as someone there", "carvisit" not in db.la_activity_for(DEV, V)["open_reviews"])
    liveactivity.on_presence("doorbell", "jeep", ["car"], now=now + 702, who="Taylor's Jeep")
    check("a known car does, and names the visit", "jeep" in db.la_activity_for(DEV, V)["open_reviews"]
          and json.loads(db.la_activity_for(DEV, V)["state"]).get("who") == "Taylor's Jeep")
    liveactivity.on_review_final("doorbell", "visit1", now=now + 705)
    liveactivity.on_review_final("doorbell", "jeep", now=now + 706)
    check("one of two visits over: still up", db.la_activity_for(DEV, V)["ending_at"] is None)
    liveactivity.on_review_final("doorbell", "visit2", now=now + 710, summary="Taylor carried groceries inside.")
    sent.clear()
    closed = asyncio.run(liveactivity.sweep_once(now=now + 710 + liveactivity.GRACE))
    st = sent[0][1]["aps"]["content-state"] if sent else {}
    check("everyone gone: ended right after the grace at priority 10, the goodbye up briefly",
          closed == 1 and len(sent) == 1 and sent[0][0] == ACT and sent[0][2] == 10
          and sent[0][1]["aps"]["event"] == "end"
          and 0 < sent[0][1]["aps"]["dismissal-date"] - sent[0][1]["aps"]["timestamp"] <= liveactivity.GOODBYE
          and db.la_activity_for(DEV, V) is None)
    check("the goodbye says who left and the AI line", st.get("gone") is True
          and st.get("title") == "Taylor's Jeep left" and st.get("body") == "Taylor carried groceries inside.")
    check("...and when they were last seen, not when the sweep ran", st.get("lastSeen") == now + 710)

    # --- a goodbye without an AI line says how long they stayed
    t0 = int(_t.time())
    alert(["person"], review="visit7")
    report(ACT)
    alert(["person"], camera="Front_Driveway", review="visit8")
    db.touch_la_activity(DEV, V, "production", t0, db.la_activity_for(DEV, V)["state"].replace(
        f'"arrived": {json.loads(db.la_activity_for(DEV, V)["state"])["arrived"]}', f'"arrived": {float(t0 - 185)}'), "visit7")
    liveactivity.on_review_final("doorbell", "visit7", now=t0)
    liveactivity.on_review_final("Front_Driveway", "visit8", now=t0)
    sent.clear()
    asyncio.run(liveactivity.sweep_once(now=t0 + liveactivity.GRACE))
    st = sent[0][1]["aps"]["content-state"] if sent else {}
    check("no AI line: how long, and where they went", st.get("title") == "All clear"
          and st.get("body") == "Here 3 min · Doorbell → Front Driveway")

    # --- a transient APNs failure retries; a tokenless visit waits for its token, then gives up
    alert(["person"], review="visit3")
    report(ACT)
    liveactivity.on_review_final("doorbell", "visit3", now=now)
    reply[ACT] = (False, "500 InternalServerError")
    check("transient failure keeps the row for the next sweep",
          asyncio.run(liveactivity.sweep_once(now=now + 60)) == 0 and db.la_activity_for(DEV, V) is not None)
    del reply[ACT]
    check("...and the next sweep ends it", asyncio.run(liveactivity.sweep_once(now=now + 70)) == 1)

    alert(["person"], review="visit4")             # no token reported this time
    liveactivity.on_review_final("doorbell", "visit4", now=now)
    sent.clear()
    check("no token yet: waits for it", asyncio.run(liveactivity.sweep_once(now=now + 60)) == 0
          and db.la_activity_for(DEV, V) is not None)
    report(ACT)
    check("token arrives late: ended on the next sweep", asyncio.run(liveactivity.sweep_once(now=now + 70)) == 1
          and len(sent) == 1 and sent[0][0] == ACT)
    alert(["person"], review="visit5")
    liveactivity.on_review_final("doorbell", "visit5", now=now)
    sent.clear()
    background.clear()
    asyncio.run(liveactivity.sweep_once(now=now + liveactivity.GRACE + 5))
    asyncio.run(liveactivity.sweep_once(now=now + liveactivity.GRACE + 20))
    check("no token: the app is asked ONCE, by silent push, to end its own card with the goodbye",
          len(background) == 1 and background[0][0] == DEV
          and background[0][1]["aps"] == {"content-available": 1}
          and background[0][1]["la_end"]["state"].get("gone") is True
          and background[0][1]["la_end"]["dismiss"] > now and not sent)
    check("never comes: given up after the wait", asyncio.run(liveactivity.sweep_once(
          now=now + liveactivity.GRACE + liveactivity.TOKEN_WAIT + 1)) == 1 and not sent
          and db.la_activity_for(DEV, V) is None)

    # --- the phone reporting an ended activity doesn't wipe a newer one
    NEW = "e" * 64
    alert(["person"], review="visit6")
    report(NEW)
    report("", ended=ACT)
    check("an older activity's end leaves the current row", db.la_activity_for(DEV, V)["activity_token"] == NEW)
    report("")
    check("an end report right after a fresh alert (old app, no token) leaves it too", db.la_activity_for(DEV, V) is not None)
    report("", ended=NEW)
    check("its own end report clears it", db.la_activity_for(DEV, V) is None)

    # --- a 1.37.0 per-camera row still drains
    db.touch_la_activity(DEV, "Garage", "production", now, "{}", "old1")
    db.set_la_activity_token(DEV, "Garage", ACT, "production")
    liveactivity.on_review_final("Garage", "old1", now=now)
    sent.clear()
    check("an old per-camera activity still ends, off the Lock Screen at once",
          asyncio.run(liveactivity.sweep_once(now=now + liveactivity.GRACE)) == 1 and sent
          and sent[0][1]["aps"]["dismissal-date"] == sent[0][1]["aps"]["timestamp"])

    # --- broadcast channels: unavailable → tokens (and Apple isn't asked again for an hour)
    check("broadcast off: the start asked for a token, Apple was asked for a channel once",
          channels["made"] == 1)
    db.delete_la_activity(DEV, V)
    alert(["person"], review="b0")
    check("...and not again within the hour", channels["made"] == 1)

    # --- broadcast on: the card listens on the phone's own channel; no token needed to end it
    db.delete_la_activity(DEV, V)
    db.set_config("la_broadcast_retry_at", "0")
    channels["next"] = "Q0gx"
    sent.clear()
    alert(["person"], review="b1")
    aps = sent[0][1]["aps"] if sent else {}
    check("start subscribes the card to the phone's channel instead of asking for a token",
          aps.get("input-push-channel") == "Q0gx" and "input-push-token" not in aps)
    check("the card is reachable at once: no waiting for the phone",
          db.la_activity_for(DEV, V)["activity_token"] == "channel:Q0gx")
    db.delete_la_activity(DEV, V)
    alert(["person"], review="b2")
    check("one channel per phone, reused", channels["made"] == 2)
    liveactivity.on_review_final("doorbell", "b2", now=now)
    sent.clear()
    check("ended on the channel", asyncio.run(liveactivity.sweep_once(now=now + liveactivity.GRACE)) == 1
          and sent and sent[0][0] == "channel:Q0gx" and sent[0][1]["aps"]["event"] == "end")
    db.set_config("la_broadcast", "off")
    db.delete_la_activity(DEV, V)
    sent.clear()
    alert(["person"], review="b3")
    check("la_broadcast=off goes back to tokens", sent and "input-push-token" in sent[0][1]["aps"])
    db.set_config("la_broadcast", "")
    db.delete_la_activity(DEV, V)

    # --- 1.39.1: one phone's card is changed by one thing at a time
    db.delete_la_activity(DEV, V)
    db.set_config("la_broadcast", "off")
    gate = asyncio.Event()
    starts = []

    async def slow_send(token, environment, payload, priority=10):
        if payload["aps"].get("event") == "start":
            starts.append(payload)
            await gate.wait()       # APNs is slow: the second camera's alert lands meanwhile
        return (True, "ok")

    async def two_cameras():
        liveactivity.apns.send_liveactivity = slow_send
        try:
            a = asyncio.create_task(liveactivity.on_person_alert([DEV], "doorbell", "Doorbell", "t", "b", "c1", ["person"]))
            b = asyncio.create_task(liveactivity.on_person_alert([DEV], "Front_Driveway", "Front Driveway", "t", "b", "c2", ["person"]))
            await asyncio.sleep(0.05)
            gate.set()
            await asyncio.gather(a, b)
        finally:
            liveactivity.apns.send_liveactivity = fake_send
    asyncio.run(two_cameras())
    check("two cameras alerting together start ONE card", len(starts) == 1
          and json.loads(db.la_activity_for(DEV, V)["state"]).get("cameras") == ["doorbell", "Front_Driveway"])

    # --- ended reports name their visit
    report(ACT, camera="doorbell")
    arrived_now = json.loads(db.la_activity_for(DEV, V)["state"])["arrived"]
    c.post("/v1/liveactivity/activity", json={"pairing_code": CODE, "device_token": DEV, "camera": "doorbell",
                                              "activity_token": "", "ended_token": "", "ended_visit": arrived_now - 600})
    check("the previous visit's card ending doesn't touch this visit", db.la_activity_for(DEV, V) is not None)
    db.set_la_activity_token(DEV, V, None, "production") if False else None
    c.post("/v1/liveactivity/activity", json={"pairing_code": CODE, "device_token": DEV, "camera": "doorbell",
                                              "activity_token": "", "ended_visit": arrived_now})
    check("this visit's card ending forgets it", db.la_activity_for(DEV, V) is None)
    alert(["person"], review="c3")
    db.set_la_activity_token(DEV, V, "channel:Q0gx", "production")
    db.touch_la_activity(DEV, V, "production", int(_t.time()) - 120, db.la_activity_for(DEV, V)["state"], "c3")
    report("")
    check("an old app's anonymous end report never wipes a channel card", db.la_activity_for(DEV, V) is not None)
    db.delete_la_activity(DEV, V)

    # --- a long visit under one review: the card is kept fresh, not left to go stale
    t1 = int(_t.time())
    alert(["person"], review="long1")
    report(ACT)
    row = db.la_activity_for(DEV, V)
    st0 = json.loads(row["state"]); st0["_pushed"] = t1 - liveactivity.REFRESH - 1
    db.la_set_state(DEV, V, json.dumps(st0))
    sent.clear()
    asyncio.run(liveactivity.sweep_once(now=t1))
    ups = [p for p in sent if p[1]["aps"]["event"] == "update"]
    check("a card about to go stale with someone still there is moved on",
          len(ups) == 1 and ups[0][1]["aps"]["stale-date"] >= t1 + liveactivity.CAP
          and json.loads(db.la_activity_for(DEV, V)["state"])["_pushed"] == t1)
    sent.clear()
    asyncio.run(liveactivity.sweep_once(now=t1 + 5))
    check("...once, not every sweep", not [p for p in sent if p[1]["aps"]["event"] == "update"])

    # One long review: no new alert for 25 minutes, the review still open. Still up, still refreshed.
    st1 = json.loads(db.la_activity_for(DEV, V)["state"]); st1["_pushed"] = t1 - liveactivity.REFRESH - 1
    db.la_set_state(DEV, V, json.dumps(st1))
    sent.clear()
    later = t1 + 25 * 60
    closed = asyncio.run(liveactivity.sweep_once(now=later))
    check("a single review open 25 min: the card isn't ended by the 20-min backstop", closed == 0
          and db.la_activity_for(DEV, V) is not None)
    check("...and it's refreshed, at priority 10", any(p[1]["aps"]["event"] == "update" and p[2] == 10 for p in sent))
    check("an hour with the review still open and no word: ended", asyncio.run(liveactivity.sweep_once(
          now=t1 + liveactivity.OPEN_CAP + 1)) == 1)
    alert(["person"], review="long1")
    report(ACT)

    # --- an end that keeps failing is given up on; a dead channel is forgotten
    liveactivity.on_review_final("doorbell", "long1", now=t1)
    reply[ACT] = (False, "500 InternalServerError")
    for i in range(liveactivity.END_GIVE_UP - 1):
        asyncio.run(liveactivity.sweep_once(now=t1 + liveactivity.GRACE + i))
    check("29 failed ends: still trying", db.la_activity_for(DEV, V) is not None)
    asyncio.run(liveactivity.sweep_once(now=t1 + liveactivity.GRACE + 40))
    check("the 30th: given up", db.la_activity_for(DEV, V) is None)
    del reply[ACT]
    db.set_config("la_channel:production:" + DEV, "QkFE")
    alert(["person"], review="ch1")
    db.set_la_activity_token(DEV, V, "channel:QkFE", "production")
    liveactivity.on_review_final("doorbell", "ch1", now=t1)
    reply["channel:QkFE"] = (False, "400 BadChannelId")
    asyncio.run(liveactivity.sweep_once(now=t1 + liveactivity.GRACE))
    del reply["channel:QkFE"]
    check("a refused channel is forgotten (next card uses a token)",
          db.get_config("la_channel:production:" + DEV, "") == "" and db.la_activity_for(DEV, V) is None)
    db.set_config("la_broadcast", "")

    # --- turning it off
    r = c.post("/v1/liveactivity/register", json={"pairing_code": CODE, "device_token": DEV, "start_token": ""})
    check("empty start token turns Live Activities off", r.status_code == 200 and db.la_start_token_for(DEV) is None)
    sent.clear()
    alert(["person"], review="rev6")
    check("no Live Activity once it's off", not sent)

    # --- notify hook: only first-stage alerts, only delivered phones
    called = []

    async def fake_on_alert(*args, who=None, zones=None):
        called.append(args + (who,) + (zones,))

    real_on_alert = liveactivity.on_person_alert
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
    called.clear()
    c.post("/v1/notify", json={**base, "review_id": "r12", "labels": ["car"], "sub_labels": ["Taylors_Jeep"]})
    check("notify passes the name along", len(called) == 1 and called[0][-2] == "Taylor's Jeep")

    # --- notify end to end: a name learned on a later review of the same camera updates the card
    liveactivity.on_person_alert = real_on_alert
    m.liveactivity.on_person_alert = real_on_alert
    c.post("/v1/liveactivity/register", json={"pairing_code": CODE, "device_token": DEV, "start_token": START})
    db.delete_la_activity(DEV, V)
    sent.clear()
    c.post("/v1/notify", json={**base, "review_id": "n1"})
    import time as _tt
    for _ in range(50):
        if sent: break
        _tt.sleep(0.02)
    report(ACT)
    sent.clear()
    c.post("/v1/notify", json={**base, "review_id": "n2", "sub_labels": ["Grandma"]})
    for _ in range(50):
        if sent: break
        _tt.sleep(0.02)
    check("through /v1/notify: the name reaches the phone", len(sent) == 1 and sent[0][0] == ACT
          and sent[0][1]["aps"]["content-state"].get("who") == "Grandma")
    liveactivity.on_person_alert = fake_on_alert
    m.liveactivity.on_person_alert = fake_on_alert

    # --- notify: finals end it even when the push itself goes nowhere (disarmed)
    r = c.post("/v1/liveactivity/register", json={"pairing_code": CODE, "device_token": DEV, "start_token": START})
    db.delete_la_activity(DEV, V)      # a fresh visit (the name test above left one open)
    db.touch_la_activity(DEV, V, "production", int(_t.time()), '{"cameras": ["doorbell"]}', "r20")
    db.set_config(f"gate:{m._canonical_code(CODE)}", '{"disarmed": true}')
    c.post("/v1/notify", json={**base, "review_id": "r21"})
    check("a person alert counts as presence even while disarmed",
          "r21" in db.la_activity_for(DEV, V)["open_reviews"])
    c.post("/v1/notify", json={**base, "review_id": "r20", "stage": "final", "silent": True})
    c.post("/v1/notify", json={**base, "review_id": "r21", "stage": "final", "silent": True})
    check("finals end it even while disarmed", db.la_activity_for(DEV, V)["ending_at"] is not None)
    db.set_config(f"gate:{m._canonical_code(CODE)}", "{}")

print(f"\n{sum(ok)}/{len(ok)} passed")
raise SystemExit(0 if all(ok) else 1)
