"""Per-camera Alert Cooldown enforced at the relay (1.41.0).

Run:  PYTHONPATH=. PAIRING_CODE=APEX-TEST-0000 python3 tests/test_cooldown.py
"""
import importlib
import json
import os
import tempfile

os.environ["APEX_DATA_DIR"] = tempfile.mkdtemp(prefix="apextest_cool_")
os.environ.setdefault("PAIRING_CODE", "APEX-TEST-0000")
os.environ["APEX_SECRET_KEY"] = "testsecret"

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
importlib.reload(m)
from app import db, liveactivity  # noqa: E402

ok = []


def check(name, cond):
    ok.append(bool(cond))
    print(("PASS" if cond else "FAIL"), name)


DEV = "a" * 64
CODE = os.environ["PAIRING_CODE"]
delivered = []


async def fake_deliver(code, payload, collapse_id="", gate=None):
    tokens = [r["device_token"] if not isinstance(r, str) else r for r in db.devices_for(code)]
    sent = []
    for t in tokens:
        verdict = gate(t) if gate else (True, "")
        if os.environ.get("COOL_DEBUG"): print("gate", verdict)
        if verdict[0]: sent.append(t)
    delivered.append(sent)
    return {"devices": 1, "sent": len(sent), "failed": 0, "pruned": 0, "suppressed": 0, "errors": [],
            "delivered": sent}


async def no_la(*a, **k):
    return None

m.apns.deliver_to_pairing = fake_deliver
m.apns.is_configured = lambda: True
m.liveactivity.on_person_alert = no_la

with TestClient(m.app) as c:
    db.upsert_device(DEV, m._canonical_code(CODE), "production", "ios")
    db.set_config(f"prefs:{DEV}", json.dumps({"camera_cooldowns": {"doorbell": 60}, "default_cooldown": 0}))
    db.set_config(f"dedup_window:{m._canonical_code(CODE)}", "0")
    base = {"pairing_code": CODE, "title": "Person", "body": "x", "camera": "doorbell", "labels": ["person"]}
    c.post("/v1/notify", json={**base, "review_id": "r1"})
    check("first alert goes out", delivered[-1] == [DEV])
    c.post("/v1/notify", json={**base, "review_id": "r2"})
    check("a new review on the same camera inside 60 s is cooled down", delivered[-1] == [])
    c.post("/v1/notify", json={**base, "review_id": "r1", "stage": "final", "silent": True, "body": "final words", "ai_summary": "final words"})
    check("the first review's follow-up still goes out", delivered[-1] == [DEV])
    c.post("/v1/notify", json={**base, "review_id": "r3", "camera": "Side_Gate"})
    check("another camera (no cooldown set, default 0) is not cooled", delivered[-1] == [DEV])
    db.set_config(f"cooldown:{DEV}:doorbell", f"{0}|r1")
    c.post("/v1/notify", json={**base, "review_id": "r4"})
    check("after the cooldown, the next alert goes out", delivered[-1] == [DEV])

print(f"\n{sum(ok)}/{len(ok)} passed")
raise SystemExit(0 if all(ok) else 1)
