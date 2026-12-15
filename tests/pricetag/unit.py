#!/usr/bin/env python3
"""Client contracts for the authenticated unified PriceTag gateway."""
import contextlib
import copy
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts/common'))
import harness as common_harness
loader = importlib.machinery.SourceFileLoader('pricetag_harness', str(ROOT / 'scripts/pricetag/harness'))
spec = importlib.util.spec_from_loader(loader.name, loader)
client = importlib.util.module_from_spec(spec)
loader.exec_module(client)
sys.path.insert(0, str(ROOT / 'scripts/pricetag'))
import prepare
import maas_transport
network_loader = importlib.machinery.SourceFileLoader(
    'pricetag_private_network', str(ROOT / 'scripts/pricetag/private-network.py'))
network_spec = importlib.util.spec_from_loader(network_loader.name, network_loader)
private_network = importlib.util.module_from_spec(network_spec)
network_loader.exec_module(private_network)
perf_loader = importlib.machinery.SourceFileLoader('pricetag_perf', str(ROOT / 'scripts/pricetag/perf'))
perf_spec = importlib.util.spec_from_loader(perf_loader.name, perf_loader)
perf = importlib.util.module_from_spec(perf_spec)
perf_loader.exec_module(perf)
maas_loader = importlib.machinery.SourceFileLoader('pricetag_maas_key', str(ROOT / 'scripts/pricetag/maas-key'))
maas_spec = importlib.util.spec_from_loader(maas_loader.name, maas_loader)
maas_key = importlib.util.module_from_spec(maas_spec)
maas_loader.exec_module(maas_key)
external_database_loader = importlib.machinery.SourceFileLoader(
    'pricetag_external_database', str(ROOT / 'scripts/pricetag/external-database'))
external_database_spec = importlib.util.spec_from_loader(
    external_database_loader.name, external_database_loader)
external_database = importlib.util.module_from_spec(external_database_spec)
external_database_loader.exec_module(external_database)
demo_loader = importlib.machinery.SourceFileLoader('pricetag_install_demo', str(ROOT / 'scripts/pricetag/install-demo'))
demo_spec = importlib.util.spec_from_loader(demo_loader.name, demo_loader)
install_demo = importlib.util.module_from_spec(demo_spec)
demo_loader.exec_module(install_demo)


class PreparationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database_ca = Path(temporary.name)/'ca.pem'
        self.database_ca.write_text('certificate fixture\n')
        deployment = patch.object(external_database, 'DEPLOY', Path(temporary.name) / 'deployment')
        deployment.start()
        self.addCleanup(deployment.stop)

    def test_routing_requests_are_paced_without_retries(self):
        spec = importlib.util.spec_from_file_location('paced_routing', ROOT / 'tests/pricetag/rhel-routing.py')
        routing = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(routing)
        with patch.object(routing.time, 'monotonic', side_effect=[10, 10.01, 10.05, 12]), \
                patch.object(routing.time, 'sleep') as sleep:
            pace = routing.RequestPacer()
            pace.wait()
            sleep.assert_not_called()
            pace.wait()
            self.assertAlmostEqual(sleep.call_args.args[0], .04)
            pace.wait()
            self.assertEqual(sleep.call_count, 1)

    def test_routing_negative_cases_do_not_reject_legacy_or_shared_aliases(self):
        spec = importlib.util.spec_from_file_location('routing_contract', ROOT / 'tests/pricetag/rhel-routing.py')
        routing = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(routing)
        for managed in (False, True):
            _, models = prepare.mock_inputs(managed=managed)
            for model in models:
                for api in model['apis']:
                    aliases = {m['id'] for m in models if api in m['apis']}
                    body = {'model': model['id'], 'stream': True}
                    invalid = routing.invalid_bodies(body, model['model'], aliases)
                    self.assertNotIn(body, invalid)
                    self.assertIn({**body, 'model': 'unknown/model'}, invalid)
                    self.assertIn({}, invalid)
                    self.assertIn(b'{"model":', invalid)
                    self.assertEqual({**body, 'model': model['model']} in invalid,
                                     model['model'] not in aliases)
        # An upstream ID may also be another model's public alias.
        body = {'model': 'provider/model'}
        self.assertNotIn({'model': 'model'}, routing.invalid_bodies(body, 'model', {'provider/model', 'model'}))
        self.assertIn({'model': 'model'}, routing.invalid_bodies(body, 'model', {'provider/model'}))

    def test_metered_http_guards_cover_edge_and_native_listeners(self):
        original, models = prepare.mock_inputs(managed=True)
        result = prepare.render(original, models)
        for chain in result['filter_chains']:
            filters = chain['filters']
            guards = [f for f in filters if f['filter'] == 'reject_upgrade']
            if chain['name'] == 'dashboard':
                self.assertEqual(guards, [])  # Public edge rejects before proxying.
                continue
            self.assertEqual(guards, [{'filter': 'reject_upgrade', 'status': 400, 'protocols': []}])
            names = [f['filter'] for f in filters]
            self.assertLess(names.index('reject_upgrade'), names.index('load_balancer'))
            usage = [f for f in filters if f['filter'] == 'stream_usage_inject']
            self.assertEqual(len(usage), int(chain['name'] == 'openai'))
            if usage:
                self.assertEqual(usage[0]['conditions'],
                                 [{'when': {'methods': ['POST'], 'path': '/v1/chat/completions'}}])
                self.assertEqual(usage[0]['max_body_bytes'], 10485760)

    def test_praxis_health_listener_follows_the_image_source_label(self):
        original, models = prepare.mock_inputs(managed=True)
        # Older praxis-experimental images reject the split admin key, so the
        # rendered default keeps the single admin address...
        plain = prepare.render(original, models)
        self.assertEqual(plain['admin'], {'address': '127.0.0.1:9901'})
        # ...while praxis-ai images additionally get the metrics listener.
        split = prepare.render(original, models, metrics_address='127.0.0.1:9902')
        self.assertEqual(split['admin'], {'address': '127.0.0.1:9901',
                                          'metrics_address': '127.0.0.1:9902'})
        for source, expected, fork in (('https://github.com/redhat-et/praxis-ai', '127.0.0.1:9902', True),
                                       ('https://github.com/redhat-et/praxis-ai/', '127.0.0.1:9902', True),
                                       ('https://github.com/praxis-proxy/experimental', None, False)):
            with patch.object(prepare.subprocess, 'run') as inspect:
                inspect.return_value = SimpleNamespace(stdout=source + '\n')
                family = prepare.praxis_family('sha256:' + 'a' * 64)
                self.assertEqual(prepare.praxis_metrics_address(family), expected)
                self.assertEqual(prepare.praxis_body_authoritative(family), fork)
            body = prepare.gateway_quadlet_body('sha256:' + 'a' * 64, [], '', False,
                                                metrics_address=expected)
            health = next(line for line in body.splitlines() if line.startswith('HealthCmd='))
            self.assertEqual(health, 'HealthCmd=wget -qO- http://' +
                             (expected or '127.0.0.1:9901') + '/healthy')
            self.assertEqual(inspect.call_args.args[0][:3], ['podman', 'image', 'inspect'])
        # Unknown or missing source labels fail closed instead of silently
        # selecting the legacy configuration, which would drop the
        # forged-header protection from a praxis-ai-derived image.
        for source in ('', '\n', 'https://example.invalid/other-praxis\n'):
            with patch.object(prepare.subprocess, 'run', return_value=SimpleNamespace(stdout=source)):
                with self.assertRaisesRegex(ValueError, 'unrecognized Praxis image source label'):
                    prepare.praxis_family('sha256:' + 'a' * 64)
        # The same fork label gates intelligent_route's body_authoritative
        # switch: praxis-ai resolves X-Gateway-Model during the body pre-read,
        # so only the body model may select the upstream on those images.
        routes = [f for chain in plain['filter_chains'] for f in chain['filters']
                  if f['filter'] == 'intelligent_route']
        self.assertTrue(routes)
        self.assertTrue(all('body_authoritative' not in f for f in routes))
        authoritative = prepare.render(original, models, body_authoritative=True)
        routes = [f for chain in authoritative['filter_chains'] for f in chain['filters']
                  if f['filter'] == 'intelligent_route']
        self.assertTrue(all(f['body_authoritative'] is True for f in routes))

    def test_demo_fixture_cleanup_walks_both_management_users_shapes(self):
        spec = importlib.util.spec_from_file_location('demo_fixture', ROOT / 'tests/pricetag/rhel-demo-fixture.py')
        fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fixture)
        # The source-pinned metering build returns a paginated {data, has_more}
        # envelope; the walk must advance the offset by the rows received.
        pages = [{'data': [{'user_id': 'one'}, {'user_id': 'two'}], 'has_more': True},
                 {'data': [{'user_id': 'three'}], 'has_more': False}]
        requests = []

        def envelope_page(offset):
            requests.append(offset)
            return pages.pop(0)
        self.assertEqual(fixture.directory_rows(envelope_page),
                         [{'user_id': 'one'}, {'user_id': 'two'}, {'user_id': 'three'}])
        self.assertEqual(requests, [0, 2])
        # An empty page ends the walk even when has_more is still set.
        self.assertEqual(fixture.directory_rows(
            lambda offset: {'data': [], 'has_more': True}), [])
        # The published image returns a bare array in a single response.
        bare = [{'user_id': 'one'}, {'user_id': 'two'}]
        self.assertEqual(fixture.directory_rows(lambda offset: bare), bare)

    def test_alias_candidates_select_native_clusters_without_changing_models(self):
        original, models = prepare.mock_inputs(managed=True)
        result = prepare.render(original, models)
        for chain in result['filter_chains']:
            api = chain['name']
            if api not in ('openai', 'anthropic'):
                continue
            filters = chain['filters']
            self.assertNotIn('router', [f['filter'] for f in filters])
            routes = [f for f in filters if f['filter'] == 'intelligent_route']
            self.assertEqual(len(routes), 1)
            self.assertEqual(routes[0], {
                'filter': 'intelligent_route', 'local_site': 'single-server',
                'model_header': 'X-Gateway-Model', 'skip_paths': [],
                'candidates': [{'kind': 'inference_model', 'name': m['id'],
                                'site': 'single-server', 'cluster': 'mock-' + api}
                               for m in models]})
            replacements = [f['request_replace'][0] for f in filters
                            if f['filter'] == 'json_body' and 'request_replace' in f]
            self.assertEqual(replacements, [{'pointer': '/model', 'value': m['model']}
                                            for m in models])
            names = [f['filter'] for f in filters]
            for guard in ('api_key_auth', 'identity_header_guard', 'model_access'):
                self.assertLess(names.index(guard), names.index('intelligent_route'))
            self.assertLess(names.index('intelligent_route'), names.index('credential_injection'))
            self.assertLess(names.index('external_metering'), names.index('load_balancer'))

    def test_same_upstream_model_on_two_providers_keeps_distinct_candidates(self):
        from demo_config import native_inputs
        document = {'providers': [
            {'name': name, 'urls': {'openai': 'https://' + name + '.example/v1'},
             'messages_auth': 'x-api-key'} for name in ('first', 'second')]}
        models = [{'id': name + '/shared', 'provider': name, 'model': 'shared',
                   'apis': ['openai'], 'context': 32768, 'output': 4096}
                  for name in ('first', 'second')]
        result = prepare.render(native_inputs(document), models)
        chain = next(c for c in result['filter_chains'] if c['name'] == 'openai')
        route = next(f for f in chain['filters'] if f['filter'] == 'intelligent_route')
        self.assertEqual([(c['name'], c['cluster']) for c in route['candidates']],
                         [('first/shared', 'first-openai'), ('second/shared', 'second-openai')])
        credentials = next(f for f in chain['filters'] if f['filter'] == 'credential_injection')
        self.assertEqual([(c['name'], c['env_var']) for c in credentials['clusters']],
                         [('first-openai', 'CUSTOM_FIRST_API_KEY'), ('second-openai', 'CUSTOM_SECOND_API_KEY')])
        access = next(f for f in chain['filters'] if f['filter'] == 'model_access')
        self.assertEqual(access['models'], ['shared'])

    def test_demo_installer_plan_and_input_validation(self):
        command = [sys.executable, str(ROOT / 'scripts/pricetag/install-demo'), '--plan',
                   '--hostname', 'gateway.example']
        for component in ('praxis', 'maas', 'metering'):
            command += ['--' + component + '-image', 'sha256:' + 'a' * 64]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('synthetic providers', result.stdout)
        command[4] = 'https://invalid.example/path'
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)

    def test_demo_installer_requires_maas_tls_before_host_access(self):
        command = [sys.executable, str(ROOT / 'scripts/pricetag/install-demo'),
                   '--hostname', 'gateway.example']
        for component in ('praxis', 'maas', 'metering'):
            command += ['--' + component + '-image', 'sha256:' + 'a' * 64]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('--maas-tls-bundle is required', result.stderr)

    def test_demo_installer_passes_validated_maas_bundle_to_preparation(self):
        with tempfile.TemporaryDirectory() as temporary:
            bundle = Path(temporary) / 'maas-tls'
            argv = ['install-demo', '--hostname', 'gateway.example', '--maas-tls-bundle', str(bundle)]
            for component in ('praxis', 'maas', 'metering'):
                argv += ['--' + component + '-image', 'sha256:' + 'a' * 64]
            commands = []
            def host_command(command, **kwargs):
                commands.append(list(map(str, command)))
                return SimpleNamespace(returncode=1 if 'exists' in command else 0)
            def demo_path(value):
                if str(value) == '/etc/containers/systemd/users':
                    return Path(temporary) / 'units'
                return Path(value)
            with patch.object(sys, 'argv', argv), patch.object(install_demo, 'preflight'), \
                    patch.object(install_demo, 'validate_private_bundle'), \
                    patch.object(install_demo, 'validate_maas_bundle'), \
                    patch.object(install_demo, 'Path', side_effect=demo_path), \
                    patch.object(install_demo, 'INPUTS', Path(temporary) / 'inputs'), \
                    patch.object(install_demo, 'service_prefix', return_value=['service-user']), \
                    patch.object(install_demo, 'import_image', return_value='sha256:' + 'a' * 64), \
                    patch('pwd.getpwnam', return_value=SimpleNamespace(pw_uid=995)), \
                    patch.object(subprocess, 'run', side_effect=host_command), \
                    patch.object(os, 'umask'), contextlib.redirect_stdout(io.StringIO()):
                install_demo.main()
            preparation = next(c for c in commands if str(ROOT / 'scripts/pricetag/prepare.py') in c)
            self.assertEqual(preparation[preparation.index('--maas-tls-bundle') + 1], str(bundle))


    def test_managed_mock_supports_authenticated_ui_routes(self):
        original, models = prepare.mock_inputs(managed=True)
        self.assertEqual([m['id'] for m in models], ['mock/fixture', 'mock/demo-cheap'])
        self.assertTrue(all(m['provider'] == 'mock' for m in models))
        result = prepare.render(original, models)
        for chain in result['filter_chains']:
            if chain['name'] not in ('openai', 'anthropic'):
                continue
            injection = next(f for f in chain['filters'] if f['filter'] == 'credential_injection')
            self.assertEqual(injection['clusters'][0]['env_var'], 'CUSTOM_MOCK_API_KEY')
            self.assertNotIn('synthetic-anthropic', json.dumps(result))


    def test_access_policy_checks_rewritten_model_and_routes_require_alias(self):
        original, models = prepare.mock_inputs()
        models[0]['id'] = 'mock/fixture'
        result = prepare.render(original, models)
        for chain in result['filter_chains']:
            if chain['name'] not in ('openai', 'anthropic'):
                continue
            access = next(f for f in chain['filters'] if f['filter'] == 'model_access')
            self.assertEqual(access['models'], ['fixture'])
            rejection = next(f for f in chain['filters'] if f.get('body') == 'Unknown model')
            self.assertEqual(rejection['conditions'],
                             [{'unless': {'headers': {'X-Gateway-Model': 'mock/fixture'}}}])

    def test_admission_checks_the_requested_model(self):
        original, models = prepare.mock_inputs()
        result = prepare.render(original, models)
        for chain in result['filter_chains']:
            if chain['name'] in ('openai', 'anthropic'):
                metering = next(f for f in chain['filters'] if f['filter'] == 'external_metering')
                self.assertTrue(metering['model_policy_check'])
                self.assertFalse(metering['fail_open'])

    def test_admin_model_suggestions_use_dashboard_boundary(self):
        original, models = prepare.mock_inputs()
        result = prepare.render(original, models)
        edge = next(c for c in result['filter_chains'] if c['name'] == 'edge')
        guard = next(f for f in edge['filters'] if f.get('body') == 'Route not available')
        self.assertIn({'unless': {'path': '/api/v1/admin/models'}}, guard['conditions'])
        router = next(f for f in edge['filters'] if f['filter'] == 'router')
        self.assertIn({'path': '/api/v1/admin/models', 'cluster': 'dashboard'}, router['routes'])

    def test_upstream_personal_and_admin_chart_routes_are_explicit(self):
        original, models = prepare.mock_inputs()
        edge = next(c for c in prepare.render(original, models)['filter_chains'] if c['name'] == 'edge')
        routes = next(f for f in edge['filters'] if f['filter'] == 'router')['routes']
        guard = next(f for f in edge['filters'] if f.get('body') == 'Route not available')
        for path in ('/account', '/api/v1/me/keys', '/api/v1/me/usage/summary',
                     '/api/v1/me/usage/models', '/api/v1/me/usage/recent',
                     '/api/v1/dashboard/geo', '/api/v1/dashboard/cost-centers'):
            self.assertIn({'path': path, 'cluster': 'dashboard'}, routes)
            self.assertIn({'unless': {'path': path}}, guard['conditions'])
        self.assertNotIn({'path_prefix': '/api/v1/', 'cluster': 'dashboard'}, routes)

    def test_pricing_management_routes_use_dashboard_authentication(self):
        original, models = prepare.mock_inputs()
        result = prepare.render(original, models)
        edge = next(c for c in result['filter_chains'] if c['name'] == 'edge')
        router = next(f for f in edge['filters'] if f['filter'] == 'router')
        guard = next(f for f in edge['filters'] if f.get('body') == 'Route not available')
        for path in ('/api/v1/admin/pricing-discounts', '/api/v1/admin/pricing/refresh',
                     '/api/v1/admin/pricing/reprice', '/admin/impersonate'):
            self.assertIn({'path': path, 'cluster': 'dashboard'}, router['routes'])
            self.assertIn({'unless': {'path': path}}, guard['conditions'])
        self.assertIn({'path_prefix': '/api/v1/admin/pricing/reprice/', 'cluster': 'dashboard'}, router['routes'])
        self.assertNotIn({'path_prefix': '/api/v1/admin/', 'cluster': 'dashboard'}, router['routes'])

    def test_admin_console_key_and_policy_routes_use_dashboard_authentication(self):
        # The metering admin console reaches these two tabs through the
        # dashboard chain: /admin/keys renders "User keys" and
        # /admin/dashboard-policies renders the country/legacy restrictions.
        # The console only lists keys; personal create and revoke use
        # /api/v1/me/keys, so the admin inventory is GET-only. Both are served
        # by the pinned metering image, so the edge allowlist must not answer
        # them with its own "Route not available".
        original, models = prepare.mock_inputs()
        result = prepare.render(original, models)
        edge = next(c for c in result['filter_chains'] if c['name'] == 'edge')
        router = next(f for f in edge['filters'] if f['filter'] == 'router')
        guard = next(f for f in edge['filters'] if f.get('body') == 'Route not available')
        self.assertIn({'path': '/api/v1/admin/keys', 'cluster': 'dashboard'}, router['routes'])
        self.assertIn({'unless': {'path': '/api/v1/admin/keys', 'methods': ['GET']}},
                      guard['conditions'])
        self.assertIn({'path': '/api/v1/admin/dashboard-policies', 'cluster': 'dashboard'},
                      router['routes'])
        self.assertIn({'unless': {'path': '/api/v1/admin/dashboard-policies'}},
                      guard['conditions'])
        self.assertIn({'path_prefix': '/api/v1/admin/dashboard-policies/', 'cluster': 'dashboard'},
                      router['routes'])
        self.assertIn({'unless': {'path_prefix': '/api/v1/admin/dashboard-policies/'}},
                      guard['conditions'])
        self.assertNotIn({'path_prefix': '/api/v1/admin/keys/', 'cluster': 'dashboard'},
                         router['routes'])
        self.assertNotIn({'path_prefix': '/api/v1/admin/', 'cluster': 'dashboard'}, router['routes'])

    def test_model_access_admin_api_uses_dashboard_authentication(self):
        # The console's Model access, People & service identities and Over
        # limit panels call the tenant model-access API under /api/v2. With the
        # prefix allowed, metering answers roles, subjects, cost-centers,
        # catalog and over-limit; without it the edge guard 404s the whole tab.
        original, models = prepare.mock_inputs()
        result = prepare.render(original, models)
        edge = next(c for c in result['filter_chains'] if c['name'] == 'edge')
        router = next(f for f in edge['filters'] if f['filter'] == 'router')
        guard = next(f for f in edge['filters'] if f.get('body') == 'Route not available')
        self.assertIn({'path_prefix': '/api/v2/tenants/', 'cluster': 'dashboard'}, router['routes'])
        self.assertIn({'unless': {'path_prefix': '/api/v2/tenants/'}}, guard['conditions'])

    def test_postgres_bootstrap_is_idempotent_and_quotes_generated_passwords(self):
        sql = prepare.postgres_bootstrap("metering'pw", 'maas-pw')
        self.assertEqual(sql.count('\\gexec'), 4)
        self.assertIn("metering''pw", sql)
        self.assertIn("ALTER ROLE metering LOGIN PASSWORD 'metering''pw'", sql)
        self.assertIn("ALTER ROLE maas LOGIN PASSWORD 'maas-pw'", sql)
        self.assertIn("rolname='metering'", sql)
        self.assertIn("datname='maas'", sql)

    def test_external_database_rejects_encryption_without_identity_verification(self):
        for mode in ('require', 'prefer', 'allow', 'disable', 'verify-ca'):
            url = 'postgresql://maas:secret@db.example:5432/maas?sslmode=' + mode
            with self.assertRaisesRegex(ValueError, 'verify-full'):
                prepare.validate_external_database_url(url, ca_required=False)

    def test_external_database_urls_require_complete_secure_connections(self):
        valid = 'postgresql://maas:secret@db.example:5432/maas?sslmode=verify-full'
        parsed = prepare.validate_external_database_url(valid, self.database_ca)
        self.assertEqual((parsed['host'], parsed['port'], parsed['database']), ('db.example', 5432, 'maas'))
        for invalid in (
                'postgres://maas:secret@db.example:5432/maas?sslmode=disable',
                'postgresql://maas:secret@db.example:5432/maas',
                'postgresql://maas@db.example:5432/maas?sslmode=verify-full',
                'mysql://maas:secret@db.example:5432/maas?sslmode=verify-full'):
            with self.assertRaises(ValueError):
                prepare.validate_external_database_url(invalid)

    def test_external_database_environment_and_application_url_are_derived_safely(self):
        url = ('postgresql://maas:p%40ss%2Fword@db.example:5432/maas'
               '?sslmode=verify-full&connect_timeout=3&application_name=test')
        environment = prepare.external_client_environment(url, 'maas', False)
        self.assertEqual(environment, {
            'PGHOST': 'db.example', 'PGPORT': '5432', 'PGUSER': 'maas',
            'PGDATABASE': 'maas', 'PGSSLMODE': 'verify-full',
            'PGCONNECT_TIMEOUT': '3'})
        self.assertEqual(prepare.external_password_file('p@ss word'),
                         "export PGPASSWORD='p@ss word'\n")
        rendered = prepare.external_application_url(url, False)
        self.assertIn('p%40ss%2Fword@db.example:5432/maas', rendered)
        self.assertIn('application_name=test', rendered)
        self.assertIn('connect_timeout=3', rendered)

    def test_external_database_url_rejects_target_and_credential_query_overrides(self):
        url = ('postgresql://maas:secret@db.example:5432/maas'
               '?sslmode=verify-full&host=other.example&user=other&dbname=other')
        with self.assertRaisesRegex(ValueError, 'unsupported query parameters'):
            prepare.validate_external_database_url(url, self.database_ca)

    def test_external_database_url_rejects_duplicates_and_encoded_control_characters(self):
        base = 'postgresql://maas:secret@db.example:5432/maas?sslmode=verify-full'
        for suffix in ('&sslmode=verify-full', '&sslmode=verify-full&sslmode=verify-full'):
            with self.assertRaisesRegex(ValueError, 'repeat query parameters'):
                prepare.validate_external_database_url(base + suffix)
        for url in (
                'postgresql://maas:sec%0Aret@db.example:5432/maas?sslmode=verify-full',
                'postgresql://maas:secret@db.example:5432/maas?sslmode=verify-full&application_name=ba%0Ad'):
            with self.assertRaisesRegex(ValueError, 'control characters'):
                prepare.validate_external_database_url(url, self.database_ca)

    def test_external_database_url_validates_hostaddr_and_connection_timeout(self):
        base = 'postgresql://maas:secret@db.example:5432/maas?sslmode=verify-full'
        for query in ('hostaddr=db.example', 'connect_timeout=0', 'connect_timeout=31',
                      'connect_timeout=three'):
            with self.assertRaises(ValueError):
                prepare.validate_external_database_url(base + '&' + query)
        parsed = prepare.validate_external_database_url(base + '&hostaddr=10.0.0.8&connect_timeout=5', self.database_ca)
        self.assertEqual(parsed['hostaddr'], '10.0.0.8')
        self.assertEqual(parsed['connect_timeout'], '5')

    def test_external_database_hostaddr_controls_helper_connections(self):
        url = 'postgresql://maas:secret@db.example:5432/maas?sslmode=verify-full&hostaddr=10.0.0.8'
        parsed = prepare.validate_external_database_url(url, self.database_ca)
        self.assertEqual(parsed['hostaddr'], '10.0.0.8')
        self.assertEqual(prepare.external_database_server(parsed), ('10.0.0.8', 5432))
        environment = prepare.external_client_environment(url, 'maas', False)
        self.assertEqual(environment['PGHOST'], 'db.example')
        self.assertEqual(environment['PGHOSTADDR'], '10.0.0.8')

    def test_external_database_urls_must_use_the_same_effective_server(self):
        maas = 'postgresql://maas:secret@10.0.0.8:5432/maas?sslmode=verify-full'
        metering = 'postgresql://metering:secret@db.example:5432/metering?sslmode=verify-full&hostaddr=10.0.0.9'
        with self.assertRaisesRegex(ValueError, 'external maas URL must not use hostaddr'):
            prepare.validate_external_database_urls(
                maas.replace('10.0.0.8', 'db.example') + '&hostaddr=10.0.0.8', metering, self.database_ca)
        with self.assertRaisesRegex(ValueError, 'same effective database server'):
            prepare.validate_external_database_urls(maas, metering, self.database_ca)
        metering_matching = metering.replace('hostaddr=10.0.0.9', 'hostaddr=10.0.0.8')
        matching = prepare.validate_external_database_urls(
            maas, metering_matching, self.database_ca)
        self.assertEqual(prepare.external_database_server(matching['maas']),
                         prepare.external_database_server(matching['metering']))

    def test_external_database_urls_require_matching_component_targets(self):
        maas = 'postgresql://maas:secret@db.example:5432/maas?sslmode=verify-full'
        metering = 'postgresql://metering:secret@db.example:5432/metering?sslmode=verify-full'
        with self.assertRaisesRegex(ValueError, 'external metering URL must target'):
            prepare.validate_external_database_urls(
                maas, metering.replace('/metering?', '/maas?'), self.database_ca)
        with self.assertRaisesRegex(ValueError, 'external metering URL must target'):
            prepare.validate_external_database_urls(
                maas, metering.replace('metering:', 'maas:'), self.database_ca)

    def test_external_application_url_normalizes_sslmode_case(self):
        rendered = prepare.external_application_url(
            'postgresql://maas:secret@db.example:5432/maas?sslmode=VERIFY-FULL', False)
        self.assertIn('sslmode=verify-full', rendered)

    def test_external_database_urls_are_validated_before_output_directories(self):
        source = prepare.__file__
        text = Path(source).read_text()
        validation = text.index('external_database = None')
        output = text.index('args.admin_directory.mkdir')
        self.assertLess(validation, output)

    def test_external_database_certificate_mode_requires_matching_ca_configuration(self):
        url = 'postgresql://maas:secret@db.example:5432/maas?sslmode=verify-full'
        with self.assertRaises(ValueError):
            prepare.validate_external_database_url(url)
        with tempfile.TemporaryDirectory() as directory:
            certificate = Path(directory) / 'ca.crt'
            certificate.write_text('certificate fixture\n')
            parsed = prepare.validate_external_database_url(url, certificate)
            self.assertEqual(parsed['sslmode'], 'verify-full')
        require_url = 'postgresql://maas:secret@db.example:5432/maas?sslmode=require'
        with self.assertRaises(ValueError):
            prepare.validate_external_database_url(require_url, certificate)

    def test_external_database_client_command_uses_private_env_file(self):
        with patch.object(external_database, 'service_prefix', return_value=['sudo']):
            command = external_database.client_command(Path('/etc/praxis-pricetag/external-maas-db.env'))
        self.assertIn('--env-file', command)
        self.assertIn('/etc/praxis-pricetag/external-maas-db.password:/run/secrets/external-db-password:ro', command)
        rendered_command = ' '.join(map(str, command))
        self.assertNotIn('PGPASSWORD=', rendered_command)
        self.assertNotIn('p@ss/word', rendered_command)
        self.assertIn('--pull=never', command)
        self.assertTrue(command[command.index('--name') + 1].startswith('pricetag-external-check-'))

    def test_external_database_client_reads_protected_password_as_service_group(self):
        # The image's postgres account cannot read the 0640 root:service-group
        # password file; the ephemeral client must select the mapped service
        # group instead of inheriting the image default group, and must never
        # reach the file through DAC-override capabilities.
        with patch.object(external_database, 'service_prefix', return_value=['sudo']):
            command = external_database.client_command(Path('/etc/praxis-pricetag/external-maas-db.env'))
        self.assertIn('--user', command)
        self.assertEqual(command[command.index('--user') + 1], '999:0')
        self.assertIn('--cap-drop=DAC_OVERRIDE', command)
        self.assertIn('--cap-drop=DAC_READ_SEARCH', command)

    def test_external_database_client_runs_outside_inaccessible_checkout(self):
        result = type('Result', (), {'stdout': '1\n'})()
        with tempfile.TemporaryDirectory() as directory:
            environment_file = Path(directory) / 'external-maas-db.env'
            environment_file.write_text('PGCONNECT_TIMEOUT=3\n')
            with patch.object(external_database, 'service_prefix', return_value=['sudo']), \
                patch.object(external_database.subprocess, 'run', return_value=result) as execute:
                self.assertEqual(external_database.psql(environment_file), '1')
            self.assertEqual(execute.call_args.kwargs['cwd'], '/tmp')
            self.assertEqual(execute.call_args.kwargs['timeout'], 13)

    def test_external_database_timeout_cleans_up_client_container_without_credentials(self):
        timeout = external_database.subprocess.TimeoutExpired(['safe-command'], 13)
        with patch.object(external_database, 'connection_timeout', return_value=3), \
                patch.object(external_database, 'service_prefix', return_value=['sudo']), \
                patch.object(external_database.subprocess, 'run',
                             side_effect=[timeout, type('Result', (), {'returncode': 0})()]) as execute:
            with self.assertRaisesRegex(RuntimeError, 'timed out after 13 seconds'):
                external_database.psql(Path('/etc/praxis-pricetag/external-maas-db.env'))
        first_command = execute.call_args_list[0].args[0]
        container_name = first_command[first_command.index('--name') + 1]
        self.assertTrue(container_name.startswith('pricetag-external-check-'))
        self.assertEqual(execute.call_args_list[1].args[0],
                         ['sudo', 'podman', 'rm', '-f', container_name])

    def test_unmanaged_mock_provider_supports_capacity_backlog(self):
        source = (ROOT / 'tests/pricetag/provider.py').read_text()
        self.assertIn("if managed else Provider(host='0.0.0.0', local=True, request_backlog=512)", source)

    def test_gateway_quadlet_keeps_required_lines_without_provider_secrets(self):
        body = prepare.gateway_quadlet_body('sha256:' + 'a' * 64, [], 'Volume=/tmp/pricetag-fixture:/etc/praxis:ro,Z\n', True)
        for required in ('Image=sha256:', 'Pull=never', 'NetworkAlias=pricetag-gateway',
                         'Secret=pricetag-m2m,', 'PublishPort=0.0.0.0:8443:8443',
                         'Network=pricetag-mock.network', 'Volume=/tmp/pricetag-fixture:/etc/praxis:ro,Z',
                         'Exec=-c /etc/praxis/gateway.json'):
            self.assertIn(required, body)
        with_secret = prepare.gateway_quadlet_body('sha256:' + 'a' * 64,
            ['Secret=openai-key,type=env,target=OPENAI_API_KEY'], '', False)
        self.assertIn('Secret=openai-key,type=env,target=OPENAI_API_KEY', with_secret)
        self.assertNotIn('Network=pricetag-mock.network', with_secret)

    def test_static_addresses_are_assigned_to_required_service_units(self):
        fixture = [{'subnets': [{'subnet': '10.77.0.0/24', 'gateway': '10.77.0.1'}],
                    'containers': {'a': {'name': 'pricetag-gateway',
                                         'interfaces': {'eth0': {'subnets': [
                                             {'ipnet': '10.77.0.10/24'}]}}},
                                   'b': {'name': 'pricetag-metering',
                                         'interfaces': {'eth0': {'subnets': [
                                             {'ipnet': '10.77.0.11/24'}]}}}}}]
        addresses = private_network.service_addresses(fixture)
        self.assertEqual(addresses, {'maas': '10.77.0.12', 'gateway': '10.77.0.10',
                                     'metering': '10.77.0.11', 'migrate': '10.77.0.13'})
        with tempfile.TemporaryDirectory() as directory:
            maas = Path(directory) / 'maas.container'
            gateway = Path(directory) / 'gateway.container'
            metering = Path(directory) / 'metering.container'
            maas.write_text('[Container]\nIP=10.77.0.9\n')
            gateway.write_text('[Container]\nNetwork=pricetag.network\nNetwork=pricetag-mock.network\n')
            metering.write_text('[Container]\nNetwork=pricetag.network\n')
            private_network.configure_units(maas, gateway, metering, addresses)
            self.assertIn('IP=10.77.0.12', maas.read_text())
            self.assertNotIn('IP=10.77.0.9', maas.read_text())
            self.assertIn('Network=pricetag.network:ip=10.77.0.10', gateway.read_text())
            self.assertIn('Network=pricetag.network:ip=10.77.0.11', metering.read_text())

    def test_service_addresses_avoid_other_containers(self):
        fixture = [{'subnets': [{'subnet': '10.77.0.0/24', 'gateway': '10.77.0.1'}],
                    'containers': {'a': {'name': 'other', 'interfaces': {'eth0': {'subnets': [
                        {'ipnet': '10.77.0.10/24'}]}}}}}]
        self.assertEqual(private_network.service_addresses(fixture),
                         {'maas': '10.77.0.11', 'gateway': '10.77.0.12',
                          'metering': '10.77.0.13', 'migrate': '10.77.0.14'})

    def test_mock_deployment_has_native_routes_and_no_provider_credentials(self):
        original, models = prepare.mock_inputs()
        rendered = prepare.render(original, models)
        self.assertEqual(models[0]['id'], 'fixture')
        serialized = json.dumps(rendered)
        self.assertIn('api_key_auth', serialized)
        self.assertIn('external_metering', serialized)
        self.assertNotIn('manual_jwt', serialized)
        self.assertNotIn('M2M_SHARED_SECRET', serialized)
        self.assertNotIn('token_rate_limit', serialized)

    def test_gateway_auth_meters_with_secret_and_separates_native_api_keys(self):
        original, models = prepare.mock_inputs()
        rendered = prepare.render(original, models)
        chains = {chain['name']: chain['filters'] for chain in rendered['filter_chains']}
        for name, header in (('openai', 'authorization'), ('anthropic', 'x-api-key')):
            auth = next(f for f in chains[name] if f['filter'] == 'api_key_auth')
            self.assertEqual(auth['token_header'], header)
            self.assertEqual(auth['cache_ttl_seconds'], 0)
            meter = next(f for f in chains[name] if f['filter'] == 'external_metering')
            self.assertEqual(meter['internal_auth_file'], '/run/secrets/pricetag-m2m')
            self.assertFalse(meter['fail_open'])
        edge = next(f for f in chains['edge'] if f['filter'] == 'router')
        routes = {route['path']: route['cluster'] for route in edge['routes'] if 'path' in route}
        self.assertEqual(routes['/v1/messages'], 'authenticated-anthropic')
        self.assertEqual(routes['/v1/responses'], 'authenticated-openai')
        self.assertTrue(models)

    def test_single_api_keeps_other_api_authenticated_and_disabled(self):
        for enabled in ('openai', 'anthropic'):
            with self.subTest(enabled=enabled):
                original, models = prepare.mock_inputs()
                for model in models:
                    model['apis'] = [enabled]
                rendered = prepare.render(original, models)
                chains = {c['name']: c['filters'] for c in rendered['filter_chains']}
                for api in ('openai', 'anthropic'):
                    filters = chains[api]
                    self.assertEqual(filters[0]['filter'], 'api_key_auth')
                    access = [f for f in filters if f['filter'] == 'model_access']
                    if api == enabled:
                        self.assertEqual(access[0]['models'], [m['id'] for m in models])
                    else:
                        self.assertEqual(access, [])
                        self.assertEqual(filters[-1]['filter'], 'static_response')
                        self.assertEqual(filters[-1]['status'], 404)
                        self.assertTrue(any(f['filter'] == 'static_response' and
                                            f.get('status') == 404 and not f.get('conditions')
                                            for f in filters))
                        self.assertFalse(any(f['filter'] in ('router', 'intelligent_route', 'load_balancer', 'external_metering')
                                             for f in filters))

    def test_internal_model_headers_survive_router_selection_then_are_removed_before_upstream(self):
        original, models = prepare.mock_inputs()
        rendered = prepare.render(original, models)
        for chain in (c for c in rendered['filter_chains'] if c['name'] in ('openai', 'anthropic')):
            names = [item['filter'] for item in chain['filters']]
            self.assertLess(names.index('intelligent_route'), names.index('headers'))
            self.assertLess(names.index('headers'), names.index('load_balancer'))

    def test_vllm_only_excludes_cloud_routes_and_credentials_without_mutating_source(self):
        original = {'filter_chains': [{'name': api, 'filters': [
            {'filter': 'headers', 'request_remove': ['Authorization']},
            {'filter': 'credential_injection', 'clusters': [{'name': 'openai', 'env_var': 'OPENAI_API_KEY'}]},
            {'filter': 'load_balancer', 'clusters': [
                {'name': 'vllm', 'endpoints': ['vllm:8000']},
                {'name': 'openai', 'endpoints': ['api.openai.com:443']}]}]}
            for api in ('openai', 'anthropic')]}
        models = [{'id': 'local/model', 'provider': 'vllm'}, {'id': 'cloud/model', 'provider': 'openai'}]
        saved = copy.deepcopy(original)
        selected, catalog = prepare.vllm_only(original, models)
        self.assertEqual(original, saved)
        self.assertEqual(catalog, [models[0]])
        for chain in selected['filter_chains']:
            self.assertFalse(any(f['filter'] == 'credential_injection' for f in chain['filters']))
            clusters = next(f['clusters'] for f in chain['filters'] if f['filter'] == 'load_balancer')
            self.assertEqual([c['name'] for c in clusters], ['vllm'])

    def test_vllm_only_requires_a_local_model(self):
        with self.assertRaisesRegex(ValueError, 'vLLM'):
            prepare.vllm_only({'filter_chains': []}, [])


