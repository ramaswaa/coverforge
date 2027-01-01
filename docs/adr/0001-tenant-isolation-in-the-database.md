# 1. Tenant isolation is enforced by Postgres

**Status:** accepted

**Context.** Many squads will write queries. One forgotten `WHERE tenant_id = ...` would show one insurer's data to another.

**Decision.** Shared tables with forced row-level security. The tenant comes only from the signed token and is set on the
connection. No tenant set means no rows. LangGraph's checkpoint tables get the same policy, through a thread id that
starts with the tenant. Workers can see every tenant's *queue*, but must set a tenant to see anything else.

**Rejected.** A database per tenant: stronger isolation, but migrations and cost grow with every insurer. It remains the
answer for an insurer whose contract demands it. Filtering in application code: one mistake is a breach.

**Consequences.** Every new table needs a policy; a test fails if one is missing. Superuser connections bypass all this, so
only migrations use one.
