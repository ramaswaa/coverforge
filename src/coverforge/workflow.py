"""The underwriting workflow, as a LangGraph graph checkpointed in Postgres after every step.

    evaluate -> assess -> decide -> record
                            \\-> open_referral -> await_human -> record

The AI step can only add reasons to refer. Price, declines and approvals come from config or a person.
"""

import time
from decimal import Decimal
from typing import Any, TypedDict

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from psycopg import Connection
from psycopg.types.json import Jsonb

from .assessor import Assessor, AssessorUnavailable
from .events import emit
from .product import ProductDefinition
from .telemetry import tracer

ASSESS_ATTEMPTS = 2


class State(TypedDict, total=False):
    tenant: str
    submission_id: str
    evaluation: dict[str, Any]
    currency: str
    ai: dict[str, Any]
    referrals: list[dict[str, str]]
    result: dict[str, Any]


def thread_id(tenant: str, submission_id: str) -> str:
    return f"{tenant}:{submission_id}"


def _squash(text: str) -> str:
    return " ".join(text.split()).casefold()


def _transition(conn: Connection, s: State, allowed: list[str], to: str, outcome: dict, event: dict) -> None:
    """Status, outcome and event commit together. A replay finds the status already moved and does nothing."""
    with conn.transaction():
        moved = conn.execute(
            "UPDATE submissions SET status = %s, outcome = %s, updated_at = now() "
            "WHERE id = %s AND status = ANY(%s) RETURNING id",
            (to, Jsonb(outcome), s["submission_id"], allowed),
        ).fetchone()
        if moved:
            emit(conn, s["tenant"], s["submission_id"], f"submission.{to}", event)


def build(conn: Connection, assessor: Assessor):
    def load(s: State) -> tuple[dict, ProductDefinition]:
        row = conn.execute(
            "SELECT s.risk, s.notes, p.definition FROM submissions s "
            "JOIN products p ON (p.tenant_id, p.product_id, p.version) = (s.tenant_id, s.product_id, s.product_version) "
            "WHERE s.id = %s", (s["submission_id"],),
        ).fetchone()
        return row, ProductDefinition.model_validate(row["definition"])

    def evaluate(s: State) -> State:
        row, product = load(s)
        return {"evaluation": product.evaluate(row["risk"]), "currency": product.currency}

    def assess(s: State) -> State:
        row, product = load(s)
        if s["evaluation"]["declines"] or not row["notes"].strip() or not product.signals:
            return {"ai": {"assessor": None, "referrals": []}}
        signals = [x.model_dump() for x in product.signals]
        for attempt in range(ASSESS_ATTEMPTS):
            try:
                with tracer.start_as_current_span("ai.assess") as span:
                    span.set_attribute("ai.assessor", assessor.name)
                    findings = assessor.assess(row["notes"], signals).findings
                break
            except AssessorUnavailable:
                if attempt + 1 == ASSESS_ATTEMPTS:
                    why = {"source": "system", "code": "assessment_unavailable",
                           "detail": "The notes could not be assessed automatically"}
                    return {"ai": {"assessor": assessor.name, "referrals": [why]}}
                time.sleep(0.2)
        known = {x.code: x.description for x in product.signals}
        text, referrals = _squash(row["notes"]), []
        for f in findings:
            if f.code in known and f.evidence.strip() and _squash(f.evidence) in text:
                referrals.append({"source": "ai", "code": f.code, "detail": f.evidence})
            else:
                referrals.append({"source": "system", "code": "unverified_ai_finding",
                                  "detail": "The AI reported something the notes do not support"})
        return {"ai": {"assessor": assessor.name, "referrals": referrals}}

    def decide(s: State) -> State:
        ev = s["evaluation"]
        if ev["declines"]:
            return {"result": {"status": "declined", "reasons": ev["declines"], "decided_by": "rules"}}
        _, product = load(s)
        referrals = ev["referrals"] + s["ai"]["referrals"]
        if Decimal(ev["premium"]) > product.auto_quote_limit:
            referrals = [*referrals, {"source": "limit", "code": "auto_quote_limit",
                                      "detail": f"Premium is above {product.auto_quote_limit} {product.currency}"}]
        if referrals:
            return {"referrals": referrals}
        return {"result": {"status": "quoted", "reasons": [], "decided_by": "rules"}}

    def outcome(s: State, reasons: list, decided_by: str | None) -> dict:
        return {"premium": s["evaluation"]["premium"], "currency": s["currency"], "reasons": reasons,
                "breakdown": s["evaluation"]["breakdown"], "assessor": s["ai"]["assessor"], "decided_by": decided_by}

    def open_referral(s: State) -> State:
        _transition(conn, s, ["received"], "referred", outcome(s, s["referrals"], None),
                    {"premium": s["evaluation"]["premium"], "currency": s["currency"], "reasons": s["referrals"]})
        return {}

    def await_human(s: State) -> State:
        d = interrupt({"reasons": s["referrals"]})
        said = {"source": "human", "code": d["action"], "detail": d["reason"]}
        return {"result": {"status": "quoted" if d["action"] == "approve" else "declined",
                           "reasons": [*s["referrals"], said], "decided_by": d["decided_by"]}}

    def record(s: State) -> State:
        r = s["result"]
        event = {"decided_by": r["decided_by"]}
        if r["status"] == "quoted":
            event |= {"premium": s["evaluation"]["premium"], "currency": s["currency"]}
        else:
            event |= {"reasons": r["reasons"]}
        _transition(conn, s, ["received", "deciding"], r["status"], outcome(s, r["reasons"], r["decided_by"]), event)
        return {}

    g = StateGraph(State)
    for node in (evaluate, assess, decide, open_referral, await_human, record):
        g.add_node(node.__name__, node)
    g.add_edge(START, "evaluate")
    g.add_edge("evaluate", "assess")
    g.add_edge("assess", "decide")
    g.add_conditional_edges("decide", lambda s: "record" if "result" in s else "open_referral",
                            ["record", "open_referral"])
    g.add_edge("open_referral", "await_human")
    g.add_edge("await_human", "record")
    g.add_edge("record", END)
    return g.compile(checkpointer=PostgresSaver(conn))


def advance(conn: Connection, assessor: Assessor, tenant: str, submission_id: str, decision: dict | None) -> None:
    """Move the workflow as far as it can go. Safe to repeat: it continues from the last checkpoint."""
    graph = build(conn, assessor)
    config = {"configurable": {"thread_id": thread_id(tenant, submission_id)}}
    snapshot = graph.get_state(config)
    if not snapshot.created_at:
        step: Any = {"tenant": tenant, "submission_id": submission_id}
    elif not snapshot.next:
        return
    elif snapshot.interrupts:
        if decision is None:
            return
        step = Command(resume=decision)
    else:
        step = None
    graph.invoke(step, config, durability="sync")