class PerformanceTest(unittest.TestCase):
    def test_stream_must_finish_and_report_expected_usage(self):
        usage = {'usage': {'prompt_tokens': 2, 'completion_tokens': 3, 'total_tokens': 5}}
        frame = b'data: ' + json.dumps(usage).encode() + b'\n\n'
        self.assertFalse(perf.valid_reply(frame, True))
        self.assertTrue(perf.valid_reply(frame + b'data: [DONE]\n\n', True))
        self.assertFalse(perf.valid_reply(b'data: [DONE]\n\n', True))
        self.assertTrue(perf.valid_reply(json.dumps(usage).encode(), False))

    def test_percentiles_use_nearest_rank_and_handle_empty_samples(self):
        self.assertEqual(perf.percentile([4, 2, 3, 1], .5), 2)
        self.assertEqual(perf.percentile([4, 2, 3, 1], .95), 4)
        self.assertIsNone(perf.percentile([], .95))


class MaaSKeyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        deployment = patch.object(maas_transport, 'DEPLOY', Path(temporary.name) / 'deployment')
        deployment.start()
        self.addCleanup(deployment.stop)

    def test_create_uses_subject_headers_and_writes_one_time_key_privately(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'alice.key'
            request_seen = []

            def reply(request, timeout):
                request_seen.append(request)
                return io.BytesIO(json.dumps({'id': 'key-1', 'name': 'inference',
                    'key': 'sk-oai-once', 'expiresAt': '2030-01-01T00:00:00Z'}).encode())

            stdout = io.StringIO()
            argv = ['maas-key', 'create', '--subject', 'alice', '--name', 'inference',
                    '--url', 'http://127.0.0.1:18086', '--output', str(output)]
            with patch.object(sys, 'argv', argv), \
                 patch.object(maas_key.urllib.request, 'build_opener', return_value=SimpleNamespace(open=reply)), \
                 contextlib.redirect_stdout(stdout):
                maas_key.main()
            self.assertEqual(request_seen[0].full_url, 'http://127.0.0.1:18086/v1/api-keys')
            self.assertEqual(request_seen[0].get_header('X-maas-username'), 'alice')
            self.assertEqual(json.loads(request_seen[0].get_header('X-maas-group')),
                             ['system:authenticated'])
            self.assertEqual(json.loads(request_seen[0].data), {'name': 'inference', 'expiresIn': '90d'})
            self.assertEqual(output.read_text(), 'sk-oai-once\n')
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertNotIn('sk-oai-once', stdout.getvalue())

    def test_rotate_saves_replacement_before_revoking_previous_key(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'alice-next.key'
            events = []
            replies = [
                {'data': [{'id': 'old-key', 'name': 'inference'}]},
                {'id': 'new-key', 'name': 'inference', 'key': 'sk-oai-next',
                 'expiresAt': '2030-01-01T00:00:00Z'},
                {'id': 'old-key', 'status': 'revoked'},
            ]

            def reply(request, timeout):
                events.append((request.method, request.full_url))
                return io.BytesIO(json.dumps(replies.pop(0)).encode())

            argv = ['maas-key', 'rotate', '--subject', 'alice', '--name', 'inference',
                    '--url', 'http://127.0.0.1:18086', '--output', str(output)]
            with patch.object(sys, 'argv', argv), \
                 patch.object(maas_key.urllib.request, 'build_opener', return_value=SimpleNamespace(open=reply)), \
                 contextlib.redirect_stdout(io.StringIO()):
                maas_key.main()
            self.assertEqual(output.read_text(), 'sk-oai-next\n')
            self.assertEqual([event[0] for event in events], ['POST', 'POST', 'DELETE'])
            self.assertTrue(events[-1][1].endswith('/v1/api-keys/old-key'))


class HarnessTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.token = Path(self.directory.name) / 'caller.key'
        self.token.write_text('sk-oai-0123456789abcdef0123456789abcdef')
        self.token.chmod(0o600)
        self.model = {'id': 'vllm/qwen3.8-27b-int4', 'praxis': {
            'provider': 'vllm', 'upstream_model': 'qwen3.8-27b-int4',
            'context': 32768, 'output': 8192, 'apis': ['openai', 'anthropic']}}

    def preview(self, name, *extra, catalog_rows=None, standalone=('--standalone',)):
        # Ordinary configuration tests stub the probe so they pass on machines
        # without an OpenCode binary; dedicated probe tests cover the real path.
        output = io.StringIO()
        catalog = io.BytesIO(json.dumps({'data': catalog_rows or [self.model]}).encode())
        with patch.object(sys, 'argv', ['harness', name, '--url', 'https://localhost:8443',
                '--key-file', str(self.token), '--model', self.model['id'], '--print-config', *extra]), \
             patch.object(client.urllib.request, 'build_opener') as opener, \
             patch.object(client.Path, 'home', return_value=Path(self.directory.name)), \
             patch.object(common_harness, '_opencode_standalone_support',
                          return_value=tuple(standalone)), \
             contextlib.redirect_stdout(output):
            opener.return_value.open.return_value = catalog
            client.main()
        self.assertNotIn(self.token.read_text(), output.getvalue())
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, 'https://localhost:8443/v1/models')
        self.assertIsNone(request.get_header('Authorization'))
        return json.loads(output.getvalue())

    def standalone(self, **run):
        # The probe is cached per process, so each case starts from a clean cache.
        common_harness._opencode_standalone_support.cache_clear()
        self.addCleanup(common_harness._opencode_standalone_support.cache_clear)
        with patch.object(common_harness.subprocess, 'run', **run) as probe:
            return common_harness.opencode_standalone(), probe

    def test_opencode_standalone_flag_only_when_supported(self):
        supported = SimpleNamespace(
            returncode=0,
            stdout='FLAGS\n  --standalone            Run with a private server\n')
        legacy = SimpleNamespace(returncode=0, stdout='USAGE\n  opencode [flags] [<directory>]\n')
        self.assertEqual(self.standalone(return_value=supported)[0], ['--standalone'])
        self.assertEqual(self.standalone(return_value=legacy)[0], [])

    def test_opencode_standalone_matches_the_whole_flag(self):
        for help_text in ('  --standalone-port  bind a port\n',
                          '  --no-standalone    share the server\n',
                          '  --standalonex      typo\n',
                          '--standalone            no indent\n',
                          '    --standalone appears in prose\n'):
            with self.subTest(help_text=help_text):
                self.assertEqual(
                    self.standalone(return_value=SimpleNamespace(returncode=0, stdout=help_text))[0],
                    [])
        for help_text in ('  --standalone,   Run privately\n', '  --standalone=1\n',
                          '\t--standalone\t\tprivate server\n',
                          '    --standalone            private server\n'):
            with self.subTest(help_text=help_text):
                self.assertEqual(
                    self.standalone(return_value=SimpleNamespace(returncode=0, stdout=help_text))[0],
                    ['--standalone'])

    def test_opencode_standalone_stops_when_the_probe_fails(self):
        broken = SimpleNamespace(returncode=1, stdout='', stderr='boom\n')
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ValueError, 'not launching without confirming'):
                self.standalone(side_effect=OSError('missing'))
            with self.assertRaisesRegex(ValueError, 'not launching without confirming'):
                self.standalone(side_effect=subprocess.SubprocessError('interrupted'))
            with self.assertRaisesRegex(ValueError, 'exited 1'):
                self.standalone(return_value=broken)

    def test_print_config_command_reflects_the_probed_flag(self):
        self.assertIn('--standalone', self.preview('opencode')['command'])
        self.assertNotIn('--standalone', self.preview('opencode', standalone=())['command'])

    def test_print_config_survives_missing_opencode_but_launch_still_refuses(self):
        common_harness._opencode_standalone_support.cache_clear()
        self.addCleanup(common_harness._opencode_standalone_support.cache_clear)
        output, errors = io.StringIO(), io.StringIO()
        argv = ['harness', 'opencode', '--url', 'https://localhost:8443',
                '--key-file', str(self.token), '--model', self.model['id']]
        with patch.object(client.urllib.request, 'build_opener') as opener, \
             patch.object(common_harness.subprocess, 'run', side_effect=FileNotFoundError('missing')), \
             patch.object(client.os, 'execvpe') as execute, \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            opener.return_value.open.return_value = io.BytesIO(
                json.dumps({'data': [self.model]}).encode())
            with patch.object(sys, 'argv', [*argv, '--print-config']):
                client.main()
            selected = json.loads(output.getvalue())
            self.assertNotIn(self.token.read_text(), output.getvalue())
            self.assertEqual(selected['command'], ['opencode'])
            self.assertIn('preview only:', errors.getvalue())
            self.assertIn('checked again at launch', errors.getvalue())
            opener.return_value.open.return_value = io.BytesIO(
                json.dumps({'data': [self.model]}).encode())
            with patch.object(sys, 'argv', argv), \
                 self.assertRaisesRegex(ValueError, 'not launching without confirming'):
                client.main()
            execute.assert_not_called()

    def test_refuses_to_launch_opencode_when_the_probe_fails(self):
        common_harness._opencode_standalone_support.cache_clear()
        self.addCleanup(common_harness._opencode_standalone_support.cache_clear)
        with patch.object(sys, 'argv', ['harness', 'opencode', '--url', 'https://localhost:8443',
                '--key-file', str(self.token), '--model', self.model['id']]), \
             patch.object(client.urllib.request, 'build_opener') as opener, \
             patch.object(client.Path, 'home', return_value=Path(self.directory.name)), \
             patch.object(common_harness.subprocess, 'run', side_effect=OSError('missing')), \
             patch.object(client.os, 'execvpe') as execute, \
             contextlib.redirect_stderr(io.StringIO()):
            opener.return_value.open.return_value = io.BytesIO(
                json.dumps({'data': [self.model]}).encode())
            with self.assertRaisesRegex(ValueError, 'not launching without confirming'):
                client.main()
        execute.assert_not_called()

    def test_opencode_probe_scrubs_settings_and_credentials(self):
        supported = SimpleNamespace(returncode=0, stdout='  --standalone   private server\n')
        with patch.dict(os.environ, {'OPENCODE_CONFIG_CONTENT': '{}',
                                     'OPENCODE_CONFIG': '/tmp/x.json',
                                     'OPENAI_API_KEY': 'sk-leak',
                                     'OPENCODE_BIN': '/opt/opencode',
                                     'PATH': '/usr/bin'}, clear=True):
            _, probe = self.standalone(return_value=supported)
        environment = probe.call_args.kwargs['env']
        self.assertEqual(set(environment), {'PATH', 'OPENCODE_BIN'})

    def test_opencode_standalone_probes_once_per_process(self):
        supported = SimpleNamespace(returncode=0, stdout='  --standalone   private server\n')
        _, probe = self.standalone(return_value=supported)
        common_harness.opencode_standalone()
        common_harness.opencode_standalone()
        self.assertEqual(probe.call_count, 1)

    def test_opencode_launch_is_standalone(self):
        # OpenCode 2.x keeps the first launch's config in a shared background
        # service, so a second key on the same workstation is billed to the
        # first user unless the launch gets its own server.
        with patch.object(client, 'opencode_standalone', return_value=['--standalone']):
            selected = self.preview('opencode', catalog_rows=[self.model])
        self.assertEqual(selected['command'][:2], ['opencode', '--standalone'])

    def test_opencode_prompt_keeps_standalone_after_run(self):
        base = ('opencode', 'openai', 'gpt-5.4-mini', 'https://gateway.example', 'sk-oai-caller')
        with patch.object(common_harness, 'opencode_standalone', return_value=['--standalone']):
            command, _ = common_harness.configuration(*base, prompt='hello')
        self.assertEqual(command[:5], ['opencode', 'run', '--standalone', '--format', 'json'])
        self.assertEqual(command[-1], 'hello')
        with patch.object(common_harness, 'opencode_standalone', return_value=[]):
            command, _ = common_harness.configuration(*base, prompt='hello')
        self.assertEqual(command[:4], ['opencode', 'run', '--format', 'json'])

    def test_unified_alias_uses_catalog_limits_for_every_harness(self):
        openai_model = {'id': 'openai/gpt-6-luna', 'praxis': {
            'provider': 'openai', 'upstream_model': 'gpt-6-luna',
            'context': 1050000, 'output': 128000, 'apis': ['openai']}}
        messages_model = {'id': 'pricetag/claude-sonnet-5', 'praxis': {
            'provider': 'pricetag', 'upstream_model': 'claude-sonnet-5',
            'context': 128000, 'output': 8192, 'apis': ['anthropic']}}
        external_gpt = copy.deepcopy(openai_model)
        external_gpt['id'] = 'pricetag/gpt-6-luna'
        external_gpt['praxis']['provider'] = 'pricetag'
        rows = [self.model, openai_model, messages_model, external_gpt]
        selected = self.preview('opencode', catalog_rows=rows)
        config = json.loads(selected['environment']['OPENCODE_CONFIG_CONTENT'])
        self.assertEqual(config['model'], 'praxis-openai/' + self.model['id'])
        self.assertEqual(config['enabled_providers'], ['praxis-openai', 'praxis-anthropic'])
        self.assertEqual(config['disabled_providers'], [])
        openai = config['provider']['praxis-openai']
        anthropic = config['provider']['praxis-anthropic']
        self.assertEqual(openai['options']['baseURL'], 'https://localhost:8443/v1')
        self.assertEqual(anthropic['options']['baseURL'], 'https://localhost:8443/v1')
        self.assertEqual(openai['models'][openai_model['id']]['limit'],
                         {'context': 1050000, 'output': 128000})
        self.assertEqual(anthropic['models'][messages_model['id']]['limit'],
                         {'context': 128000, 'output': 8192})
        gpt = openai['models'][openai_model['id']]
        self.assertEqual(gpt['provider']['npm'], '@ai-sdk/openai')
        self.assertEqual(openai['models'][external_gpt['id']]['provider'], gpt['provider'])
        self.assertNotIn('provider', anthropic['models'][messages_model['id']])
        self.assertTrue(gpt['reasoning'])
        self.assertFalse(gpt['options']['store'])
        self.assertEqual(gpt['options']['include'], ['reasoning.encrypted_content'])
        self.assertIn(self.model['id'], openai['models'])
        self.assertIn(self.model['id'], anthropic['models'])
        selected = self.preview('codex')
        self.assertIn('model_auto_compact_token_limit=24576', selected['command'])
        entry = next(Path(self.directory.name).rglob('codex-*.json'))
        self.assertEqual(json.loads(entry.read_text())['models'][0]['context_window'], 32768)
        selected = self.preview('claude-code')
        self.assertEqual(selected['environment']['ANTHROPIC_BASE_URL'], 'https://localhost:8443')
        self.assertEqual(selected['environment']['ANTHROPIC_API_KEY'], '[caller]')
        self.assertNotIn('ANTHROPIC_AUTH_TOKEN', selected['environment'])
        self.assertEqual(selected['environment']['CLAUDE_CODE_MAX_OUTPUT_TOKENS'], '8192')
        self.assertEqual(selected['command'][-2:], ['--effort', 'medium'])

    def test_opencode_respects_anthropic_dialect_on_dual_api_model(self):
        selected = self.preview('opencode', '--api', 'anthropic')
        config = json.loads(selected['environment']['OPENCODE_CONFIG_CONTENT'])
        self.assertEqual(config['model'], 'praxis-anthropic/' + self.model['id'])
        self.assertEqual(config['provider']['praxis-anthropic']['npm'], '@ai-sdk/anthropic')

    def test_opencode_selects_anthropic_only_model_and_rejects_codex(self):
        self.model['praxis'].update(provider='external', apis=['anthropic'])
        selected = self.preview('opencode')
        config = json.loads(selected['environment']['OPENCODE_CONFIG_CONTENT'])
        self.assertEqual(config['model'], 'praxis-anthropic/' + self.model['id'])
        self.assertEqual(config['provider']['praxis-anthropic']['npm'], '@ai-sdk/anthropic')
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.preview('codex')

    def test_public_token_file_is_rejected_before_network(self):
        self.token.chmod(0o644)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.preview('opencode')

    def test_redirect_cannot_forward_caller_token(self):
        with self.assertRaisesRegex(ValueError, 'redirected'):
            client.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://other.test')


if __name__ == '__main__':
    unittest.main()
