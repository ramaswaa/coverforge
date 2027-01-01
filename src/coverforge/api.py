import hashlib
import json
from typing import Annotated, Any, Literal
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict, Field

from .auth import AuthError, Principal, verify
from .db import tenant_tx
from .events import Reason, emit
from .product import ProductDefinition
from .settings import Settings
from .telemetry import current_traceparent, tracer


class SubmissionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: str
    risk: dict[str, Any]
    notes: str = Field(default="", max_length=20_000)


class Outcome(BaseModel):
    premium: str
    currency: str
    reasons: list[Reason]
    breakdown: list[dict[str, str]]
    assessor: str | None
    decided_by: str | None


class SubmissionOut(BaseModel):
    id: UUID
    product_id: str
    product_version: int
    status: Literal["received", "referred", "deciding", "quoted", "declined", "failed"]
    outcome: Outcome | None


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["approve", "decline"]
    reason: str = Field(min_length=5, max_length=2000)


class ProductOut(BaseModel):
    product_id: str
    version: int


class EventOut(BaseModel):
    id: int
    submission_id: UUID
    type: str
    payload: dict[str, Any]
    occurred_at: str


class EventPage(BaseModel):
    events: list[EventOut]
    next_cursor: str


def publish_product(conn: psycopg.Connection, tenant: str, product: ProductDefinition, by: str) -> int:
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))", (f"{tenant}:{product.product_id}",))
    return conn.execute(
        "INSERT INTO products (tenant_id, product_id, version, definition, published_by) "
        "SELECT %(t)s, %(p)s, coalesce(max(version), 0) + 1, %(d)s, %(by)s FROM products WHERE product_id = %(p)s "
        "RETURNING version",
        {"t": tenant, "p": product.product_id, "d": Jsonb(product.model_dump(mode="json")), "by": by},
    ).fetchone()["version"]


SUBMISSION = "SELECT id, product_id, product_version, status, outcome, submitted_by, request_hash FROM submissions "


