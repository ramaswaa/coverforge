# CoverForge

One insurance platform, many insurers. Each insurer defines its own products, rules, pricing and risk signals **as
config**. An AI step reads the broker's notes, and a durable workflow sends anything doubtful to a person.

A proof of concept with made-up insurers and data. It has never run in production or in a cloud.

```
broker -> API -> Postgres (submission + event + job, one transaction)
                    |
                 workers -> evaluate -> assess (AI) -> decide -> quote / decline
                                                          \-> refer -> underwriter decides -> quote / decline
```

## Run it

```bash
uv sync
uv run python scripts/devkit.py      # throwaway signing key
docker compose up -d --build         # Postgres, migration, API, 2 workers, Jaeger
uv run python scripts/demo.py        # five short scenes, free, no API key
uv run pytest -q                     # needs the database container
docker compose down                  # add -v to delete the data
```

API docs: http://localhost:8020/docs. Traces: http://localhost:16687.

## What it guarantees, and the test that shows it

| Guarantee | How | Test |
|---|---|---|
| One insurer never sees another's data | Row-level security in Postgres, including the workflow's checkpoint tables | `test_isolation.py` |
| AI can only make the outcome more careful | It may add a reason to refer. Price, limits and declines are config; approval is a person | `test_injected_instructions_*` |
| AI claims must be backed by the text | Evidence must appear word for word in the notes, or a person looks | `test_unsupported_ai_findings_*` |
| A crash loses nothing and repeats nothing | Checkpoint after each step; status and event commit together | `test_crash_*`, `test_lost_worker_*` |
| A retry does not create a second submission | `Idempotency-Key`, unique per insurer | `test_concurrent_duplicates_*` |
| A busy insurer cannot starve the others | The insurer served longest ago goes next, plus a quota on open jobs | `test_backlog_*`, `test_tenant_quota` |
| A bad product cannot be published | Unknown fields, uncovered choices and gaps in bands are rejected | `test_product.py` |
| A price can be explained later | Product versions never change; each submission keeps the one it was made with | `test_submission_keeps_*` |
| Event readers miss nothing | The feed orders by transaction and waits for slow ones | `test_feed_does_not_skip_*` |

Each of 14 safeguards was removed in turn and the suite failed every time.

## Load test

Apple M1 Max, everything in local Docker, one API process, two workers, **simulated AI step**, 1,000 submissions:

| Run | Submit p50 / p95 | All settled | Lost | Duplicated |
|---|---|---|---|---|
| Normal | 27 / 48 ms | 8.7 s | 0 | 0 |
| One worker killed with SIGKILL mid-run | 26 / 38 ms | 22.2 s, including its 15 s lease | 0 | 0 |

With a real model, the model's response time sets the pace; add workers.

## Use a real model (optional, costs money)

Set `COVERFORGE_ASSESSOR=claude` on the worker and give it `ANTHROPIC_API_KEY`. The default model is `claude-opus-5-6`,
which needs 30-day data retention; choose another with `COVERFORGE_MODEL`. Refusals, errors and cut-off answers go to
a person. **This adapter has not been run against the live API yet**, and there is no quality eval for it.

## Known limits

- The default AI step is keyword matching, so nothing here measures AI quality.
- Dev tokens are self-signed. Production needs an identity provider with key rotation (JWKS).
- No retention or erasure of broker notes yet, and no encryption beyond what the disk gives.
- The quota is a soft limit: simultaneous requests can pass it slightly.
- `migrate` creates the first schema only. A second version needs a migration tool.
- A worker holds one database connection while the model answers.
- Postgres is the only stateful part, and it is a single instance here.
- Failed submissions stay `failed`. Fix the cause, then an operator resets the job and submission by hand.

Decisions: [docs/adr](docs/adr). Contracts: [contracts](contracts).
