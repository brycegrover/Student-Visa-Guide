# Documentation

Start with the [README](../README.md): the team, what the app does, a demo, how to run
it and every endpoint with a `curl`. The rest is here.

## Required for Deliverable 3

| Document | What it covers |
| --- | --- |
| [architecture.md](architecture.md) | Solution architecture (process, execution, state) and technical architecture diagrams, as built; where each time limit sits; running two copies (Kubernetes) |
| [runbook.md](runbook.md) | Exact commands on the Google Cloud VM: getting in, health checks, a deploy, a rollback, a reboot, a backup, a restore, changing the Gemini key |
| [postmortems/](postmortems/) | What broke, what users saw, why, and what changed: [the app's address kept changing](postmortems/2026-11-20-app-address-kept-changing.md), [monitoring slowed answers](postmortems/2026-11-25-monitoring-slowed-answers.md), [the pinned model was not served](postmortems/2026-11-28-pinned-model-not-served.md) |

## Running and operating it

| Document | What it covers |
| --- | --- |
| [deployment.md](deployment.md) | The stack on one Google Cloud VM: first setup, HTTPS with Caddy, releases, backups to Cloud Storage, time limits, troubleshooting |
| [observability.md](observability.md) | JSON logs with request IDs, `/metrics`, Prometheus and Grafana, the `/ask` SLO |
| [security.md](security.md) | Open ports, HTTPS, the admin key, rate limits, what we keep, untrusted input, pinned dependencies |
| [configuration.md](configuration.md) | Every setting, its default and its check; swapping the model with `.env` and a restart |
| [docker.md](docker.md) | Building and checking the app image on its own |

## How it works

| Document | What it covers |
| --- | --- |
| [ingestion.md](ingestion.md) | Sources, the catalog and its tables, versions, visa tags, the handoff to search |
| [vector-database.md](vector-database.md) | Qdrant collections behind an alias, loading, rollback, searching from code |
| [rag-quickstart.md](rag-quickstart.md) | Retrieval and generation end to end, with the Compose stack |
| [model-serving.md](model-serving.md) | The local model (llama.cpp with Qwen2.5-1.5B, now the optional `local-llm` profile) and its measurements; answers come from Gemini by default |
| [api.md](api.md) | Request and response details for every endpoint |
| [evaluation.md](evaluation.md) | The fixed test set, how it is scored, and every release's results |

## Working on it

| Document | What it covers |
| --- | --- |
| [development.md](development.md) | Tests, lint, types, pre-commit, CI, project layout, troubleshooting |
| [history/](history/) | Course-history files from HW2, Deliverable 2 and HW3, and the team's Jetstream2 deployment and runbook |
