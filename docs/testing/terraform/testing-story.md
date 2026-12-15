# AWS infrastructure to a tested gateway

Use Terraform to prepare hosts, then follow the official gateway installation
path. Start with mock inference, inspect dashboards and accounting under load,
and replace the mock providers when the deployment is ready for real traffic.

| Layout | Installation after Terraform | Testing |
| --- | --- | --- |
| `single` | [One-node gateway quickstart](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/README.md) | [One-node performance procedure](../pricetag-perf.md) |
| `full` | [Gateway with external services](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/full-deployment.md), using the three-host coordinator below | Remote Keycloak and observability, followed by the mock benchmark |

The commands below cover `full`. Run them from one clean, reviewed checkout on
your workstation. Its exact commit must be published in the configured source
repository before the coordinator can install it on the hosts.

**Qualification:** Terraform has mocked-provider coverage. Live AWS IAM, RHEL
installation, cross-host telemetry and teardown still need verification on your
deployment. Keep ingress restricted to your workstation for this first run.

**Application profile:** the three-host coordinator uses the primary installer's
upstream-published application images. Gateway OTLP traces remain unavailable in
the pinned Praxis build. Metrics/logs and SSO require runtime checks; the older
local Podman fixture is separate historical evidence. See
[upstream-image qualification](../external-services/upstream-profile.md).

## Prerequisite: Terraform-compatible scoped AWS access

The existing [operator-role bootstrap](../external-services/operator-access.md)
creates a role and an assume-role profile, not long-lived access keys. Its policy
is for the original AWS helper and **is not compatible with this Terraform module
as shipped**:

- Network policy requires `enmaas:purpose=external-services-test`; Terraform uses `terraform-test`.
- VM policy additionally requires `ManagedBy`, `Scenario` and `ResourcePrefix` request tags; Terraform does not supply them.
- The bootstrap grants do not include the complete update and deletion lifecycle Terraform requires.

Do not create that role expecting this walkthrough to work end to end. A
Terraform-specific policy/bootstrap extension and authentication qualification are
required first, unless your administrator supplies an independently reviewed,
compatible scoped profile. A policy must cover plan/refresh, apply, updates and
destroy while rejecting other groups' resources. Mocked Terraform tests do not
validate IAM permissions. Do not use administrator credentials as a workaround.

## 1. Provision infrastructure

Follow [AWS Terraform test deployments](README.md), sections 1–2. Prepare the
nonsecret deployment input with `topology: full` and use your reviewed, scoped
AWS profile. Save the printed `DEPLOYMENT` identifier. In a new terminal,
`python3 tests/terraform/deploy.py list` lists saved deployments; set `DEPLOYMENT`
to the one you intend to manage.

After reviewing and applying the plan:

```sh
python3 tests/terraform/deploy.py info "$DEPLOYMENT"
```

You now have three hosts and their public/private addresses. Terraform does not
install applications, create an IAM role, provision RDS, register DNS or issue
public certificates. This path uses local databases and a private CA. Do not
manage these Terraform resources with the separate AWS infrastructure helper.

For `single`, use the gateway address and your SSH key in **Set the connection**
of the official quickstart, then copy the checkout. For mock testing, follow its
performance-procedure link before the interactive real-provider install step.

## 2. Continue with the official installation guide

Open [Gateway with external identity and observability](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/full-deployment.md).
Its **Test the complete layout** path uses the coordinator to install the same
gateway installer plus the testing Keycloak and observability services. The
coordinator invokes the gateway installer headlessly in mock mode. Do not also
run the one-node fresh installer on that gateway.

Prepare the guide's [host and trust prerequisites](../external-services/three-host-install.md#prepare-the-hosts-and-trust):

- Verify SSH host fingerprints independently and create the dedicated known-hosts file.
- Choose a canonical issuer hostname and configure its workstation resolution.
- Keep service-to-service traffic on the private addresses and trust the private CA explicitly.
- Use a new local TLS directory and installation-state directory.

