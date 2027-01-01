# 2. A Postgres queue and LangGraph checkpoints, not Kafka or Temporal

**Status:** accepted

**Context.** A referral can wait days for a person, and a worker can die at any point. Saving a submission and starting its
work must not come apart.

**Decision.** The job row is written in the same transaction as the submission. Workers lease jobs. LangGraph saves a
checkpoint after each step, so a restart continues where it stopped and does not pay for the model twice. Steps with
effects check the current status first, because delivery is at least once.

**Rejected for now.** Temporal: a better fit once there are many workflows, timers and versions in flight, but it is another
cluster to run. Kafka: useful when many teams consume events; until then a pull feed over the events table is enough.

**Revisit when** jobs pass a few hundred per second, a workflow changes while old cases are still open, or more than a
handful of systems consume events.
