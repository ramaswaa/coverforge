import psycopg
import pytest
from conftest import OTHER, SHOP

from coverforge.db import tenant_session, tenant_tx

TENANT_TABLES = ["products", "submissions", "events", "jobs"]
CHECKPOINTS = ["checkpoints", "checkpoint_blobs", "checkpoint_writes"]


def count(conn, table):
    return conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


@pytest.fixture
def referred(submit, drain):
    sid = submit(notes="They had ransomware last year.")["id"]
    drain()
    return sid


def test_other_tenant_cannot_read_or_decide(client, referred):
    assert client.get(f"/v1/submissions/{referred}", headers=OTHER).status_code == 404
    r = client.post(f"/v1/submissions/{referred}/decision", headers=OTHER, json={"action": "approve", "reason": "fine by me"})
    assert r.status_code == 404
    assert client.get("/v1/events", headers=OTHER).json()["events"] == []


def test_other_tenant_cannot_use_the_product(submit):
    submit(headers=OTHER, status=404)


def test_raw_sql_sees_only_its_tenant(app_pool, worker_pool, referred):
    for table in TENANT_TABLES:
        with tenant_tx(app_pool, "harbour-mutual") as c:
            assert count(c, table) > 0
        with tenant_tx(app_pool, "northwind-cover") as c:
            assert count(c, f"{table} WHERE tenant_id <> 'northwind-cover'") == 0
    for table in CHECKPOINTS:
        with tenant_session(worker_pool, "harbour-mutual") as c:
            assert count(c, table) > 0
        with tenant_session(worker_pool, "northwind-cover") as c:
            assert count(c, table) == 0


def test_no_tenant_means_no_rows(app_pool, worker_pool, referred):
    with app_pool.connection() as c:
        assert [count(c, t) for t in ["tenants", *TENANT_TABLES]] == [0] * 5
    with worker_pool.connection() as c:
        assert [count(c, t) for t in ["submissions", "events", "products", *CHECKPOINTS]] == [0] * 6


def test_session_tenant_does_not_leak_to_the_next_user_of_a_connection(worker_pool, referred):
    with tenant_session(worker_pool, "harbour-mutual") as c:
        pid = c.info.backend_pid
        assert count(c, "submissions") == 1
    for _ in range(20):
        with worker_pool.connection() as c:
            if c.info.backend_pid == pid:
                assert count(c, "submissions") == 0
                return
    pytest.fail("never got the same connection back")


def test_cannot_write_into_another_tenant(app_pool, referred):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(app_pool, "northwind-cover") as c:
        c.execute("INSERT INTO events (tenant_id, submission_id, type, payload) VALUES ('harbour-mutual', %s, 'x', '{}')",
                  (referred,))


@pytest.mark.parametrize("stmt", ["UPDATE events SET type = 'x'", "DELETE FROM events", "UPDATE products SET version = 9",
                                  "UPDATE submissions SET outcome = '{}'", "UPDATE submissions SET submitted_by = 'x'"])
def test_api_role_cannot_rewrite_history(app_pool, referred, stmt):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(app_pool, "harbour-mutual") as c:
        c.execute(stmt)


def test_every_table_with_tenant_data_is_protected(owner):
    """Fails when someone adds a table and forgets row-level security."""
    bare = owner.execute("SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' "
                         "AND NOT relrowsecurity").fetchall()
    assert bare == [("checkpoint_migrations",)]


def test_tenants_with_different_products_run_side_by_side(submit, drain, status):
    a = submit()["id"]
    b = submit(SHOP, headers=OTHER, product="shop-property")["id"]
    drain()
    assert (status(a)["outcome"]["premium"], status(a)["outcome"]["currency"]) == ("841.50", "EUR")
    assert (status(b, OTHER)["outcome"]["premium"], status(b, OTHER)["outcome"]["currency"]) == ("320.00", "GBP")