Create `installer.json` as described in the [Terraform handoff](README.md#3-install-services).
Set its `revision` to `git rev-parse HEAD` and `source_repository` to the public
repository containing that commit. Use the fork URL while testing an unmerged
branch; use the upstream URL after merge. The file contains configuration and
paths, never private-key or provider-credential values.

Terraform supplies the host addresses. Export its service configuration instead
of manually recreating the host inventory:

```sh
SERVICES_CONFIG=$(python3 tests/terraform/deploy.py services-config "$DEPLOYMENT" \
  --options /absolute/path/installer.json) &&
python3 tests/external-services/services.py --config "$SERVICES_CONFIG"
```

This prints the offline installation plan. The handoff selects local databases
and 10,000 synthetic identities. To use a smaller population, edit only
`population_count` in the generated service configuration before installation
(allowed range: 1–10,000), then preview again. Population size is not a tested
concurrency or capacity claim.

After reviewing the hosts, images and commands:

```sh
python3 tests/external-services/services.py --config "$SERVICES_CONFIG" \
  --state "$HOME/.local/state/enmaas-services/$DEPLOYMENT" \
  --confirm "install $DEPLOYMENT" &&
python3 tests/external-services/services.py --config "$SERVICES_CONFIG" --access
```

The coordinator copies the selected commit, installs mock providers, sets up
browser personas and connects telemetry. It refuses existing deployment state;
this is a fresh-install flow, not an upgrade command. If a stage fails, inspect
its receipts and the reported failure before retrying or changing services.

## 3. Open dashboards and verify boundaries

The `--access` output contains:

| Output | Use |
| --- | --- |
| `urls` | PriceTag, observability and issuer addresses |
| `public_ca_file` | Public CA certificate to trust on the workstation |
| `browser_password_commands` | Retrieve one persona's browser password in a private terminal |
| `population_user_1` | Retrieve a test user's metadata, browser password or inference key |
| `mock_benchmark` | Verified-SSH command that runs the benchmark in the installed checkout |
| `provider_inventory`, `provider_replacement` | Commands for subsequent provider management |

Printing access information neither reveals credential values nor proves service
readiness. Retrieval commands do reveal the requested secret when executed; use
a private destination and avoid recordings. Browser passwords and inference keys
are different credentials.

Complete [security acceptance](../external-services/security-acceptance.md).
Check [monitoring dashboards](../external-services/monitoring.md) after traffic
starts. Local dashboard coverage does not prove every remote signal is present.

## 4. Run mock traffic

Copy `mock_benchmark` from the access output. It selects the recorded gateway,
verified SSH settings and root-owned checkout. First change `--duration 600` to
`--duration 10` for an installation smoke check. A short run does not qualify
capacity or the full burst/idle cycle.

Then use the original command for six ten-minute phases, plus request draining:
baseline, 20 users, concurrent streams, bursts, rate limiting and recovery.
Follow the printed systemd status/journal commands; submitting a detached run is
not evidence that it passed. Verify `summary.json`, accounting reconciliation
and `cleanup.json`. See [scenario options and completion](../external-services/benchmark.md)
and [resource reports](../external-services/report.md).

Use the RHEL runner sections for these hosts. The local streaming staircase and
multiple local generator workers are separate experiments. Remote phase markers
and cloud capacity remain qualification work, not a result of provisioning hosts.

## 5. Replace mock providers with real providers

Stop or finish the benchmark, verify cleanup and save the report. Reprint access:

```sh
python3 tests/external-services/services.py --config "$SERVICES_CONFIG" --access
```

Run the desired `provider_replacement` command in a private terminal:

- **`openai`:** replace the direct OpenAI profile with your real key.
- **`external`:** replace the compatible external profile's URLs/key and refresh its model selection.

The commands invoke the documented provider helper on the gateway with hidden
credential prompts. Use [mock-to-real replacement](../external-services/providers.md)
for individual protocols and protected-file/headless alternatives. Do not rerun
the fresh installer. Replacing one profile leaves the other unchanged.

Continue with the official management docs:

- [Providers and models](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/providers.md): inspect routes, select models and refresh the catalog.
- [Pricing](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/pricing.md): verify effective rates and discounts.
- [Users and keys](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/users.md) and [OpenCode](https://github.com/redhat-et/enmaas-docs/blob/main/docs/quickstarts/remote-gateway-pricetag/clients.md): issue/select a user key and refresh client configuration.

Users, budgets, SSO, telemetry and usage history remain. Mock history is retained
and must not be presented as real spending. The mock-only benchmark rejects real
provider routes or credentials; real-provider validation can incur charges.

## 6. Retire the deployment

Export wanted data and stop workloads. Follow [Terraform deletion](README.md#list-and-delete):
create and inspect a destroy plan, then explicitly confirm it. VM root disks are
deleted. Retain private Terraform state until deletion is verified; do not publish
state, credentials, configuration receipts or whole benchmark-result directories.
