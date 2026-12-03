"""System health watchdog (1.42.0): tells the phones when the camera system itself stops working.

A security system that breaks goes quiet, which looks exactly like a calm day. The bridge feeds this a
snapshot every minute (is Frigate answering, each camera's frame rate, is the alert feed connected) and
it decides what is worth a push:

* something has been down for `after` seconds (cameras 5 min, Frigate or the alert feed 3 min): ONE push,
  cameras that went down together in one message;
* still down `again` seconds later (6 h): a reminder;
* back up: one "back online" push saying how long it was out.

Pure logic (no network, no clock of its own) so tests/test_health.py can pin it.
"""
from typing import Optional

CAMERA_AFTER = 300
RECORD_AFTER = 600      # live but saving no recordings (1.43.3)
SYSTEM_AFTER = 180
SOUND_AFTER = 180       # baby monitor: picture up, the camera's own sound missing (1.44.0)
AGAIN = 6 * 3600


def _name(camera: str) -> str:
    return camera.replace("_", " ").title()


def _minutes(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    return f"{minutes} min" if minutes < 90 else f"{round(minutes / 60)} h"


class HealthWatch:
    def __init__(self) -> None:
        # key -> {"since": first seen down, "told": last push time or None}
        self.down: dict = {}

    def feed(self, now: float, frigate_ok: bool, cameras: Optional[dict], feed_ok: bool,
             recording: Optional[dict] = None, monitor_sound: Optional[dict] = None) -> list:
        """One snapshot. `cameras` maps name -> frames per second (None when Frigate didn't answer).
        `recording` maps an always-recording camera -> whether a recording was saved in the last few
        minutes. Returns the pushes to send: dicts with `key`, `title`, `body`."""
        states = {"frigate": frigate_ok, "feed": feed_ok}
        # The baby monitor's sound, from the Owlet bridge's own health report: name -> True (the
        # camera's sound is arriving) / False (the picture is up but the sound is not). A monitor
        # nobody can hear looks exactly like a quiet night, so it gets its own message. None when
        # the bridge didn't answer: that says nothing (its picture going away is the camera alert).
        if monitor_sound is not None:
            for name, sound_ok in monitor_sound.items():
                states[f"sound:{name}"] = bool(sound_ok)
            for key in [k for k in self.down if k.startswith("sound:") and k not in states]:
                del self.down[key]
        # A camera can only be judged while Frigate answers; if Frigate is down, that is the message.
        if frigate_ok and cameras is not None:
            for name, fps in cameras.items():
                states[f"camera:{name}"] = (fps or 0) > 0
            # A camera that is live but saving nothing: on 2026-12-02 a child's room recorded nothing
            # for 26 minutes after a restart while its picture and detection looked healthy. Judged
            # only while the camera itself is up (an offline camera is the other message).
            for name, saved in (recording or {}).items():
                if states.get(f"camera:{name}"):
                    states[f"rec:{name}"] = bool(saved)
            # A camera removed from Frigate is no longer down.
            for key in [k for k in self.down if k.startswith(("camera:", "rec:")) and k not in states]:
                del self.down[key]

        out = []
        newly, reminders = [], []
        for key, ok in states.items():
            entry = self.down.get(key)
            if ok:
                if entry is not None:
                    if entry["told"] is not None:
                        out.append(self._recovered(key, now - entry["since"]))
                    del self.down[key]
                continue
            if entry is None:
                entry = self.down[key] = {"since": now, "told": None}
            after = (CAMERA_AFTER if key.startswith("camera:") else RECORD_AFTER if key.startswith("rec:")
                     else SOUND_AFTER if key.startswith("sound:") else SYSTEM_AFTER)
            if entry["told"] is None and now - entry["since"] >= after:
                entry["told"] = now
                newly.append(key)
            elif entry["told"] is not None and now - entry["told"] >= AGAIN:
                entry["told"] = now
                reminders.append(key)

        for group, still in ((newly, False), (reminders, True)):
            cameras_down = sorted(k.split(":", 1)[1] for k in group if k.startswith("camera:"))
            if cameras_down:
                out.append(self._cameras(cameras_down, still, now))
            for key in sorted(k for k in group if k.startswith("rec:")):
                name = key.split(":", 1)[1]
                out.append({"key": key, "title": f"⚠️ {_name(name)} isn't recording",
                            "body": f"The camera is live but {'still ' if still else ''}nothing has been saved for "
                                    f"{_minutes(now - self.down[key]['since'])}. Restarting Frigate usually fixes it."})
            for key in sorted(k for k in group if k.startswith("sound:")):
                out.append({"key": key, "title": "⚠️ Baby monitor has no sound",
                            "body": f"The picture is live but the camera's sound has {'still ' if still else ''}been "
                                    f"missing for {_minutes(now - self.down[key]['since'])}. "
                                    "You would not hear the room. Open the monitor and check."})
            if "frigate" in group:
                out.append({"key": "frigate", "title": "⚠️ Camera system not responding",
                            "body": ("Still down" if still else "Frigate has stopped answering")
                            + f" ({_minutes(now - self.down['frigate']['since'])}). "
                            "No recording checks or alerts until it's back."})
            if "feed" in group:
                out.append({"key": "feed", "title": "⚠️ Alerts aren't flowing",
                            "body": ("Still disconnected" if still else "The alert feed from the cameras is disconnected")
                            + f" ({_minutes(now - self.down['feed']['since'])}). "
                            "You won't get alerts until it reconnects."})
        return out

    def _cameras(self, names: list, still: bool, now: float) -> dict:
        longest = max(now - self.down[f"camera:{n}"]["since"] for n in names)
        if len(names) == 1:
            title = f"⚠️ {_name(names[0])} camera offline"
            body = f"{'Still no' if still else 'No'} video for {_minutes(longest)}. It isn't recording or alerting."
        else:
            title = f"⚠️ {len(names)} cameras offline"
            body = (", ".join(_name(n) for n in names[:6]) + (" and more" if len(names) > 6 else "")
                    + f": {'still no' if still else 'no'} video for {_minutes(longest)}.")
        return {"key": "cameras:" + ",".join(names), "title": title, "body": body}

    def _recovered(self, key: str, seconds: float) -> dict:
        if key.startswith("rec:"):
            return {"key": f"ok:{key}", "title": f"✅ {_name(key.split(':', 1)[1])} is recording again",
                    "body": f"Nothing was saved for {_minutes(seconds)}."}
        if key.startswith("sound:"):
            return {"key": f"ok:{key}", "title": "✅ Baby monitor sound is back",
                    "body": f"It was missing for {_minutes(seconds)}."}
        if key.startswith("camera:"):
            what = f"{_name(key.split(':', 1)[1])} camera"
        else:
            what = "Camera system" if key == "frigate" else "Alert feed"
        return {"key": f"ok:{key}", "title": f"✅ {what} back online", "body": f"It was out for {_minutes(seconds)}."}
