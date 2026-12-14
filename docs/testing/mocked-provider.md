# Mock provider tests

`tests/mocked-provider.py` exercises gateway contracts without paid provider
calls. It has offline and container-based gateway suites:

```console
python3 tests/mocked-provider.py --suite offline --engine docker
python3 tests/mocked-provider.py --suite gateways --engine docker
```

The suites cover provider substitution, routing, quota behavior, shared-gateway
profiles, and error propagation. Evidence is written under `evidence/`; inspect
it before treating a run as qualification.

The [Helm Praxis qualification report](helm-praxis-alignment.md) records why
the Helm/PriceTag Praxis digest cannot currently replace the common JWT and
all-in-one defaults: the published build omits their quota filter and does not
provide a runnable ARM64 image.
