"""Sends N submissions for two tenants and waits until every one is settled. Usage: load.py [N] [threads]"""

import statistics
import sys
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import httpx
from devkit import headers

n, threads = int(sys.argv[1]) if len(sys.argv) > 1 else 500, int(sys.argv[2]) if len(sys.argv) > 2 else 8
WHO = [(headers("bea", "harbour-mutual", "broker"), "sme-cyber",
        {"annual_turnover": 800000, "sector": "retail", "mfa_enabled": True, "prior_incidents": 0}),
       (headers("nia", "northwind-cover", "broker"), "shop-property",
        {"sum_insured": 200000, "construction": "brick", "sprinklers": True})]
api = httpx.Client(base_url="http://127.0.0.1:8020", timeout=30)
lock, times, ids, replies = threading.Lock(), [], [], Counter()


def send(i):
    who, product, risk = WHO[i % 2]
    key = str(uuid.uuid4())
    while True:
        t = time.perf_counter()
        r = api.post("/v1/submissions", headers=who | {"Idempotency-Key": key},
                     json={"product_id": product, "risk": risk, "notes": "Steady client."})
        with lock:
            replies[r.status_code] += 1
            times.append((time.perf_counter() - t) * 1000)
        if r.status_code != 429:
            break
        time.sleep(1)
    r.raise_for_status()
    with lock:
        ids.append((who, r.json()["id"]))


start = time.perf_counter()
with ThreadPoolExecutor(threads) as pool:
    list(pool.map(send, range(n)))
sent = time.perf_counter() - start
final = Counter()
deadline = time.time() + 180
for who, sid in ids:
    while (s := api.get(f"/v1/submissions/{sid}", headers=who).json()["status"]) == "received" and time.time() < deadline:
        time.sleep(0.05)
    final[s] += 1
total = time.perf_counter() - start
q = statistics.quantiles(times, n=100)
print(f"accepted {n} in {sent:.1f}s ({n / sent:.0f}/s), submit p50 {q[49]:.0f} ms, p95 {q[94]:.0f} ms, p99 {q[98]:.0f} ms")
print(f"all settled after {total:.1f}s ({n / total:.0f}/s end to end)")
print("http replies", dict(replies), "| final status", dict(final))
