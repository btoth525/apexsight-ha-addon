"""An alert's picture is never from before the alert (1.44.2).

2026-12-22 18:17, Front Driveway, after dark: the push showed a 16:50 DAYLIGHT picture of the Amazon
van. Frigate's tracker had hopped from the departing van to a parked car, so the review was tied to an
88-minute-old track, and `/api/events/{id}/snapshot.jpg` is the best frame of a track's whole life.

Run:  PYTHONPATH=. python3 tests/test_picture_time.py
"""
import os

os.environ.setdefault("PAIRING_CODE", "APEX-TEST-0000")
os.environ["FRIGATE_BASE_URL"] = "https://frigate.example"
os.environ["FRIGATE_API_URL"] = "http://frigate.lan:5000"
os.environ["AI_DESCRIPTIONS"] = "true"
import bridge  # noqa: E402
import smart_alerts  # noqa: E402
from app import render  # noqa: E402

ok = []


def check(name, cond):
    ok.append(bool(cond))
    print(("PASS" if cond else "FAIL"), name)


OLD, CAR = "1797979721.154863-0szmr6", "1797985035.770331-e9utff"
RID, START, END = "1797985034.700657-jzggfc", 1797985034.700657, 1797985047.0
taken = {OLD: 1797979806.294054}     # 16:50:06, daylight
reads = []


def frame_time(det):
    reads.append(det)
    return taken.get(det)


bridge._event_frame_time = frame_time
bridge._review_ai_story = lambda review_id, wait_s=25.0: None
pinned = {"at": None}
bridge._pinned_frame_time = lambda sft, camera, s, e: pinned["at"]


def review(dets, end=None, thumb=START + 0.1):
    return {"id": RID, "camera": "Front_Driveway", "severity": "alert", "start_time": START, "end_time": end,
            "data": {"detections": dets, "objects": ["car"], "sub_labels": [], "zones": ["street"],
                     "thumb_time": thumb}}


def rendered(p):
    """What the relay sends: the renderer's own URL, else the bridge's (main.py)."""
    r = render.render({**p, "frigate_base_url": p["frigate_base_url"]}, {}, p["stage"])
    return (r["snapshot_url"] or p["snapshot_url"], r["thumbnail_url"] or p["thumbnail_url"])


for z in (OLD, CAR):
    bridge._note_event_zones({"id": z, "entered_zones": ["street"], "current_zones": ["street"]})

p = bridge._build_alert(review([OLD]))
urls = rendered(p)
check("18:17 alert: no picture from the 88-minute-old track", all(OLD not in u for u in urls))
check("...the camera's current frame instead, both slots", all("/api/Front_Driveway/latest.jpg" in u for u in urls))
check("...with an address of its own, so the phone can't reuse another alert's", f"t={int(START)}" in urls[0])
check("...the panel isn't pointed at the old track either", "detection_id" not in p)
check("a description of the old track can't replace the alert", OLD not in bridge._pending)

p = bridge._build_alert(review([OLD], end=END), final=True)
check("final, no recorded frame: the review's own GIF, never the old picture",
      "/start/1797985034/" in p["snapshot_url"] and p["thumbnail_url"] == p["snapshot_url"])
pinned["at"] = START
p = bridge._build_alert(review([OLD], end=END), final=True)
check("final with a recorded frame: that frame", f"/recordings/{START}/snapshot.jpg" in p["thumbnail_url"])
pinned["at"] = None

reads.clear()
p = bridge._build_alert(review([CAR]))
check("ordinary new object: its own picture, as before", CAR in p["snapshot_url"] and p["detection_id"] == CAR)
check("...and no extra read holding up the first alert", reads == [])
check("...and its description still follows", CAR in bridge._pending)

taken[OLD] = START - 2
p = bridge._build_alert(review([OLD]))
check("old track whose picture IS from now (a truck pulling out): kept", OLD in p["snapshot_url"])
taken.pop(OLD)
p = bridge._build_alert(review([OLD]))
check("old track that can't be read: current frame", "latest.jpg" in p["snapshot_url"])

# --- smart alerts -------------------------------------------------------------------------------
events, frames = {}, {}
smart = smart_alerts.SmartAlerts(
    smart_alerts.Options.from_env({}), post=lambda payload: None,
    frigate_json=lambda path: events.get(path), frigate_bytes=lambda path: frames.get(path),
    store_get=lambda k, d=None: d, store_set=lambda k, v: None,
    public_base="https://frigate.example", pairing_code="APEX-TEST-0000", log=lambda *a: None)
LEFT = START
events[f"/api/events/{OLD}"] = {"data": {"snapshot_frame_time": 1797979806.0}}
a, b = smart._pictures("Front_Driveway", OLD, LEFT, LEFT)
check("truck parked since daylight leaves at night, no recording: current frame", "latest.jpg" in a and a == b)
frames[f"/api/Front_Driveway/recordings/{LEFT}/snapshot.jpg?height=720"] = b"\xff\xd8jpeg"
a, b = smart._pictures("Front_Driveway", OLD, LEFT, LEFT)
check("...with a recording: the moment it left", f"/recordings/{LEFT}/snapshot.jpg" in a)
events[f"/api/events/{OLD}"] = {"data": {"snapshot_frame_time": LEFT - 5}}
check("...picture taken as it left: its own crop", OLD in smart._pictures("Front_Driveway", OLD, LEFT, LEFT)[0])
check("new arrival: its own crop", CAR in smart._pictures("Front_Driveway", CAR, LEFT, LEFT)[0])
check("someone lingering 5 min keeps their best picture",
      CAR in smart._pictures("doorbell", CAR, START, START + 300)[0])

print(f"\n{sum(ok)}/{len(ok)} passed")
raise SystemExit(0 if all(ok) else 1)
