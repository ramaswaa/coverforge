"""Event contract. Payloads carry decisions, never the broker's notes."""

from typing import Any, Literal

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import BaseModel


class Reason(BaseModel):
    source: Literal["rule", "ai", "limit", "system", "human"]
    code: str
    detail: str


class SubmissionReceived(BaseModel):
    product_id: str
    product_version: int
    submitted_by: str


class SubmissionReferred(BaseModel):
    premium: str
    currency: str
    reasons: list[Reason]


class DecisionRequested(BaseModel):
    action: Literal["approve", "decline"]
    reason: str
    decided_by: str


class SubmissionQuoted(BaseModel):
    premium: str
    currency: str
    decided_by: str


class SubmissionDeclined(BaseModel):
    reasons: list[Reason]
    decided_by: str


class SubmissionFailed(BaseModel):
    attempts: int


TYPES: dict[str, type[BaseModel]] = {
    "submission.received": SubmissionReceived,
    "submission.referred": SubmissionReferred,
    "submission.decision_requested": DecisionRequested,
    "submission.quoted": SubmissionQuoted,
    "submission.declined": SubmissionDeclined,
    "submission.failed": SubmissionFailed,
}


def emit(conn: Connection, tenant: str, submission_id: str, type_: str, payload: dict[str, Any]) -> None:
    body = TYPES[type_](**payload).model_dump()
    conn.execute(
        "INSERT INTO events (tenant_id, submission_id, type, payload) VALUES (%s, %s, %s, %s)",
        (tenant, submission_id, type_, Jsonb(body)),
    )