def create_app(settings: Settings, pool: ConnectionPool) -> FastAPI:
    app = FastAPI(title="CoverForge", version="1.0.0")
    bearer = HTTPBearer(auto_error=False)

    def principal(cred: HTTPAuthorizationCredentials | None = Depends(bearer)) -> Principal:
        try:
            if cred is None:
                raise AuthError("no token")
            return verify(cred.credentials, settings.jwt_public_key, settings.jwt_issuer, settings.jwt_audience)
        except AuthError as e:
            raise HTTPException(401, "invalid or missing token", {"WWW-Authenticate": "Bearer"}) from e

    def needs(role: str):
        def check(who: Principal = Depends(principal)) -> Principal:
            if role not in who.roles:
                raise HTTPException(403, f"needs role {role}")
            return who
        return check

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict[str, str]:
        try:
            with pool.connection(timeout=2) as conn:
                conn.execute("SELECT 1")
        except psycopg.Error as e:
            raise HTTPException(503, "database unavailable") from e
        return {"status": "ready"}

    @app.post("/v1/products", status_code=201)
    def publish(product: ProductDefinition, who: Principal = Depends(needs("product_admin"))) -> ProductOut:
        with tenant_tx(pool, who.tenant) as conn:
            return ProductOut(product_id=product.product_id, version=publish_product(conn, who.tenant, product, who.subject))

    @app.post("/v1/submissions", status_code=202)
    def submit(
        body: SubmissionIn, response: Response,
        idempotency_key: Annotated[str, Header(min_length=8, max_length=200)],
        who: Principal = Depends(needs("broker")),
    ) -> SubmissionOut:
        digest = hashlib.sha256(json.dumps(body.model_dump(), sort_keys=True).encode()).hexdigest()
        with tracer.start_as_current_span("submission.create") as span, tenant_tx(pool, who.tenant) as conn:
            span.set_attribute("tenant.id", who.tenant)

            def replay() -> SubmissionOut | None:
                old = conn.execute(SUBMISSION + "WHERE idempotency_key = %s", (idempotency_key,)).fetchone()
                if old and old["request_hash"] != digest:
                    raise HTTPException(409, "this Idempotency-Key was used for a different request")
                if old:
                    response.status_code = 200
                return SubmissionOut(**old) if old else None

            if seen := replay():
                return seen
            row = conn.execute(
                "SELECT version, definition FROM products WHERE product_id = %s ORDER BY version DESC LIMIT 1",
                (body.product_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "unknown product")
            if problems := ProductDefinition.model_validate(row["definition"]).problems(body.risk):
                raise HTTPException(422, problems)
            load = conn.execute(
                "SELECT max_open_jobs, (SELECT count(*) FROM jobs WHERE state IN ('ready','leased')) AS open FROM tenants"
            ).fetchone()
            if load["open"] >= load["max_open_jobs"]:
                raise HTTPException(429, "too many submissions in progress", {"Retry-After": "10"})
            new = conn.execute(
                "INSERT INTO submissions (tenant_id, product_id, product_version, idempotency_key, request_hash, risk, "
                "notes, submitted_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (tenant_id, idempotency_key) DO NOTHING "
                "RETURNING id, product_id, product_version, status, outcome",
                (who.tenant, body.product_id, row["version"], idempotency_key, digest, Jsonb(body.risk), body.notes,
                 who.subject),
            ).fetchone()
            if new is None:  # the same request won a race with this one
                return replay()
            emit(conn, who.tenant, new["id"], "submission.received",
                 {"product_id": body.product_id, "product_version": row["version"], "submitted_by": who.subject})
            conn.execute("INSERT INTO jobs (tenant_id, submission_id, payload, traceparent) VALUES (%s, %s, '{}', %s)",
                         (who.tenant, new["id"], current_traceparent()))
            return SubmissionOut(**new)

    @app.get("/v1/submissions/{submission_id}")
    def read(submission_id: UUID, who: Principal = Depends(principal)) -> SubmissionOut:
        with tenant_tx(pool, who.tenant) as conn:
            row = conn.execute(SUBMISSION + "WHERE id = %s", (submission_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "unknown submission")
        return SubmissionOut(**row)

    @app.post("/v1/submissions/{submission_id}/decision", status_code=202)
    def decide(submission_id: UUID, body: DecisionIn,
               who: Principal = Depends(needs("underwriter"))) -> SubmissionOut:
        with tenant_tx(pool, who.tenant) as conn:
            row = conn.execute(SUBMISSION + "WHERE id = %s FOR UPDATE", (submission_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "unknown submission")
            if row["submitted_by"] == who.subject:
                raise HTTPException(403, "you cannot decide on your own submission")
            if row["status"] != "referred":
                raise HTTPException(409, f"submission is {row['status']}, not referred")
            decision = {**body.model_dump(), "decided_by": who.subject}
            conn.execute("UPDATE submissions SET status = 'deciding', updated_at = now() WHERE id = %s", (submission_id,))
            emit(conn, who.tenant, str(submission_id), "submission.decision_requested", decision)
            conn.execute("INSERT INTO jobs (tenant_id, submission_id, payload, traceparent) VALUES (%s, %s, %s, %s)",
                         (who.tenant, submission_id, Jsonb({"decision": decision}), current_traceparent()))
            return SubmissionOut(**{**row, "status": "deciding"})

    @app.get("/v1/events")
    def feed(
        who: Principal = Depends(needs("integration")),
        cursor: Annotated[str, Query(pattern=r"^\d{1,19}\.\d{1,18}$")] = "0.0",
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> EventPage:
        # Ids are handed out before commit, so a later id can appear first and a plain "id > last" reader would skip
        # events. Order by transaction instead, and hold back transactions newer than any still running.
        txid, last = cursor.split(".")
        with tenant_tx(pool, who.tenant) as conn:
            rows = conn.execute(
                "SELECT id, txid::text, submission_id, type, payload, occurred_at FROM events "
                "WHERE (txid, id) > (%s::text::xid8, %s::bigint) AND txid < pg_snapshot_xmin(pg_current_snapshot()) "
                "ORDER BY events.txid, id LIMIT %s", (txid, last, limit),
            ).fetchall()
        return EventPage(
            events=[EventOut(**{**r, "occurred_at": r["occurred_at"].isoformat()}) for r in rows],
            next_cursor=f"{rows[-1]['txid']}.{rows[-1]['id']}" if rows else cursor,
        )

    return app
