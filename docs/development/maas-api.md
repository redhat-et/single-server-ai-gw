# Go MaaS API replacement qualification

This change replaces the Python key service with the public
[redhat-et/maas-api](https://github.com/redhat-et/maas-api) Go implementation.
It preserves the private API boundary, finite keys and PostgreSQL storage.

## Qualification status

The published revision
[`b169f5a`](https://github.com/redhat-et/maas-api/commit/b169f5a725c30edfb2aafaa289d3621ffaf27345)
includes the Single Server AI Gateway bulk-revoke route registration from
[maas-api #3](https://github.com/redhat-et/maas-api/pull/3) (merged as
`e6ddbc7`) and is published in the organization-owned
`quay.io/redhat-et/enmaas-api` repository
([#1](https://github.com/redhat-et/maas-api/pull/1)). The installer pins its
manifest digest `sha256:cadfb155…`; the index is amd64-only (plus an
attestation manifest). The previous candidate pin `4ac13ef` omitted
`/v1/api-keys/bulk-revoke` and must not be used.

The installer checks a non-mutating owner-scoped bulk-revoke dry-run before
bootstrapping users. A healthy `/health` endpoint alone is insufficient. The
image workflow also runs the contract test; this dependency is not skipped.

## Published-image qualification

The installer and both application CI workflows use the same immutable MaaS
image from `scripts/pricetag/install.py`. CI reads the pin through
`scripts/ci/image_ref.py`; it neither rebuilds MaaS nor applies local patches.
The contract test checks key authorization, finite lifetimes, bulk revocation,
restart persistence and database migrations. The demo workflow then exercises
the gateway API and browser flows against that image and mocked inference.

The upstream publication currently supports amd64 only. Native ARM deployment
requires a separately published and qualified image; emulated local tests do
not establish native ARM support.

RHEL installation, Quadlets, SELinux and reboot behavior remain separate from
container/CI qualification. See the [benchmark deployment checks](../testing/pricetag-management-demo.md).

## Runtime contract

| Setting | Purpose |
|---|---|
| `MAAS_DEPLOYMENT_PROFILE=enmaas` | Skip Kubernetes clients, informers and CRDs. |
| `MAAS_SUBSCRIPTION_MODE=standalone` | Issue keys without Kubernetes subscriptions. |
| `DATABASE_URL` | Protected local/external PostgreSQL connection. External TLS settings remain in the URL. |
| `TENANT_NAME=models-as-a-service` | Preserve the deployment's database tenant. |
| `MAAS_ADMIN_USERS=admin` | Administrative identity used by Metering's private key-management client. |
| `API_KEY_MAX_EXPIRATION_DAYS=90` | Preserve the maximum key lifetime. |
| `ADDRESS=0.0.0.0:8080` | Private container API, published on host loopback only. |
| `METRICS_SECURE=false` | Private HTTP metrics; no host metrics port is published. |

Our historical standalone-runtime patch is not required for Kubernetes-free
startup. This source implements that capability itself, including the merged bulk-revocation
compatibility fix.

The Go service migrates its database before serving, replacing the Python
migration one-shot. Retrying startup waits for an active service to become
healthy before restarting it; a timeout leaves its migration running. Startup still checks schema version 6, the dirty flag and
the validity of `idx_api_keys_labels_gin`. An invalid index requires operator
repair; neither startup path automatically repairs it. Back up an existing
database before changing implementations; synthetic compatibility tests do not
qualify every production database state.

## Security boundary

The API trusts identity headers from peers on the deployment's private network
and host loopback. `MAAS_ADMIN_USERS` is authorization configuration, not caller
authentication. Do not publish this API or attach unrelated containers to its
network. This change does not add service-to-service mTLS or trusted-peer CIDR
filtering. Keep the existing rootless service account, non-root container user,
read-only filesystem and dropped capabilities.

The publication is in the organization-owned `quay.io/redhat-et/enmaas-api`
repository and the index is amd64-only (plus an attestation manifest).
Additional architectures require separate publication and qualification;
changing a repository name does not create an image.

## Repeat the isolated contract test

Run from the repository root with Podman available:

```console
MAAS_IMAGE=$(python3 scripts/ci/image_ref.py PUBLISHED_MAAS_IMAGE)
podman pull "$MAAS_IMAGE" &&
python3 tests/pricetag/maas-contract.py --image "$MAAS_IMAGE" \
  --report .state/maas-contract.json
```

The test uses disposable PostgreSQL, synthetic keys and loopback-only ports.
It checks finite lifetimes, cross-user boundaries, dry-run/bulk/individual
revocation, restart persistence and schema/index state. Add `--previous-image`
with the previous Python service's digest to seed a key and verify it survives
the switch. No live deployment database is used.
