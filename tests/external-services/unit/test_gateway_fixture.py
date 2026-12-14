#!/usr/bin/env python3
"""Mock inference dependencies remain private and finitely scoped."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('gateway_fixture',(Path(__file__).resolve().parents[1] / 'gateway-sso.py'))
fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)

class GatewayFixture(unittest.TestCase):
    def test_maas_environment_matches_published_api_contract(self):
        env=fixture.maas_environment()
        self.assertEqual(env['API_KEY_MAX_EXPIRATION_DAYS'],'1')
        self.assertEqual(env['TENANT'],'models-as-a-service')
        self.assertEqual(env['METRICS_ENABLED'],'false')
        self.assertNotIn('MAAS_TRUSTED_PROXY_CIDRS',env)

    def test_key_service_readiness_retries_but_never_ignores_failure(self):
        import subprocess
        failure=subprocess.CalledProcessError(1,['podman'])
        with patch.object(fixture,'run',side_effect=[failure,b'ok']) as run,patch.object(fixture.time,'sleep'):
            fixture.wait_maas(8088)
            self.assertEqual(run.call_count,2)
            self.assertIn('http://127.0.0.1:8088/health',run.call_args.args)
        with patch.object(fixture,'run',side_effect=failure),patch.object(fixture.time,'sleep'):
            with self.assertRaisesRegex(ValueError,'readiness'):fixture.wait_maas(8090)

    def test_reconciliation_requires_exact_events_and_token_totals(self):
        subject='lab-probe-'+'a'*32
        with patch.object(fixture,'run',return_value=b'2|4|6|10|2|0.00001600\n'):
            fixture.reconcile_probe(subject)
        with patch.object(fixture,'run',return_value=b'3|6|9|15|3|0.00002400\n'):
            with self.assertRaises(ValueError):fixture.reconcile_probe(subject)
        with patch.object(fixture,'run') as execute:
            with self.assertRaises(ValueError):fixture.reconcile_probe("invalid' subject")
            execute.assert_not_called()

    def test_reconciliation_rejects_missing_or_wrong_recorded_cost(self):
        for row in (b'2|4|6|10|1|0.00000800',b'2|4|6|10|2|0',
                    b'2|4|6|10|2|0.00001700'):
            with self.subTest(row=row), patch.object(fixture,'run',return_value=row), patch.object(fixture.time,'sleep'):
                with self.assertRaises(ValueError):fixture.reconcile_probe('lab-probe-'+'a'*32)

    def test_role_fixture_rejects_arbitrary_role_before_service_calls(self):
        with patch.object(fixture,'run') as run:
            with self.assertRaises(ValueError):fixture.role_action('unreviewed-role')
            run.assert_not_called()

    def test_identity_mutations_refuse_untrusted_or_public_fixture_before_secret_reads(self):
        for action in (lambda:fixture.role_action('super_admin'),
                       lambda:fixture.role_action('user'),
                       lambda:fixture.partner_action('provision'),
                       lambda:fixture.partner_action('deactivate')):
            with self.subTest(action=action), \
                 patch.object(fixture.lab,'check_port_bindings',side_effect=RuntimeError('unsafe pod')), \
                 patch.object(Path,'read_text') as read,patch.object(fixture,'run') as run:
                with self.assertRaisesRegex(RuntimeError,'unsafe pod'):action()
                read.assert_not_called();run.assert_not_called()

    def test_mock_dependencies_have_no_published_ports_or_host_mounts(self):
        calls=[]
        with patch.object(fixture,'run',side_effect=lambda *args,**kwargs:calls.append(args) or b''):
            fixture.run_mock_dependencies('reviewed-maas-image')
        self.assertEqual(len(calls),4)
        for args in (args for args in calls if args[0]=='run'):
            self.assertIn('--pod',args)
            self.assertIn('--read-only',args)
            self.assertIn('--cap-drop',args)
            self.assertNotIn('--publish',args)
            self.assertNotIn('-p',args)
            self.assertNotIn('--volume',args)
        self.assertEqual(calls[0][-3:],('python','-m','app.migrate'))
        self.assertIn('type=env,target=DATABASE_URL',','.join(calls[0]))
        self.assertIn('reviewed-maas-image',calls[1])
        self.assertEqual(calls[1][-4:],('--host','127.0.0.1','--port','8088'))

if __name__=='__main__':unittest.main()
