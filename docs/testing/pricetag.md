# Single-server gateway with MaaS and PriceTag

This deployment runs Praxis, the cluster-free MaaS API, PriceTag metering and
PostgreSQL on one RHEL host. Praxis is the only public application listener:
HTTPS 8443 serves inference and the PriceTag browser UI. MaaS, PostgreSQL and
metering stay on the private Podman network. Clients authenticate with finite
MaaS API keys; this deployment does not issue JWTs.

```mermaid
flowchart LR
  H[Harness] -->|OpenAI Bearer or Messages x-api-key| P[Praxis HTTPS :8443]
  B[Browser] -->|MaaS key login; PriceTag session| P
  subgraph Host[One RHEL host - rootless Quadlets]
    P -->|Private API-key validation| K[MaaS API]
    P -->|USD balance and usage| M[PriceTag metering]
    P -->|Allowlisted dashboard routes| M
    M -->|Login key validation| K
    K --> D[(PostgreSQL: maas DB)]
    M --> D2[(PostgreSQL: metering DB)]
  end
  P --> L[Configured LLM providers]
```

MaaS owns finite inference keys and their identity. An administrator sets the
maximum lifetime with `API_KEY_MAX_EXPIRATION_DAYS`; users may request a shorter
duration. The initial RHEL profile uses 90 days. `scripts/pricetag/maas-key`
creates, lists, rotates and revokes keys through MaaS APIs. The one-time secret
is stored in a new mode-0600 file; replacement is saved before the prior key is
revoked. `scripts/pricetag/user` links the same subject to a PriceTag identity,
sets an optional USD override, and then provisions the key.

Praxis validates OpenAI requests with the `Authorization: Bearer` header and
Anthropic Messages requests with `x-api-key`. Identity comes from MaaS validation,
not caller-supplied `x-tenant-*` headers. The public gateway catalog is served from the
configured model list and includes each model's API, context and output limits.
Provider setup and replacement use `scripts/pricetag/providers`; presets and
reviewed PriceTag source prices live in `configs/pricetag/`.

The gateway uses PriceTag's USD balance policy as its spending limit and retains
the 10-billion monthly token safety gate. It does not configure Praxis'
`token_rate_limit` filter. Missing prices use [fallback estimates](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/pricing.md#missing-price-fallback);
review or set rates before enabling real traffic. Admission fails closed when the balance service is unavailable. The
metering service caches quota decisions for 15 seconds, so a request burst can
continue on a previously allowed balance after spend crosses the limit. The
mock quota probe measured this overage; treat the USD limit as an enforced
admission threshold with a bounded stale-decision window, not an exact spend
ceiling. See the [quota probe results](pricetag-perf.md#usd-quota-probe).

For component responsibilities, request flows and Kubernetes/OpenShift differences,
see the [quickstart architecture](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/architecture.md).

## Network and service boundary

Only TCP 8443 is published publicly. The MaaS API binds to a host loopback
port for SSH administration and trusts identity headers from any peer that can
reach it — host loopback and every container attached to `pricetag-private`.
The Go Single Server AI Gateway-profile image does not enforce source CIDRs itself, so the
private network topology is the trust boundary: startup assigns the three
application containers fixed `/32` addresses on `pricetag-private` (PostgreSQL
joins dynamically) and excludes unrelated containers from the
address selection. PostgreSQL has no host port. PriceTag also publishes port 18087 on host loopback
for SSH management; its admission/reporting endpoints have no public gateway route. PriceTag's M2M
bearer check is enabled; Praxis reads its matching token from a Podman secret
mounted only into its container. The performance mock uses a separate network.

The host, Praxis, PriceTag and any other container attached to
`pricetag-private` are privileged peers: anyone with host access can
call the loopback MaaS API with trusted identity headers, and any container on
the private network can assert the configured admin group. Network membership is
an operator responsibility rather than an enforced guarantee — protect SSH and
the host, and keep `pricetag-private` limited to this deployment's services.
Isolating MaaS administration from a compromised gateway or metering service
requires a separate authenticated
admin boundary before broader use.

The browser logs in with a MaaS key. PriceTag exchanges it for its existing
Secure/HttpOnly session cookie. Inference-key expiry and browser-session expiry
are independent. Revoking a MaaS key prevents later validation, while an
already established browser cookie may remain valid until it expires. The pinned demo image supports administrator, personal and manager dashboards.
Personal views are identity-scoped; manager views are limited to the reporting
subtree. Suspending an identity blocks its sessions and inference. See
[users and keys](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/users.md#limits) for offboarding limits.

## Configured model discovery through PriceTag

When the selected PriceTag image declares standalone catalog support, the
installer configures the existing read-only catalog projection and creates a
separate bearer in `/root/pricetag-admin/catalog-secret` (mode `0600`). The
bearer is for `GET /api/v1/models` on the loopback PriceTag service
(`127.0.0.1:18087`). Supply it through the CLI's `ENMAAS_TOKEN` environment
when running `enmaas models list` against that service. Use the protected
local operator session or an SSH tunnel for remote access.

The endpoint reports configured model IDs and logical providers. Praxis
provides gateway discovery, and the PriceTag admin catalog shows upstream
targets. Images without the `io.enmaas.pricetag.model-catalog-source=standalone-file`
label follow the existing installation path.

Catalog support and [private MaaS HTTPS](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/manual.md#private-maas-https) can be
enabled together when the selected PriceTag image supports both.

## Deploy and test

Use the [AWS-to-RHEL runbook](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/README.md) for fresh real and performance
hosts. It covers VM launch, source transfer, image builds, Quadlet setup,
provider configuration, key/budget provisioning, browser login and OpenCode.
The performance VM uses a synthetic provider and a separate MaaS issuer/database.
Never put real provider credentials on that host.

Run the [performance procedure](pricetag-perf.md) only after the protocol and
budget acceptance checks pass. It records request latency, container resources,
database size, disk use and exact per-user ledger totals. The metering build has
no automatic raw-event retention deletion. Keep enough disk for the retained
ledger and backups; define and test a retention policy before long-lived use.

## Current implementation dependencies

- The pinned MaaS image is `quay.io/redhat-et/enmaas-api` from the
  [public Go source](https://github.com/redhat-et/maas-api). The Single Server AI Gateway profile
  runs cluster-free and applies embedded schema migrations before serving.
  Startup verifies schema/index validity and owner-scoped bulk revocation. Published
  images are described in [image options](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/images.md).
- Praxis must contain ET `api_key_auth` and the reviewed external-metering
  integration. The published `quay.io/redhat-et/praxis-ai` image must be pinned by digest.
- The PriceTag image includes fork changes for scoped dashboards and management.
  Automatic session invalidation on key revocation and encrypted off-host
  backup/restore remain separate work.

These are release gates. Do not treat a successful container start as proof
that the complete single-server service is ready for users.
