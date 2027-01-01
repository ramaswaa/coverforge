"""Takes jobs from Postgres. Delivery is at least once; workflow steps are safe to repeat."""

import logging
import threading
import uuid

from psycopg_pool import ConnectionPool

from .assessor import Assessor
from .db import tenant_session
from .events import emit
from .telemetry import context_from, tracer
from .workflow import advance

log = logging.getLogger("coverforge.worker")
MAX_ATTEMPTS = 5

# The tenant served longest ago goes first, so one tenant's backlog cannot starve the others.
# While a job is leased, available_at is when the lease runs out.
CLAIM = """
WITH picked AS (
  SELECT j.id FROM jobs j JOIN tenants t ON t.id = j.tenant_id
  WHERE j.state IN ('ready','leased') AND j.available_at <= now()
  ORDER BY t.last_claimed_at NULLS FIRST, j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
)
UPDATE jobs SET state = 'leased', attempts = attempts + 1, lease_token = %s,
       available_at = now() + make_interval(secs => %s)
FROM picked WHERE jobs.id = picked.id
RETURNING jobs.id, tenant_id, submission_id::text, payload, traceparent, attempts, lease_token
"""


class Busy(Exception):
    """Another worker still holds this submission."""


class Worker:
    def __init__(self, pool: ConnectionPool, assessor: Assessor, lease_seconds: float = 300):
        self.pool, self.assessor, self.lease_seconds = pool, assessor, lease_seconds

    def claim(self) -> dict | None:
        with self.pool.connection() as conn, conn.transaction():
            job = conn.execute(CLAIM, (uuid.uuid4(), self.lease_seconds)).fetchone()
            if job:
                conn.execute("UPDATE tenants SET last_claimed_at = clock_timestamp() WHERE id = %s",
                             (job["tenant_id"],))
            return job

    def run_once(self) -> bool:
        job = self.claim()
        if job is None:
            return False
        with tracer.start_as_current_span("job.run", context=context_from(job["traceparent"])) as span:
            span.set_attributes({"tenant.id": job["tenant_id"], "submission.id": job["submission_id"],
                                 "job.attempt": job["attempts"]})
            self._run(job)
        return True

    def _run(self, job: dict) -> None:
        try:
            if job["attempts"] > MAX_ATTEMPTS:  # every earlier attempt killed its worker
                raise RuntimeError("attempts exhausted")
            with tenant_session(self.pool, job["tenant_id"]) as conn:
                got = conn.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS ok",
                                   (job["submission_id"],)).fetchone()["ok"]
                if not got:
                    raise Busy
                advance(conn, self.assessor, job["tenant_id"], job["submission_id"], job["payload"].get("decision"))
        except Busy:
            self._settle(job, "ready", delay=5, attempts=job["attempts"] - 1)
        except Exception as e:  # any failure must leave the job retryable or visibly dead
            log.exception("job %s failed on attempt %s", job["id"], job["attempts"])
            if job["attempts"] >= MAX_ATTEMPTS:
                self._bury(job, type(e).__name__)
            else:
                self._settle(job, "ready", delay=2 ** job["attempts"], error=type(e).__name__)
        else:
            self._settle(job, "done")

    def _settle(self, job: dict, state: str, delay: float = 0, error: str | None = None,
                attempts: int | None = None) -> None:
        # The lease token stops a slow worker from settling a job that someone else has since taken.
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE jobs SET state = %s, available_at = now() + make_interval(secs => %s), last_error = %s, "
                "attempts = %s WHERE id = %s AND lease_token = %s AND state = 'leased'",
                (state, delay, error, job["attempts"] if attempts is None else attempts, job["id"], job["lease_token"]),
            )

    def _bury(self, job: dict, error: str) -> None:
        with tenant_session(self.pool, job["tenant_id"]) as conn, conn.transaction():
            mine = conn.execute(
                "UPDATE jobs SET state = 'dead', last_error = %s "
                "WHERE id = %s AND lease_token = %s AND state = 'leased' RETURNING id",
                (error, job["id"], job["lease_token"]),
            ).fetchone()
            if mine and conn.execute(
                "UPDATE submissions SET status = 'failed', updated_at = now() "
                "WHERE id = %s AND status IN ('received','deciding') RETURNING id", (job["submission_id"],),
            ).fetchone():
                emit(conn, job["tenant_id"], job["submission_id"], "submission.failed", {"attempts": job["attempts"]})

    def run_forever(self, stop: threading.Event, idle_seconds: float = 0.5) -> None:
        while not stop.is_set():
            try:
                worked = self.run_once()
            except Exception:  # e.g. the database restarted; the lease brings the job back
                log.exception("worker loop error")
                worked = False
            if not worked:
                stop.wait(idle_seconds)
