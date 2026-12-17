# Standalone model registry security audit

Reviewed on 2026-12-14 against registry implementation
`aeda46e3cbd09bac10ab3b3c5d5c0926237148e8`, with base/merge base
`ef48c9b83dce8ab82357ed85de532b86788aeab3`. The original audit reproduced two findings. The follow-up implementation in this PR remediates them as described below; the feature remains a review candidate. Historical deployment evidence applies to the original revision until it is upgraded.

The evaluated deployment used a RHEL gateway baseline of
`6bd24a6f4852f393cd07e19d49ef79ac30f66fb2`, the published Praxis/MaaS/PriceTag
image pins from that baseline, and the separately installed registry checkout.
Hashes of deployed registry code, provider helpers, management client and UI
assets matched the reviewed source. Infrastructure identifiers, credentials and
raw deployment artifacts are retained privately.

## Original findings on the audited revision

### M1 — Medium: loopback service impersonation can disclose the operator bearer

Locations: [`wait_ready`](https://github.com/redhat-et/single-server-ai-gw/blob/aeda46e3cbd09bac10ab3b3c5d5c0926237148e8/scripts/pricetag/model_registry.py#L637),
[installation](https://github.com/redhat-et/single-server-ai-gw/blob/aeda46e3cbd09bac10ab3b3c5d5c0926237148e8/scripts/pricetag/model_registry.py#L679), and
[browser bearer submission](https://github.com/redhat-et/single-server-ai-gw/blob/aeda46e3cbd09bac10ab3b3c5d5c0926237148e8/scripts/pricetag/registry-web/registry.js#L8).

An unprivileged process on the gateway can bind the predictable, unprivileged
TCP port 18088 before the genuine service starts or during a restart gap.
The readiness client sends its root-protected bearer to whichever HTTP process
answers and accepts a 200 JSON response containing a `models` list. HTTP does
not authenticate the server. SSH authenticates the host but still forwards to
that host's locally impersonated endpoint. An impostor UI can similarly ask for
the token on a subsequent connection.

The reproduction ran a separate HTTP listener after dropping to UID 65534. The
unchanged deployed `wait_ready()` ran as root against the isolated ephemeral
port using a **synthetic bearer**. The unprivileged listener received that
bearer, and readiness accepted its response. The production listener was never
stopped or impersonated, and the production token was never used in this test.

A captured token authorizes privileged registry routing and pricing changes.
Exploitation requires local code execution and a suitable startup/reconnect
window; an internet-only attack was not demonstrated. No active impersonation
was observed on the evaluated deployment.

Authenticate the server as well as the operator: use a root-protected Unix-domain
socket with controlled SSH forwarding, or HTTPS with a pinned/trusted CA for both
readiness and browser use. Checking only that systemd reports the unit active
does not authenticate the HTTP responder. A readiness-only socket-owner check
does not fully protect browser connections.

Resolve this before relying on the facility to protect root-owned operator
authority from untrusted local processes. If the host intentionally trusts all
local processes as operators, record that trust decision explicitly.

### L1 — Low: slow unauthenticated headers can exhaust management request slots

Locations: [handler timeout](https://github.com/redhat-et/single-server-ai-gw/blob/aeda46e3cbd09bac10ab3b3c5d5c0926237148e8/scripts/pricetag/model_registry.py#L533) and
[connection admission](https://github.com/redhat-et/single-server-ai-gw/blob/aeda46e3cbd09bac10ab3b3c5d5c0926237148e8/scripts/pricetag/model_registry.py#L608).

The 30-second socket timeout measures idle reads rather than an absolute
request-header deadline. Header parsing precedes authentication. A client that
trickles incomplete headers can retain a slot beyond that interval.

An isolated in-memory instance used the deployed runtime, actual 30-second
timeout and 16-connection cap on an ephemeral loopback port. Sixteen
unauthenticated clients trickled incomplete headers. At 32.25 seconds a
legitimate authenticated request was rejected because all slots remained
occupied; it succeeded after those clients disconnected. The production
listener was not loaded by this test.

The connection cap correctly bounds thread creation. The remaining issue is
starvation of that pool, affecting operator management availability. Denial of
the separate inference service was not established. Enforce absolute budgets
for reading request lines, headers and bodies, alongside idle timeouts and
connection caps; cover trickled requests in regression tests.

## Controls verified

| Area | Executed evidence | Result |
| --- | --- | --- |
| Authentication | Missing/wrong/duplicate bearer, cookie-only auth, unauthenticated POST/DELETE, query tokens | Rejected |
| CSRF, CORS and rebinding | Foreign/null/wrong-port Origin, matching Origin, hostile/duplicate Host, preflight | Hostile requests rejected; no permissive CORS headers |
| Backend access | Metadata, loopback, public, DNS, unlisted private, alternate IP encoding, userinfo, path, query and IPv6 inputs; redirect/proxy tests | Rejected before production mutation |
| Parsing | Invalid/duplicate JSON, extra fields, limits/rates/types, duplicate length, transfer encoding, oversize and non-JSON bodies | Rejected; active configuration hashes unchanged |
| Browser injection | Actual UI/API in isolated Chrome with malicious model/error text and a synthetic bearer | No HTML/script creation, execution or external requests |
| Browser credentials | Password/autocomplete, cleared token field, DOM/storage/cookie/URL inspection, Disconnect and reload | No token persistence or reuse observed |
| Host protection | Actual ownership, modes, symlinks and access tests as `nobody` and `praxis-svc` | No unexpected writable code/config or readable operator/upstream/management secrets |
| Recovery | Existing failure/rollback, durability/guard and candidate-secret tests | Passed; destructive production fault tests were not repeated |

Executed totals: **42** non-destructive live API probes, **14** isolated browser
checks, and **29** existing registry tests passed. Both adverse reproductions
above succeeded in isolation. The live operator and management listeners were
loopback-only; the operator port was not publicly reachable. Final health and
registration reads confirmed the gateway remained healthy and Qwen registered.

## Remediation in this PR

- **M1:** Production registry serving and readiness now use HTTPS. Installation creates an independent root-private TLS identity for `localhost` and `127.0.0.1`, retained on reinstall. The key is not shared with the rootless gateway service. Readiness trusts only the installation-specific certificate and verifies identity before sending the operator bearer. Browser and CLI access must also verify that certificate, obtained through trusted SSH; neither plaintext access nor a generic certificate bypass is part of the supported workflow. An incomplete identity fails closed instead of silently replacing a key.
- **L1:** An absolute read deadline covers TLS negotiation, request lines, headers and request bodies, in addition to idle timeout and the connection cap. TLS handshakes run inside admitted workers, so one incomplete handshake cannot block the accept loop. The deadline ends after a complete validated request and before configuration mutation, preventing it from aborting a legitimate activation.
- **First-registration recovery:** Both automatic rollback and explicit recovery relabel only surviving files. A newly created registry state file can be deleted during restoration without making `restorecon` stop recovery before gateway restart or candidate-secret cleanup.
- **Provider refresh:** Refresh verifies/removes the registry-owned overlay, regenerates native provider routes, then reapplies the managed definitions. It retains private routes, credential references, catalogs and price mappings while continuing to reject unrelated native-chain edits and provider/registry ownership conflicts. Active provider replacement plans and activates under the same gateway lock as registry mutations and honors pending registry recovery guards.

Regression coverage includes first-registration rollback and recovery with strict missing-file relabel checks; refresh with multiple private models on external/legacy profiles and both prepared MaaS transport profiles, including private-only OpenAI routes after refresh; wrong-certificate and plaintext impersonators receiving no HTTP bearer; preserved private identity; trickled headers/bodies; bounded TLS handshakes; and a completed mutation that outlasts the read deadline. Validation passed 38 registry tests, 47 provider tests, the full 28-check offline suite with OpenSSL 3, and isolated RHEL/Python 3.9 runs. RHEL probes with the actual 30-second/16-slot settings admitted a legitimate HTTPS request after 32 seconds of trickled TLS headers; a UID65534 impersonator received a ClientHello but no synthetic bearer. A seven-check isolated Chrome HTTPS lifecycle fixture rejected a wrong certificate and exercised Connect, add, confirmed removal, re-add, storage and Disconnect. CLI unit/compiled and vet checks passed. The workstation OpenSSL 4 rejects the pre-existing expired-certificate fixtures using `-days 0`; the full suite passed with OpenSSL 3 and those fixtures passed on RHEL. Updated registry/client/docs changes must be used together. The older HTTP deployment was not upgraded during this source-fix work.

### Additional review fixes

The follow-up to head `09bc81e` adds an authenticated OpenAI chain for the first
private model on an Anthropic-only render. Existing OpenAI chains keep their
settings. Removing its last private OpenAI model restores the authenticated
unused-API chain, avoiding an invalid empty allowlist; out-of-band edits to that
chain require review before its scaffold can be retired. Overlay removal compares complete managed backend and credential
entries before removing them, so refresh rejects endpoint/credential drift.

The upstream catalog probe has a separate 15-second total connect/header/body
deadline and closes its connection before configuration writes. This deadline
does not cover gateway activation. POST handling rejects a body shorter than
its declared length even when the received prefix is valid JSON. Both rollback
paths fsync directories after unlinking newly created files; sync failure leaves
the recovery guard in place.

Management requests now use the service account's protected Podman control
channel to execute `/usr/bin/curl` inside `pricetag-metering`. The bearer and
payload travel through stdin, never command arguments or the host's impersonable
port 18087. The supported UBI minimal images supply curl; a missing executable
or unavailable runtime fails closed with no host HTTP fallback. The container
and `praxis-svc` account remain trusted authorities. This applies to registry
registration, rollback, explicit price recovery and the other management helpers.
The disposable CI demo uses a separate rootful Podman store with generated
container names. It records the metering container's immutable ID in a root-owned
`0600` regular file, `/etc/praxis-pricetag/rootful-management-container`, so
bootstrap and helper subprocesses use that protected local target. The normal
installation defaults to `praxis-svc`; it never switches runtimes after an error.
Symlinks, non-private files and non-ID targets fail closed. This fixture does not
restore a host-HTTP bearer path.

The pinned PriceTag management API has no price-row DELETE. Journals record
whether a price was absent and the compensating PUT. A failed first registration
releases its new ownership claim to `registry-unclaimed`, retaining the candidate
rates for recorded usage; a later registration, including another public alias,
can claim that row. Compensation checks the row's ownership first. Prices of
successfully registered and subsequently removed models retain their owner and
rates. Old journals without compensation metadata need operator reconciliation.

Installation copies the runtime, imported helpers, required configuration and UI
into a fresh root-controlled release under `/usr/local/lib/praxis-model-registry`.
The unit uses that release with Python isolated mode, rather than executing a
writable checkout. Every installer run stages a new release and updates the
unit, while preserving the operator token, TLS identity and registry state.

### Renew the registry TLS identity

Reinstalling deliberately preserves the certificate/key pair. Before its
365-day certificate expires, generate a new pair in a fresh root-private
directory on the gateway. In an interactive root shell reached through trusted
SSH, run:

```bash
umask 077
RENEWAL=$(mktemp -d /root/model-registry-renewal.XXXXXX)
openssl req -x509 -newkey rsa:3072 -nodes \
  -keyout "$RENEWAL/tls-key.pem" -out "$RENEWAL/tls.pem" \
  -days 365 -subj /CN=localhost \
  -addext 'subjectAltName=DNS:localhost,IP:127.0.0.1' \
  -addext 'basicConstraints=critical,CA:TRUE' \
  -addext 'keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign' \
  -addext 'extendedKeyUsage=serverAuth'
openssl x509 -in "$RENEWAL/tls.pem" -noout -dates -fingerprint -sha256
```

Stop on any failure. Before opening the tunnel or copying a certificate,
independently verify the gateway SSH host-key fingerprint through a trusted
console or administrator; a key merely saved on first contact is insufficient.
Use interactive SSH with `sudo install -m 0644` to stage **only** the new public
`tls.pem` in the login user's home, then SCP it over that verified SSH connection
and remove the staged public copy. Keep the private key on the gateway.

Before replacing the server identity, distribute the new public certificate to
every operator through this trusted path. Import it alongside the old certificate
in browser/OS trust. For CLI access, concatenate the old and new public
certificates into a protected PEM trust bundle and select it with `--ca-file`.
Verify the new fingerprint against the trusted SSH output. Retain trust in both
identities until activation and rollback checks have completed; do not bypass
certificate validation during the transition.

In the same root shell, activate the staged pair using the installed runtime
path shown in `systemctl cat model-registry.service`:

```bash
python3 -I /usr/local/lib/praxis-model-registry/release-EXAMPLE/scripts/pricetag/model_registry.py \
  renew-tls --certificate "$RENEWAL/tls.pem" --key "$RENEWAL/tls-key.pem"
```

Replace `release-EXAMPLE` with the installed release directory. Renewal validates
the matching key, server purpose, localhost/loopback names and at least seven
days of remaining validity before writes. It backs up both installed files,
restarts the registry and checks authenticated HTTPS readiness against the new
certificate. A failed restart restores the old pair and restarts again. If
interrupted, inspect the private `registry/tls-transactions/change-*/manifest.json`
and invoke the same runtime with `recover-tls --transaction /etc/praxis-pricetag/registry/tls-transactions/change-EXAMPLE/manifest.json`
to restore the previous pair and restart. Never supply a model transaction to
TLS recovery. Retain protected backups until recovery is no longer needed.

Confirm browser Connect and CLI listing with verified HTTPS after renewal, then
retire the old certificate from operator trust and protect or retire the staging
pair according to your key-retention policy. These are operator maintenance
steps; source tests do not establish that an existing deployment was renewed.

The additional fixes passed 54 registry tests, 48 provider tests and nine
management-client tests, including progressing real sockets, a real curl parser
fixture, isolated staged-runtime imports and injected activation/fsync/runtime
failures. The offline suite and strict documentation build also passed. These
checks mock the Podman execution channel and systemd; no live container
management request, deployment upgrade or production TLS renewal was exercised
in this follow-up.

## Hardening follow-ups and accepted constraints

- The HTTPS process runs as root with the default capability set and no systemd
  filesystem/privilege sandbox. Reduce its privileged surface or qualify targeted
  restrictions. A blanket hardening template can break sudo, rootless Podman/user
  namespaces, configuration writes, relabeling or recovery.
- Request logging is deliberately disabled to avoid leaking raw paths and
  credentials. Recovery journals do not provide individual operator attribution
  or authentication-failure logging. Add sanitized action/outcome/time/credential
  identifiers and per-operator credentials when individual revocation is needed.
- The current single bearer is a full-privilege root operator credential, with
  no expiry/RBAC and deliberate replacement/restart for rotation. Ordinary
  gateway user keys are a separate authority.
- Backend allowlisting constrains private IPv4 addresses, not ports or
  credential-to-origin bindings. Backend transport is HTTP. These are documented
  constraints requiring private network controls, not broader TLS support.
- Historical pricing and committed Podman secrets/backups remain for accounting
  and rollback. At head `09bc81e`, a failed Podman inspection after rollback could
  leave the candidate secret in Podman; the terminal `rolled_back` journal could
  not be retried by `recover`, so that secret required manual cleanup. This
  update tracks candidate cleanup separately (`pending`/`complete`, or `retained`
  for committed secrets), permits
  idempotent `recover --transaction MANIFEST` retries of rolled-back candidates,
  and rechecks installed unit references and pending transactions before removal.
  A runtime inspection/removal failure can still leave a secret in Podman. Retry
  once the runtime is available; if it cannot be recovered, manual cleanup is
  required after verifying active/pending references. Do not remove committed
  secrets required by backup replay. Retirement needs an explicit retention and
  rotation process.

No source fix, deployment change or real-token rotation was performed during the
audit. No remote authentication bypass, allowlist bypass, cross-origin mutation,
DOM injection or secret-file permission failure was reproduced. This does not
qualify public exposure, production load, all browsers/extensions, package or
container CVEs, OpenShift, the full gateway/metering implementation or broader
AWS IAM/network security.

References: [OWASP SSRF prevention](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html),
[OWASP CSRF prevention](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html),
and [Python HTTP server security scope](https://docs.python.org/3.9/library/http.server.html).
