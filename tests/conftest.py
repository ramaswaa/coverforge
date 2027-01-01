import os
import time
from pathlib import Path

import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from coverforge.api import create_app
from coverforge.assessor import Assessment, SimulatedAssessor
from coverforge.cli import seed
from coverforge.db import make_pool, migrate
from coverforge.settings import Settings
from coverforge.worker import Worker

ROOT = Path(__file__).resolve().parents[1]
ADMIN = os.environ.get("COVERFORGE_TEST_ADMIN_DSN", "postgresql://postgres:owner-dev@127.0.0.1:5544/postgres")
DB = "coverforge_test"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CYBER = {"annual_turnover": 800000, "sector": "retail", "mfa_enabled": True, "prior_incidents": 0}
SHOP = {"sum_insured": 200000, "construction": "brick", "sprinklers": True}


def dsn(user: str, password: str) -> str:
    return psycopg.conninfo.make_conninfo(ADMIN, dbname=DB, user=user, password=password)


@pytest.fixture(scope="session")
def database():
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        c.execute(f"CREATE DATABASE {DB}")
    owner = psycopg.conninfo.make_conninfo(ADMIN, dbname=DB)
    # These are the docker-compose dev passwords, because roles are shared by every database on the server.
    migrate(owner, "app-dev", "worker-dev", ROOT / "db" / "001_schema.sql")
    return owner


@pytest.fixture
def owner(database):
    """Superuser connection: bypasses row-level security, for setup and for checking the truth."""
    with psycopg.connect(database, autocommit=True) as c:
        c.execute("TRUNCATE tenants, products, submissions, events, jobs, checkpoints, checkpoint_blobs, checkpoint_writes")
        seed(database, dsn("coverforge_app", "app-dev"), ROOT / "products")
        yield c


@pytest.fixture
def app_pool(owner):
    pool = make_pool(dsn("coverforge_app", "app-dev"))
    yield pool
    pool.close()


@pytest.fixture
def worker_pool(owner):
    pool = make_pool(dsn("coverforge_worker", "worker-dev"))
    yield pool
    pool.close()


@pytest.fixture
def client(app_pool):
    public = KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return TestClient(create_app(Settings("", "", public, "iss", "aud", "simulated", ""), app_pool))


def token(sub="bea", tenant="harbour-mutual", roles=("broker",), key=KEY, **claims):
    body = {"sub": sub, "tenant": tenant, "roles": list(roles), "iss": "iss", "aud": "aud", "exp": time.time() + 300}
    return {"Authorization": "Bearer " + jwt.encode(body | claims, key, algorithm="RS256")}


BROKER = token()
UNDERWRITER = token("uma", roles=("underwriter",))
OTHER = token("nia", tenant="northwind-cover", roles=("broker", "underwriter", "integration", "product_admin"))


class Counting:
    """Wraps an assessor and counts calls. `script` replaces the answer: an Assessment or an exception."""

    name = "test"

    def __init__(self, script=None):
        self.calls, self.script = 0, script

    def assess(self, notes, signals):
        self.calls += 1
        if isinstance(self.script, Exception):
            raise self.script
        return self.script if isinstance(self.script, Assessment) else SimulatedAssessor().assess(notes, signals)


@pytest.fixture
def worker(worker_pool):
    return Worker(worker_pool, Counting())


@pytest.fixture
def submit(client):
    n = iter(range(10_000))

    def go(risk=None, notes="", headers=BROKER, product="sme-cyber", key=None, status=202, **over):
        body = {"product_id": product, "risk": (risk or CYBER) | over, "notes": notes}
        r = client.post("/v1/submissions", json=body, headers=headers | {"Idempotency-Key": key or f"test-key-{next(n)}"})
        assert r.status_code == status, r.text
        return r.json()
    return go


@pytest.fixture
def drain(worker):
    def go():
        while worker.run_once():
            pass
    return go


@pytest.fixture
def status(client):
    return lambda sid, headers=BROKER: client.get(f"/v1/submissions/{sid}", headers=headers).json()
