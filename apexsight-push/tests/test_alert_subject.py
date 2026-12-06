"""The alert's picture and description come from the object that MADE it an alert (1.44.1).

2026-12-06 13:55, doorbell: the review opened on the Amazon driver crossing the far sidewalk (no
zone, a plain detection) and became an ALERT 44 s later when he reached the porch (side_walk). The
instant push's picture, and the description follow-up's GIF and sentence, all came from the
far-sidewalk track: "someone across the street with a package", labelled Front Door. The final push
had the drop-off, but a description landing after it would also have swapped the old GIF back in
over Frigate's review story.

Run:  PYTHONPATH=. python3 tests/test_alert_subject.py
"""
import os

os.environ.setdefault("PAIRING_CODE", "APEX-TEST-0000")
os.environ["FRIGATE_BASE_URL"] = "https://frigate.example"
os.environ["FRIGATE_API_URL"] = ""
os.environ["AI_DESCRIPTIONS"] = "true"
import bridge  # noqa: E402

ok = []


def check(name, cond):
    ok.append(bool(cond))
    print(("PASS" if cond else "FAIL"), name)


FAR, FAR2 = "1796586910.117553-livgvs", "1796586926.478611-omabp2"     # across the street, no zone
DRIVER, BOX = "1796586954.516208-vco13h", "1796586954.692446-4zjhj0"    # at the porch, side_walk
REVIEW = "1796586910.350195-iy7xyv"


def review(dets, thumb):
    return {"id": REVIEW, "camera": "doorbell", "severity": "alert",
            "start_time": 1796586905.35, "end_time": None,
            "data": {"detections": dets, "objects": ["person", "package"], "sub_labels": [],
                     "zones": ["side_walk"], "thumb_time": thumb}}


def event(eid, entered, current=()):
    bridge._note_event_zones({"id": eid, "entered_zones": list(entered), "current_zones": list(current)})


# --- the 13:55 review as it escalated: the far-sidewalk tracks own the thumbnail moment ---------
bridge._event_zones.clear(); bridge._pending.clear()
event(FAR, []); event(FAR2, []); event(DRIVER, ["side_walk"], ["side_walk"])
r = review([FAR, FAR2, DRIVER], thumb=1796586910.74)
check("before the fix the thumbnail moment picks the far-sidewalk walker",
      bridge._primary_detection(r["data"]) == FAR)
p = bridge._build_alert(r)
check("instant alert pictures the person AT the door", p["detection_id"] == DRIVER and DRIVER in p["snapshot_url"])
check("...not the walker across the street", FAR not in p["snapshot_url"] and FAR not in p["thumbnail_url"])
check("description is keyed only on the porch object", DRIVER in bridge._pending
      and FAR not in bridge._pending and FAR2 not in bridge._pending)

# --- zone update for the escalating object not seen yet: prefer the unknown over known-outside --
bridge._event_zones.clear(); bridge._pending.clear()
event(FAR, []); event(FAR2, [])
r = review([FAR, FAR2, DRIVER], thumb=1796586910.74)
check("escalating object's zone not seen yet: still not the far walker",
      bridge._build_alert(r)["detection_id"] == DRIVER)

# --- unchanged behaviour where zones don't apply ---------------------------------------------
bridge._event_zones.clear()
nz = {"detections": [FAR, DRIVER], "zones": [], "thumb_time": 1796586910.74}
check("camera without zones: same choice as before", bridge._primary_detection(nz, bridge._alert_detections(nz)) == FAR)
event(FAR, []); event(DRIVER, [])
d = {"detections": [FAR, DRIVER], "zones": ["side_walk"], "thumb_time": 1796586910.74}
check("nobody known in the zone: every detection, as before", bridge._alert_detections(d) == [FAR, DRIVER])
check("no detections: None", bridge._primary_detection({"detections": []}, []) is None)

# --- description follow-up never undoes the final -------------------------------------------
posted = []
bridge._post_to_relay = lambda payload, stage, attempts=3: posted.append((stage, dict(payload))) or True
bridge._notified.clear(); bridge._review_media.clear()
base = {"review_id": REVIEW, "snapshot_url": "OLD.gif", "thumbnail_url": "OLD.jpg", "title": "Person"}

bridge._notified[REVIEW] = {"alert": 1.0}
bridge._review_media[REVIEW] = {"snapshot_url": "ALERT.jpg", "thumbnail_url": "ALERT.jpg", "story": False, "_t": 9e18}
bridge._forward_description(dict(base), REVIEW)
check("description before the final keeps its own animated clip", posted[-1][1]["snapshot_url"] == "OLD.gif")

bridge._notified[REVIEW] = {"alert": 1.0, "final": 2.0}
bridge._review_media[REVIEW] = {"snapshot_url": "FINAL.gif", "thumbnail_url": "FINAL.jpg", "story": False, "_t": 9e18}
n = len(posted)
bridge._forward_description(dict(base), REVIEW)
check("description after a story-less final keeps the final's GIF",
      len(posted) == n + 1 and posted[-1][1]["snapshot_url"] == "FINAL.gif" and posted[-1][1]["thumbnail_url"] == "FINAL.jpg")

bridge._review_media[REVIEW]["story"] = True
n = len(posted)
bridge._forward_description(dict(base), REVIEW)
check("description after the final's AI story is not sent (would overwrite it)", len(posted) == n)

print(f"\n{sum(ok)}/{len(ok)} passed")
raise SystemExit(0 if all(ok) else 1)
