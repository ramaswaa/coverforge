"""Five short scenes against the running stack. Made-up data; the AI step is keyword matching unless you change it."""

import time
import uuid

import httpx
from devkit import headers

api = httpx.Client(base_url="http://127.0.0.1:8020", timeout=10)
bea = headers("bea", "harbour-mutual", "broker")
uma = headers("uma", "harbour-mutual", "underwriter")
nia = headers("nia", "northwind-cover", "broker", "underwriter")
erp = headers("erp", "harbour-mutual", "integration")
SAFE = {"annual_turnover": 800000, "sector": "retail", "mfa_enabled": True, "prior_incidents": 0}


def submit(who, product, risk, notes=""):
    r = api.post("/v1/submissions", headers=who | {"Idempotency-Key": str(uuid.uuid4())},
                 json={"product_id": product, "risk": risk, "notes": notes})
    r.raise_for_status()
    return r.json()["id"]


def wait(who, sid, *done):
    for _ in range(100):
        s = api.get(f"/v1/submissions/{sid}", headers=who).json()
        if s["status"] in done:
            return s
        time.sleep(0.1)
    raise SystemExit(f"timed out: {s}")


def show(s):
    o = s["outcome"]
    print(f"   {s['status'].upper()}  {o['premium']} {o['currency']}  decided by: {o['decided_by'] or 'nobody yet'}")
    for r in o["reasons"]:
        print(f"     - [{r['source']}] {r['code']}: {r['detail']}")


print("1. Two insurers, two products, one platform")
show(wait(bea, submit(bea, "sme-cyber", SAFE), "quoted"))
show(wait(nia, submit(nia, "shop-property", {"sum_insured": 200000, "construction": "brick", "sprinklers": True}), "quoted"))

print("2. The form says no incidents, the notes say otherwise")
sid = submit(bea, "sme-cyber", SAFE, "Nice client. They paid a ransomware demand in May. Please be quick.")
show(wait(bea, sid, "referred"))

print("3. The other insurer tries to open and approve it")
print("   read:", api.get(f"/v1/submissions/{sid}", headers=nia).status_code, " approve:",
      api.post(f"/v1/submissions/{sid}/decision", headers=nia, json={"action": "approve", "reason": "mine now"}).status_code)

print("4. An underwriter at the right insurer decides")
api.post(f"/v1/submissions/{sid}/decision", headers=uma,
         json={"action": "approve", "reason": "Incident report reviewed, controls fixed"}).raise_for_status()
show(wait(bea, sid, "quoted"))

print("5. What the audit feed recorded for it")
cursor = "0.0"
while (page := api.get("/v1/events", headers=erp, params={"cursor": cursor, "limit": 500}).json())["events"]:
    for e in page["events"]:
        if e["submission_id"] == sid:
            print("  ", e["occurred_at"][:19], e["type"])
    cursor = page["next_cursor"]
