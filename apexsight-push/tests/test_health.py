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

# ---- baby monitor sound (1.44.0) ----
w = health.HealthWatch()
check("sound fine: nothing", w.feed(0, True, cams, True, None, {"owlet": True}) == [])
check("sound just went missing: not yet", w.feed(60, True, cams, True, None, {"owlet": False}) == []
      and w.feed(200, True, cams, True, None, {"owlet": False}) == [])
out = w.feed(60 + health.SOUND_AFTER, True, cams, True, None, {"owlet": False})
check("3 min with picture but no sound: one push", len(out) == 1 and out[0]["title"] == "⚠️ Baby monitor has no sound"
      and "would not hear" in out[0]["body"])
check("no repeat a minute later", w.feed(60 + health.SOUND_AFTER + 60, True, cams, True, None, {"owlet": False}) == [])
check("the bridge not answering changes nothing (no all-clear, no alarm)",
      w.feed(400, True, cams, True, None, None) == [] and "sound:owlet" in w.down)
out = w.feed(500, True, cams, True, None, {"owlet": True})
check("sound back: one all-clear", len(out) == 1 and "sound is back" in out[0]["title"])
w = health.HealthWatch()
w.feed(0, True, cams, True, None, {"owlet": False})
check("a talk-back pause that ends inside 3 min: silence", w.feed(120, True, cams, True, None, {"owlet": True}) == []
      and not w.down)
w = health.HealthWatch()
w.feed(0, True, cams, True, None, {"owlet": False})
check("picture gone (camera dropped from the report): forgotten, the camera alert covers it",
      w.feed(60, True, cams, True, None, {}) == [] and "sound:owlet" not in w.down)

import os, sys, types
os.environ.setdefault("RELAY_URL", "http://x"); os.environ.setdefault("PAIRING_CODE", "TEST")
try:
    import bridge
    good = {"cameras": {"owlet": {"video": {"alive": True}, "audio": {"pump_running": True, "camera_sound": True,
                                                                    "silence_for": 0, "readers": 1}}}}
    check("report: healthy -> sound ok", bridge.monitor_sound_states(good) == {"owlet": True})
    def variant(**audio):
        r = {"cameras": {"owlet": {"video": {"alive": True}, "audio": dict(good["cameras"]["owlet"]["audio"], **audio)}}}
        return bridge.monitor_sound_states(r)
    check("report: short fill (talk-back) is fine", variant(camera_sound=False, silence_for=40) == {"owlet": True})
    check("report: 2 min of filled silence is not", variant(camera_sound=False, silence_for=130) == {"owlet": False})
    check("report: pump down is not", variant(pump_running=False) == {"owlet": False})
    check("report: two readers is not", variant(readers=2) == {"owlet": False})
    nopic = {"cameras": {"owlet": {"video": {"alive": False}, "audio": {"pump_running": False}}}}
    check("report: no picture -> not judged", bridge.monitor_sound_states(nopic) == {})
    check("report: empty/garbage -> nothing", bridge.monitor_sound_states({}) == {} and bridge.monitor_sound_states(None) == {})
except ImportError as exc:
    print("SKIP bridge import:", exc)

print(f"\n{sum(ok)}/{len(ok)} passed")
raise SystemExit(0 if all(ok) else 1)
