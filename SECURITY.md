# Security policy

## Supported versions

Security fixes are applied to the actively maintained default branch and the
current CLI release line. Rudder is self-hosted software, not a hosted
multi-tenant service. Its controlled GKE beta has been paused for cost since
2026-12-20; Kind is the active, verified target. The EKS and AKS providers are
implemented and contract-tested but have never run against a real AWS or Azure
account.

## Reporting a vulnerability

Do not open a public issue for a suspected vulnerability and do not include
credentials, private endpoints, or customer data in a report. Use GitHub's
[private security advisory form](https://github.com/sidhxntt/rudder/security/advisories/new)
for this repository.

Include a minimal reproduction, affected component and version/commit, impact,
and any mitigation you have identified. Maintainers will acknowledge the report
and triage it through the private advisory.

## What happens after a report

Maintainers will confirm receipt, assess the report, and work with the reporter
on a fix or mitigation. Please allow time for investigation before sharing the
details publicly. When a fix is ready, maintainers will coordinate disclosure
through the private advisory and credit the reporter when appropriate.

## Scope and safety notes

The supported security boundary is the Rudder source code, documentation, and
the deployment configurations in this repository (local Compose and Kind, the
paused GKE beta, and the unverified EKS and AKS configurations). Rudder is not
a hosted multi-tenant service. Do not test against systems you do not own or have
permission to assess, and do not interrupt live services, access data, or use
destructive techniques to demonstrate an issue.

## Security boundaries

Rudder's control plane, GitHub integration, build path, registry, runtime
adapters, node agent, and cloud credentials are security-sensitive. The node
agent can run containers on its host, so a public deployment must use a
unique `RUDDER_AGENT_SHARED_SECRET`; the control plane refuses to start on a
public deployment when it is empty or the shipped placeholder. The GitHub App
can read every account it is installed on, so the import flow scopes
installations per user: the admin may use all of them, a GitHub OAuth user only
the one on their own personal account (matched by immutable GitHub user ID),
and organization installations are admin-only. This is access scoping inside
one self-hosted install, not tenant isolation. Treat imported source,
Compose input, AI prompts, logs, and webhook content as untrusted data. See
[the architecture guide](docs/architecture.md#network-and-security-boundaries)
(also rendered to the GitHub Wiki) for architecture and operational
boundaries.
