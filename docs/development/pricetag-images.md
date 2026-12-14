# PriceTag metering image

The installer pins the metering image published by
[redhat-et/pricetag-metering](https://github.com/redhat-et/pricetag-metering).
This repository no longer builds or publishes a metering image of its own:

| Image repository | Published by | Pinned revision |
| --- | --- | --- |
| `quay.io/redhat-et/pricetag-metering` | that repository's `publish.yaml`, on push to `main` | `20fa70499a0b02e49d0d54abae99854c77760e7c` |

The immutable pin lives in `scripts/pricetag/install.py`
(`PUBLISHED_METERING_IMAGE`, with `METERING_COMMIT` carrying the matching
source revision). It is published as `linux/amd64` only; there is no `latest`
tag and no automatic deployment update.

The pinned personal account UI identifies an impersonated user in its header,
but has no impersonation banner or return-to-administrator control. This release
uses the visible **Logout** and administrator sign-in path to leave that view;
the browser suite exercises it. Restoring a direct return control requires a
new upstream image. See the [scoped-view walkthrough](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/demo.md#3-inspect-a-users-view-through-impersonation).

MaaS is likewise not built here: the installer pins the published
`quay.io/redhat-et/enmaas-api` image from the
[maas-api repository](https://github.com/redhat-et/maas-api).

## Verified private MaaS transport

The pinned PriceTag revision includes the security hardening from
[pricetag-metering PR #170](https://github.com/redhat-et/pricetag-metering/pull/170)
and rejects unverified private HTTP MaaS validation. Deployments therefore
configure the verified HTTPS listener with `--maas-tls-bundle`; see
[private MaaS HTTPS](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/manual.md#private-maas-https).
The retired Ladas-fork build (`ce9c6c51`) has no `MAAS_API_CA_FILE` support and
is rejected when selected explicitly.

## What CI verifies here

The [image workflow](../../.github/workflows/pricetag-images.yml) only verifies
the installer's pin — it needs no registry credentials and publishes nothing:

- anonymous pulls, `linux/amd64` and the `org.opencontainers.image.revision`
  label of the whole released set, via
  `tests/pricetag/published-images.py`;
- the MaaS release contract via `tests/pricetag/maas-contract.py`;
- an isolated PostgreSQL-backed component test of the pinned metering image
  against the pinned MaaS image via `tests/pricetag/component-images.py
  --maas-tls`, covering standalone startup without Kubernetes, schema
  migrations, rejection of unauthenticated metering events and verified HTTPS
  MaaS validation.

Tests use ephemeral containers and synthetic credentials, with ports bound only
to loopback. This is a component smoke test; full gateway authentication,
quotas and performance require deployment tests.

Run the same checks locally:

```console
sudo python3 tests/pricetag/published-images.py --engine podman
maas=$(python3 scripts/ci/image_ref.py PUBLISHED_MAAS_IMAGE)
metering=$(python3 scripts/ci/image_ref.py PUBLISHED_METERING_IMAGE)
sudo python3 tests/pricetag/component-images.py \
  --maas-image "$maas" --metering-image "$metering" --maas-tls
```

## Test new source versions

`--image-mode source` still builds PriceTag locally from a
`redhat-et/pricetag-metering` checkout, using `scripts/pricetag/build-metering`
and the packaging-only `configs/pricetag/Containerfile.metering`. Update
`SOURCE_METERING_COMMIT` and the `build-metering` default together when
qualifying a new revision, and keep the deployment's expected source revisions
in sync.

```console
sudo python3 scripts/pricetag/build-metering --source /path/to/pricetag-metering \
  --revision <full-commit-sha> --tag localhost/metering:candidate
```

Base image tags remain upstream-defined and mutable, so a source revision alone
does not imply a byte-for-byte reproducible image.

Image signatures and SBOM/provenance publication are not implemented by this
repository. PostgreSQL and Praxis continue to use their existing external image
repositories.
