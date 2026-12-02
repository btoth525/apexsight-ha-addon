"""Per-phone keys (1.43.0). Run: PYTHONPATH=. PAIRING_CODE=APEX-TEST-0000 python3 tests/test_device_keys.py"""
import importlib
import os
import tempfile

os.environ["APEX_DATA_DIR"] = tempfile.mkdtemp(prefix="apextest_keys_")
os.environ.setdefault("PAIRING_CODE", "APEX-TEST-0000")
os.environ["APEX_SECRET_KEY"] = "testsecret"
os.environ.pop("REQUIRE_DEVICE_KEY", None)

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
importlib.reload(m)
from app import db  # noqa: E402

ok = []


def check(name, cond):
    ok.append(bool(cond))
    print(("PASS" if cond else "FAIL"), name)


CODE = os.environ["PAIRING_CODE"]
A, B, NEW = "a" * 64, "b" * 64, "c" * 64
# TestClient is a loopback peer; a forwarding header makes it an outside caller, as through the tunnel.
OUT = {"x-forwarded-for": "203.0.113.9"}
gate = {"pairing_code": CODE, "disarmed": False, "snoozed_until": 0}


def as_bridge(call):
    """Run a call as the same-machine bridge (the test client's peer isn't a real loopback socket)."""
    real = m._is_inhouse_bridge
    m._is_inhouse_bridge = lambda request: True
    try:
        return call()
    finally:
        m._is_inhouse_bridge = real


with TestClient(m.app) as c:
    reg = lambda tok, **h: c.post("/v1/register", json={"device_token": tok, "pairing_code": CODE, "environment": "production"}, headers={**OUT, **h})
    enroll = lambda tok, **h: c.post("/v1/device/enroll", json={"pairing_code": CODE, "device_token": tok}, headers={**OUT, **h})

    # --- keys optional (the default): everything works as before, keys are issued, keyless calls counted
    check("register works without a key", reg(A).status_code == 200)
    check("enroll refuses a wrong pairing code", c.post("/v1/device/enroll", json={"pairing_code": "NOPE-0000", "device_token": A}, headers=OUT).status_code == 403)
    check("enroll refuses an unknown phone", enroll(NEW).status_code == 404)
    r = enroll(A)
    key_a = r.json().get("device_key", "")
    check("a registered phone gets its own key", r.status_code == 200 and len(key_a) == 64)
    check("only the hash is stored", db.key_hash_for(A) not in ("", None, key_a))
    check("a second enroll without the key is refused (can't take a phone's key over)", enroll(A).status_code == 409)
    r = enroll(A, **{"x-device-key": key_a})
    key_a2 = r.json().get("device_key", "")
    check("presenting the key rotates it", r.status_code == 200 and key_a2 and key_a2 != key_a)
    check("the old key is dead", db.device_for_key(m._key_hash(key_a)) is None and db.device_for_key(m._key_hash(key_a2)) == A)
    check("calls without a key still work, and are counted", c.post("/v1/gate", json=gate, headers=OUT).status_code == 200
          and m._keyless_calls.get("/v1/gate", [0])[0] == 1)
    n = m._keyless_calls["/v1/gate"][0]
    c.post("/v1/gate", json=gate, headers={**OUT, "x-device-key": key_a2})
    check("calls with a key are not counted as keyless", m._keyless_calls["/v1/gate"][0] == n)
    check("the in-house bridge (loopback, no forwarding header) is never counted",
          as_bridge(lambda: c.post("/v1/gate", json=gate).status_code) == 200 and m._keyless_calls["/v1/gate"][0] == n)

    # --- a phone whose push token changes keeps its key and its place
    r = reg(B, **{"x-device-key": key_a2})
    check("push token changed: the key follows the phone", r.status_code == 200 and db.device_for_key(m._key_hash(key_a2)) == B
          and db.device_known(A) is None)

# --- keys required
os.environ["REQUIRE_DEVICE_KEY"] = "true"
importlib.reload(m)
with TestClient(m.app) as c:
    reg = lambda tok, **h: c.post("/v1/register", json={"device_token": tok, "pairing_code": CODE, "environment": "production", "device_name": "New phone"}, headers={**OUT, **h})
    check("required: the pairing code alone opens nothing", c.post("/v1/gate", json=gate, headers=OUT).status_code == 401
          and c.get("/v1/mode", params={"pairing_code": CODE}, headers=OUT).status_code == 401
          and c.post("/v1/deterrent", json={"pairing_code": CODE, "action": "siren"}, headers=OUT).status_code == 401)
    check("required: a bad key opens nothing", c.post("/v1/gate", json=gate, headers={**OUT, "x-device-key": "f" * 64}).status_code == 401)
    check("required: the phone's own key works", c.post("/v1/gate", json=gate, headers={**OUT, "x-device-key": key_a2}).status_code == 200)
    check("required: the bridge on the same machine still works",
          as_bridge(lambda: c.post("/v1/gate", json=gate).status_code) == 200)
    r = reg(NEW)
    check("required: a new phone registers but waits for approval", r.status_code == 200 and r.json().get("approved") is False)
    check("...gets no alerts meanwhile", NEW not in [d["device_token"] for d in db.devices_for(m._canonical_code(CODE))])
    check("...and no key", c.post("/v1/device/enroll", json={"pairing_code": CODE, "device_token": NEW}, headers=OUT).status_code == 403)
    db.set_device_approved(NEW, True)
    r = c.post("/v1/device/enroll", json={"pairing_code": CODE, "device_token": NEW}, headers=OUT)
    check("approved: it gets its key and its alerts", r.status_code == 200 and len(r.json()["device_key"]) == 64
          and NEW in [d["device_token"] for d in db.devices_for(m._canonical_code(CODE))])
    db.delete_device(B)
    check("a removed phone's key stops working at once", c.post("/v1/gate", json=gate, headers={**OUT, "x-device-key": key_a2}).status_code == 401)
    check("an existing phone re-registering stays approved", reg(NEW).json().get("approved") is True)

os.environ.pop("REQUIRE_DEVICE_KEY", None)
print(f"\n{sum(ok)}/{len(ok)} passed")
raise SystemExit(0 if all(ok) else 1)
