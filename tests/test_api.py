import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import jwt
import pytest
from conftest import BROKER, CYBER, KEY, ROOT, UNDERWRITER, token
from cryptography.hazmat.primitives.asymmetric import rsa

from coverforge.cli import contracts
from coverforge.db import tenant_tx
from coverforge.events import emit

FEED = token("erp", roles=("integration",))


def test_bad_tokens_are_refused(client):
    url = "/v1/events"
    stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    claims = {"sub": "x", "tenant": "harbour-mutual", "roles": ["integration"], "iss": "iss", "aud": "aud"}
    bad = [
        {}, token(key=stranger), token(exp=time.time() - 60), token(aud="other"), token(iss="other"), token(tenant=""),
        {"Authorization": "Bearer " + jwt.encode(claims, KEY, algorithm="RS256")},  # never expires
        {"Authorization": "Bearer " + jwt.encode(claims | {"exp": time.time() + 60}, None, algorithm="none")},
    ]
    assert [client.get(url, headers=h).status_code for h in bad] == [401] * len(bad)
    assert client.get(url, headers=FEED).status_code == 200


def test_roles(client, submit):
    submit(headers=UNDERWRITER, status=403)
    assert client.post("/v1/products", headers=BROKER, json={}).status_code == 403
    assert client.get("/v1/events", headers=BROKER).status_code == 403


def test_idempotency(submit, owner):
    a = submit(key="same-key-1")
    assert submit(key="same-key-1", status=200)["id"] == a["id"]
    submit(key="same-key-1", status=409, prior_incidents=1)
    assert owner.execute("SELECT count(*) FROM jobs").fetchone() == (1,)


def test_concurrent_duplicates_create_one_submission(client, owner):
    def post(_):
        return client.post("/v1/submissions", json={"product_id": "sme-cyber", "risk": CYBER},
                           headers=BROKER | {"Idempotency-Key": "race-key-1"})
    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(post, range(16)))
    assert {r.status_code for r in replies} <= {200, 202}
    assert len({r.json()["id"] for r in replies}) == 1
    assert owner.execute("SELECT (SELECT count(*) FROM jobs), (SELECT count(*) FROM events)").fetchone() == (1, 1)


@pytest.mark.parametrize("over", [{"sector": "mining"}, {"annual_turnover": -1}, {"annual_turnover": "9"},
                                  {"mfa_enabled": 1}, {"prior_incidents": 1.5}, {"surprise": 1}])
def test_bad_risk_data(submit, over):
    submit(status=422, **over)


def test_tenant_quota(submit, owner):
    owner.execute("UPDATE tenants SET max_open_jobs = 2")
    submit()
    submit()
    submit(status=429)


def test_feed_pages_without_gaps_or_repeats(client, submit, drain):
    for _ in range(3):
        submit()
    drain()
    seen, cursor = [], "0.0"
    while page := client.get("/v1/events", params={"cursor": cursor, "limit": 2}, headers=FEED).json():
        if not page["events"]:
            break
        seen += [e["id"] for e in page["events"]]
        cursor = page["next_cursor"]
    assert len(seen) == len(set(seen)) == 6


def test_feed_does_not_skip_a_slow_transaction(client, submit, app_pool):
    """The slow writer takes its id first and commits last. A plain 'id > last seen' reader would lose its event."""
    sid = submit()["id"]
    start = client.get("/v1/events", headers=FEED).json()["next_cursor"]
    wrote, finish = threading.Event(), threading.Event()
    event = {"action": "approve", "reason": "slow", "decided_by": "slow"}

    def slow():
        with tenant_tx(app_pool, "harbour-mutual") as c:
            emit(c, "harbour-mutual", sid, "submission.decision_requested", event)
            wrote.set()
            finish.wait(10)
    t = threading.Thread(target=slow)
    t.start()
    wrote.wait(10)
    submit()
    page = client.get("/v1/events", params={"cursor": start}, headers=FEED).json()
    finish.set()
    t.join()
    rest = client.get("/v1/events", params={"cursor": page["next_cursor"]}, headers=FEED).json()
    got = [e["type"] for e in page["events"] + rest["events"]]
    assert sorted(got) == ["submission.decision_requested", "submission.received"]


def test_notes_never_reach_the_event_feed_wholesale(client, submit, drain):
    submit(notes="Private remark about the owner. They had a breach.")
    drain()
    assert "Private remark" not in json.dumps(client.get("/v1/events", headers=FEED).json())


@pytest.mark.parametrize("name", ["openapi.json", "events.json"])
def test_contract_files_match_the_code(name):
    assert (ROOT / "contracts" / name).read_text() == contracts()[name], "run `coverforge contracts` and review the diff"


def test_health(client):
    assert client.get("/healthz").status_code == client.get("/readyz").status_code == 200
