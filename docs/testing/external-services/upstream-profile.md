# Three-host upstream-image qualification

Use the [three-host coordinator](three-host-install.md) for a gateway, Keycloak
and observability on RHEL. It invokes the standard gateway installer and uses its
published application images. The [Terraform walkthrough](../terraform/testing-story.md)
covers infrastructure, installation, mock traffic and replacement with real providers.

## Image and transport contract

| Component | Selection | Required check |
| --- | --- | --- |
| Praxis gateway and issuer HTTPS proxy | Primary installer `PRAXIS_IMAGE`, pinned upstream `quay.io/redhat-et/praxis-ai` | Provenance, native architecture, health, routes and inference |
| MaaS API | Primary installer published digest | Verified private HTTPS; no insecure verification override |
| PriceTag Metering | Primary installer published digest | Key login, OIDC, UUID identity mapping, roles and budgets |
| Keycloak, database and observability | Upstream publisher digests in `tests/external-services/images.json` | Native architecture, private backchannels, authentication and service readiness |

Mock installation generates a temporary private MaaS certificate bundle through
`--maas-tls-self-signed`. A real-provider fresh install requires a supplied bundle;
follow the [RHEL installation guide](https://redhat-et.github.io/enmaas-docs/deploy/rhel/).
The gateway/issuer CA is generated separately on the workstation. Keep signing keys
there, use strict SSH host verification and restrict ingress to approved clients.

## Authentication and persona scope

Upstream PriceTag disables browser key login when OIDC is enabled unless
`KEY_LOGIN_ENABLED=true`. The restricted testing coordinator explicitly generates
`key_login_enabled: true` in its OIDC input because its bootstrap and benchmark
clients use that supported login path. Ordinary installer OIDC inputs remain
SSO-only by default. This option does not change inference authentication, grant
roles or provide IdP groups to key-derived sessions. Do not claim MFA enforcement
for this dual-login test deployment.

Alice's team access comes from Bob's manager relationship, with Alice's role set
to `user`. The `admin` role grants administrative access and is not the manager
role. Verify both the allowed team endpoints and denied administrative endpoints
after bootstrap; successful login alone does not qualify authorization.

## Missing gateway tracing

The currently pinned [Praxis build](https://github.com/redhat-et/praxis-ai/blob/548f61ccef002f275056982d5104dc161e886210/.github/workflows/publish-quay.yaml)
does not enable the core `otel` feature. Its
[server `opentelemetry` feature](https://github.com/redhat-et/praxis-ai/blob/548f61ccef002f275056982d5104dc161e886210/server/Cargo.toml)
forwards only to the filter crate, whose corresponding feature is empty.
Setting `OTEL_EXPORTER_OTLP_ENDPOINT` cannot add an exporter absent from the binary.
A RHEL 9.8 x86-64 isolated probe of the pinned digest confirmed the runtime warning:
OTLP export and sampling are disabled because `otel` is not enabled.

**Upstream work:** wire and test the core exporter feature, publish a compatible
image, then qualify end-to-end inference traces, sampling and sensitive-data
redaction. Mini must consume the resulting digest and enable its reviewed exporter
configuration. Until then, the coordinator reports traces as unavailable and does
not configure an inert exporter. Collector/Tempo availability is not trace coverage.

Metrics and logs remain independently testable. Praxis metrics use the gateway's
private `127.0.0.1:9902` listener; the relay shares that gateway network namespace.
Remote collector ingestion uses verified mTLS on private addresses. Runtime
queries must confirm each promised signal before declaring monitoring ready.

RHEL container events reach Loki with their service identity and redacted body.
The current parser does not extract HTTP status from application message bodies.
During a measured rate-limit phase, gateway 429 metrics were present but the
status-filtered Loki query had no matching events. Use metrics for response counts;
status-based log navigation needs reviewed structured-field extraction or producer
attributes. Keep original messages, credentials and request bodies excluded.

The RHEL coordinator currently samples **only the gateway host**. It does not
schedule the local fixture's container or PostgreSQL-engine samplers, nor sample
the issuer/observability hosts. Those resource panels remain unavailable;
PriceTag's database-pool metrics are a different, collected source. Benchmark
resource files provide separate offline evidence. See [collection coverage](monitoring.md#collection-coverage).

## Installer, CI and benchmark entry points

| Purpose | Existing entry point | Coverage boundary |
| --- | --- | --- |
| Gateway installation | `scripts/pricetag/install.py` | Primary published image pins, generated configuration and startup |
| Three RHEL hosts | `tests/external-services/services.py` | Calls the gateway installer plus existing issuer/observability helpers at one published commit |
| PR contract checks | `contracts` in [Local stack qualification](https://github.com/redhat-et/enmaas-mini/blob/main/.github/workflows/local-stack.yml) | Executes `tests/external-services/unit`, including parsing the coordinator command through the real installer |
| Mock load on RHEL | `tests/external-services/benchmark.py` via `services.py --access` | Runs against that installed gateway; does not create another application stack |
| Optional local CI runtime | `runtime` in the same workflow | Historical local fixture; not current three-host RHEL acceptance |

Keep installation commands in the Mini guides. The official documentation site
should link to this path rather than maintain another installer recipe. Changes
to image pins, generated commands or benchmarks must retain these contracts and
then pass runtime qualification on the intended platform.

## Test evidence and remaining work

- **Contract tests:** the exact coordinator gateway command must parse against the
  real installer, select its published pins and require private MaaS TLS. RHEL
  issuer proxy units must select the same upstream Praxis image.
- **Management listings:** setup and cleanup must read every user/budget page.
  The Python helper normalizes upstream pagination to complete lists and rejects
  malformed pages, repeated identities or failed page requests. Offset listings
  are not atomic snapshots; verify the selected identity again before a write.
- **Telemetry tests:** verify the split metrics port, private receiver binding,
  mTLS configuration and explicit unavailable-tracing status.
  Podman log parsing disables Kubernetes file-path metadata; files are assigned
  explicit service names and log bodies remain redacted before export. An isolated
  RHEL probe confirmed parsing without the missing-path errors produced by the
  default container parser. Full service-to-Loki delivery is a separate check.
- **Historical local runtime:** the local Podman suite still selects older source
  and experimental-image pins. Its passing results do not qualify this profile.
  Converge that fixture and its browser/signal assertions with published images.
- **RHEL acceptance:** run the existing three-host coordinator on fresh hosts;
  verify SSO login/logout, admin/manager/user boundaries, key-authenticated mock
  inference, denied requests, populated metrics/logs and benchmark reconciliation.
- **Benchmark completion:** follow the [benchmark procedure](benchmark.md), starting
  with short phases before the sustained run. Submission is not completion; inspect
  the summary, ledger reconciliation and cleanup result.

These are qualification gaps, not permission to replace upstream images with fork
builds, weaken TLS, or mark unavailable traces as a passing test.
