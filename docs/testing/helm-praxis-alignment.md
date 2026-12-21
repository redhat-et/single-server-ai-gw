# Helm Praxis image qualification

The PriceTag deployment already pins the Helm Praxis image. The older
all-in-one and remote JWT deployment paths use a different Praxis build.
Replacing their default globally is not qualified.

This is a separate component experiment following [PriceTag qualification
#81](https://github.com/redhat-et/single-server-ai-gw/pull/81) and [Go MaaS
qualification #82](https://github.com/redhat-et/single-server-ai-gw/pull/82).
No image default, configuration filter or enforcement behavior changes here.

## Immutable inputs

| Input | Revision |
| --- | --- |
| Mini baseline | `ef48c9b83dce8ab82357ed85de532b86788aeab3` |
| Helm inventory | `24759932ddb4ef99e0b5cbb58e87ec59333c69d4` |
| Helm Praxis source | `548f61ccef002f275056982d5104dc161e886210` |
| Common/JWT released image | `quay.io/opendatahub/praxis-experimental@sha256:227d421e963c477038a884dc51ec880c5d0afa30098ae31028ecf85e963e40d5` |
| Helm/PriceTag image | `quay.io/redhat-et/praxis-ai@sha256:240bcdaa73f4ca81a670dc0451db3072aa5190eca71f2af13c5ddfb75e49abdc` |

The canonical OCI index contains one runnable platform, `linux/amd64`, plus an
attestation manifest. It does not supply a runnable ARM64 image. Common
installation and native CI support AMD64 and ARM64, so adopting this index
as a universal default would break the architecture contract.

## Native RHEL experiment

Disposable rootful Podman containers on the existing RHEL 9.8 x86_64 AWS host
exercise the canonical image against private synthetic providers. The live
rootless PriceTag stack is unchanged. Test names, networks and loopback ports
are independently allocated.

The existing `tests/mocked-provider.py --suite gateways --engine podman` runner
was started with `PRAXIS_IMAGE` set to the canonical digest above. Its first
completed checks, unified all-in-one with Valkey and ordinary all-in-one with
memory quotas, both fail readiness. Captured gateway stderr identifies the
startup cause:

```text
fatal: unknown filter type: 'token_rate_limit'
```

The runner was interrupted during its third check once the shared startup
blocker was established. This is an interrupted experiment, not a completed
suite or a qualification of the remaining JWT, provider or feature cases.
Its disposable containers and network were explicitly removed; evidence was
archived privately. No quota filter was removed to obtain a passing result.
The focused all-in-one/memory `--case contracts` control passes with the
released experimental digest on the same host; it does not qualify the other
legacy cases or the canonical image.

A focused replay uses only synthetic inference:

```console
sudo env CONTAINER_ENGINE=podman \
  PRAXIS_IMAGE=quay.io/redhat-et/praxis-ai@sha256:240bcdaa73f4ca81a670dc0451db3072aa5190eca71f2af13c5ddfb75e49abdc \
  python3 tests/common/gateway.py --scenario all-in-one --case contracts
```

The harness already adds the newer `admin.metrics_address` listener for
`praxis-ai`. Thus even its adapted configuration cannot start; this result
does not establish compatibility of unchanged installer output.

## Source and consumer contracts

At the pinned Praxis source, `server/Cargo.toml` and `filters/Cargo.toml`
expose the existing **build-time** `token-rate-limit-filter` feature. The
publishing workflow's explicit feature list omits it; `full` includes only
non-experimental filters. This is not a runtime flag that mini can enable
inside the existing published image.

Additional common-path gates remain:

- `scripts/common/install` requires the experimental repository source label,
  UID 1001 and a native Linux image. A canonical override currently fails
  provenance validation; relaxing provenance alone cannot fix the absent filter.
- `scripts/common/verify-host` and `scripts/common/quota_status.py` use the
  legacy health/metrics listener. Production rendering lacks the test harness's
  image-family adapter.
- The Valkey ledger reader accepts only its qualified experimental digest.
  Canonical ledger compatibility has not been established.
- Switchyard and common unified routing retain their own quota semantics;
  PriceTag's metering pipeline is not a substitute for those contracts.

## Adoption gates

An opt-in build that includes `token-rate-limit-filter` may enable further
qualification. It must preserve the Helm production build's existing feature
set and behavior, and needs a published immutable artifact before adoption.
No upstream publishing default is changed by this experiment.

Before changing common defaults, qualify production-equivalent rendering,
provenance, health and metrics, native platform availability, memory and Valkey
quota admission/reconciliation, ledger persistence, JWT rejection, API streams,
provider credential isolation, Switchyard, and upgrade/rollback. The existing
AMD64/ARM64 legacy lanes must remain usable throughout that work.

The current RHEL PriceTag deployment uses the canonical Praxis and PostgreSQL
images plus locally tested PriceTag/MaaS repairs described in the linked PRs.
Those repairs still require canonical publication and digest requalification.
