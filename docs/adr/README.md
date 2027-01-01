# Architecture decision records

An ADR is a short document that records one significant decision: its context, what was decided,
the alternatives, and the consequences. Accepted ADRs are not rewritten. When a decision changes,
a new ADR supersedes the old one, and the old one's status is updated to point at it.

How to operate the production system these decisions describe (alerts, dead letters, deploys,
secrets, backups, capacity) is in the [runbook](../runbook.md).

To add one, copy [`0000-template.md`](0000-template.md) to the next number, fill it in, and add a
row below.

| ADR | Title | Status |
|---|---|---|
| [0001](0001-architecture-overview.md) | Architecture overview | Accepted (frontend superseded by 0015) |
| [0002](0002-python-monorepo-and-tooling.md) | Python monorepo and tooling | Accepted |
| [0003](0003-local-development-stack.md) | Local development stack | Accepted |
| [0004](0004-service-runtime-libraries-and-patterns.md) | Service runtime libraries and patterns | Accepted (HTTP client amended by 0005) |
| [0005](0005-httpx2-instead-of-httpx.md) | Use httpx2 instead of httpx | Accepted (amends 0004) |
| [0006](0006-form-4-parsing-and-key-fields.md) | Form 4 parsing and key fields | Accepted |
| [0007](0007-8k-items-summaries-and-replay.md) | 8-K item extraction, summary storage, and replay | Accepted |
| [0008](0008-llm-providers-failover-and-exhibits.md) | LLM providers, failover, and 8-K exhibits | Accepted |
| [0009](0009-grounding-check-for-llm-summaries.md) | Grounding check for LLM summaries | Accepted |
| [0010](0010-local-llm-in-compose-and-default-model.md) | Local LLM in a Compose profile, and the default model | Accepted |
| [0011](0011-search-and-public-api.md) | Search and the public API | Accepted |
| [0012](0012-notifier-and-exactly-once-alerts.md) | Notifier and exactly-once alerts | Accepted |
| [0013](0013-sign-in-and-sessions.md) | Sign-in with Google and sessions | Accepted |
| [0014](0014-container-images.md) | Container images for the services | Accepted |
| [0015](0015-frontend-stack.md) | Frontend stack: Vite, React, and TypeScript | Accepted |
| [0016](0016-observability.md) | Observability with OpenTelemetry | Accepted |
| [0017](0017-kubernetes-manifests.md) | Kubernetes manifests for the production cluster | Accepted |
| [0018](0018-terraform.md) | Infrastructure as code with Terraform | Accepted |
| [0019](0019-image-ci-and-deploy.md) | Building images in CI and deploying on push | Accepted |
| [0020](0020-start-small-grow-later.md) | Starting on a smaller VM and growing it in place | Accepted |
| [0021](0021-amended-filings.md) | Amended filings (Form 4/A, 8-K/A) | Accepted |
| [0022](0022-earnings-call-qa.md) | Earnings-call Q&A summaries from companies' own transcripts | Accepted |
| [0023](0023-dependency-updates.md) | Automatic dependency updates with Dependabot | Accepted |
| [0024](0024-filing-timeline-model.md) | A learned model of companies' filing timelines | Accepted |
| [0025](0025-fine-tuned-summary-model.md) | Our own fine-tuned model for 8-K summaries | Accepted |
