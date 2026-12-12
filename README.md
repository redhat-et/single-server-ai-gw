# Single Server AI Gateway

[![Documentation](https://img.shields.io/badge/docs-enmaas--docs-blue)](https://redhat-et.github.io/enmaas-docs/)
[![Deploy documentation](https://github.com/redhat-et/enmaas-mini/actions/workflows/pages.yml/badge.svg)](https://github.com/redhat-et/enmaas-mini/actions/workflows/pages.yml)

Single Server AI Gateway is an experimental model-gateway project focused on
[Praxis](https://github.com/praxis-proxy/praxis), PriceTag, and the supporting
deployment components needed to run them on a small RHEL footprint.

> [!IMPORTANT]
> This is an experimental demonstration, not a production-ready platform. Use
> a disposable host for first evaluation and review the linked qualification
> evidence before extending a deployment.

## Components

- **Praxis** routes model traffic, owns provider credentials, and enforces shared token quotas.
- **MaaS and PriceTag** provide finite-lived user keys, USD budgets, metering, and management workflows.
- **vLLM support** provides optional local OpenAI-compatible inference.
- **bootc images** provide repeatable RHEL OS images for standalone Praxis and vLLM deployments.

## User documentation

The deployment and usage guides live in
**[redhat-et/enmaas-docs](https://redhat-et.github.io/enmaas-docs/)**:

- [Deploy EnMaaS](https://redhat-et.github.io/enmaas-docs/deploy/) — OpenShift/Helm, RHEL/Podman, AWS test host
- [Use EnMaaS](https://redhat-et.github.io/enmaas-docs/use/quickstart/) — keys, API, models, limits, CLI
- [Client setup](https://redhat-et.github.io/enmaas-docs/clients/) — OpenCode, Codex CLI, Claude Code, Goose, Pi
- [Guides](https://redhat-et.github.io/enmaas-docs/quickstarts/architecture-walkthrough/) — all-in-one gateway, remote gateway, PriceTag, vLLM, bootc
- [Operate](https://redhat-et.github.io/enmaas-docs/operate/users-budgets/) — users, budgets, upgrades, troubleshooting

This repository keeps the **operator and test runbooks** next to the scripts
they describe: [testing](docs/testing/README.md) and
[development](docs/development/documentation-site.md).

## Repository layout

```text
configs/     Praxis, remote-gateway, PriceTag, and vLLM configuration
scripts/     Installation, administration, and documentation tooling
tests/       Offline contracts, container tests, and PriceTag checks
bootc/       RHEL bootc image definitions for Praxis and vLLM
docs/        Operator and test runbooks
```

## Documentation

The operator runbooks are published at
[redhat-et.github.io/enmaas-mini](https://redhat-et.github.io/enmaas-mini/).
User-facing deployment and usage guides are maintained in
[enmaas-docs](https://github.com/redhat-et/enmaas-docs).

To build the runbook site locally, run:

```console
scripts/docs/serve build
```
