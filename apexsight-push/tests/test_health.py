"""System health watchdog. Run: PYTHONPATH=. python3 tests/test_health.py"""
import health

ok = []


def check(name, cond):
    ok.append(bool(cond))
    print(("PASS" if cond else "FAIL"), name)


w = health.HealthWatch()
cams = {"doorbell": 5.0, "Front_Driveway": 7.0, "zachs_room": 5.0}
check("all well: nothing", w.feed(0, True, cams, True) == [])
check("a camera just dropped: not yet", w.feed(60, True, {**cams, "doorbell": 0}, True) == [])
out = w.feed(60 + 300, True, {**cams, "doorbell": 0}, True)
check("5 minutes down: one push naming it", len(out) == 1 and "Doorbell camera offline" in out[0]["title"])
check("no repeat a minute later", w.feed(60 + 360, True, {**cams, "doorbell": 0}, True) == [])
out = w.feed(60 + 300 + health.AGAIN, True, {**cams, "doorbell": 0}, True)
check("still down 6 h later: a reminder", len(out) == 1 and "Still no video" in out[0]["body"])
out = w.feed(60 + 300 + health.AGAIN + 60, True, cams, True)
check("back: one all-clear with how long", len(out) == 1 and "back online" in out[0]["title"] and "h" in out[0]["body"])

w = health.HealthWatch()
w.feed(0, True, {**cams, "doorbell": 0}, True)
check("a blip that recovers inside 5 min: silence", w.feed(120, True, cams, True) == [] and not w.down)

w = health.HealthWatch()
w.feed(0, True, {"doorbell": 0, "Front_Driveway": 0, "zachs_room": 5}, True)
out = w.feed(300, True, {"doorbell": 0, "Front_Driveway": 0, "zachs_room": 5}, True)
check("two cameras down together: one message", len(out) == 1 and "2 cameras offline" in out[0]["title"]
      and "Doorbell" in out[0]["body"] and "Front Driveway" in out[0]["body"])

w = health.HealthWatch()
w.feed(0, False, None, True)
out = w.feed(180, False, None, True)
check("Frigate down 3 min: one system message, no per-camera noise",
      len(out) == 1 and out[0]["key"] == "frigate")
out = w.feed(240, True, cams, True)
check("Frigate back: all clear", len(out) == 1 and "Camera system back online" in out[0]["title"])

w = health.HealthWatch()
w.feed(0, True, cams, False)
out = w.feed(200, True, cams, False)
check("alert feed disconnected 3 min: says alerts aren't flowing", len(out) == 1 and "aren't flowing" in out[0]["title"])

w = health.HealthWatch()
w.feed(0, True, {**cams, "old_cam": 0}, True)
w.feed(100, True, cams, True)
check("a camera removed from Frigate is forgotten", "camera:old_cam" not in w.down)

# ---- live but not recording (1.43.3) ----
w = health.HealthWatch()
cams = {"Ryleighs_Rm": 5, "doorbell": 5}
check("recording fine: nothing", w.feed(0, True, cams, True, {"Ryleighs_Rm": True}) == [])
check("nothing saved for 5 min: not yet", w.feed(60, True, cams, True, {"Ryleighs_Rm": False}) == []
      and w.feed(360, True, cams, True, {"Ryleighs_Rm": False}) == [])
out = w.feed(60 + 600, True, cams, True, {"Ryleighs_Rm": False})
check("10 min live with nothing saved: one push naming the camera",
      len(out) == 1 and "Ryleighs Rm isn't recording" in out[0]["title"] and "live" in out[0]["body"])
check("no repeat a minute later", w.feed(60 + 660, True, cams, True, {"Ryleighs_Rm": False}) == [])
out = w.feed(60 + 900, True, cams, True, {"Ryleighs_Rm": True})
check("saving again: one all-clear", len(out) == 1 and "recording again" in out[0]["title"])
w = health.HealthWatch()
w.feed(0, True, {"Ryleighs_Rm": 0}, True, {"Ryleighs_Rm": False})
out = w.feed(700, True, {"Ryleighs_Rm": 0}, True, {"Ryleighs_Rm": False})
check("camera offline AND not recording: only the offline message",
      len(out) == 1 and "camera offline" in out[0]["title"])
check("a check that couldn't be made says nothing", health.HealthWatch().feed(0, True, cams, True, {}) == []
      and health.HealthWatch().feed(0, True, cams, True, None) == [])

print(f"\n{sum(ok)}/{len(ok)} passed")
raise SystemExit(0 if all(ok) else 1)
