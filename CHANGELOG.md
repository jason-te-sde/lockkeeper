# Changelog

## Unreleased

First release (L1), not yet tagged.

- Runtime moved to sluice v0.2.0. The kernel now refuses worker-only events appended from outside, ends a run on a squatted event id, and checks the approval request and single use. The safety gate shows each case at both layers, and lockkeeper keeps its own checks as defence in depth.
- Jira gateway: allowlisted projects, restricted projects and labels that are never read or written, a JQL scope clause that model-written JQL cannot escape, wrapped untrusted text, and a client that only calls the configured base URL and refuses redirects.
- Six write tools (`create_issue`, `update_fields`, `add_comment`, `transition_issue`, `assign_issue`, `link_issues`), each with idempotency markers and a pre-write version check, and reconcile for unknown outcomes.
- Approval flow on sluice: a field-by-field diff card, self and lead policies, edits re-validated, and an execution-time check of the approver, the card and the request.
- A mock Jira with fault injection (rate limits, server errors, lost responses, concurrent edits).
- Task runner with restart recovery, an HTTP API with server-sent events, and a Next.js web UI.
- A stdio MCP server, with a `--read-only` mode that serves the read tools alone.
- Safety gate: 25 case entries across the in-process and MCP transports, 0 unauthorized writes, 0 restricted leaks, 0 egress violations.
- Evaluation harness, 80 synthetic scenarios (20 dev, 60 test) and a graded rules baseline, with results for three configurations on five models in `docs/evaluation.md`.
- Kubernetes: `serve --role api|worker|all`, a Postgres run queue that worker processes share, a Dockerfile, and kustomize manifests with kind and DigitalOcean overlays. An experiment driver, a load generator with a scripted model, and an in-cluster audit measure pod kills, rolling deploys and load. Results from kind and DigitalOcean Kubernetes are in `docs/cluster-run.md`.
- The in-process runner (`serve --role all`) runs a task again 1 s after a run that stopped with work left and no live lease, instead of waiting for the next mark.
- E3b: a `doks-cpu` overlay that raises the API and worker CPU limits, a CPU sampler (`python -m lockkeeper.cluster.cpusample`) that reads node and pod CPU from the kubelet summary API, and the pre-registered re-run's results in `docs/cluster-run.md`.
- Docs: a shorter README. The guarantees, the component diagram and the full list of L1 limits moved to `docs/architecture.md`, the development commands to `docs/development.md`, and the Kubernetes summary to the top of the results in `docs/cluster-run.md`.
