#!/usr/bin/env python3
"""Management clients must use service APIs without resetting user state."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import json
import subprocess
import tempfile
import stat
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'scripts/pricetag'))
import metering_admin


class ManagementTransportTest(unittest.TestCase):
    def test_rootful_fixture_targets_pinned_identity_without_service_account(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'rootful-management-container').write_text('a' * 64 + '\n')
            (root / 'management-secret').write_text('x' * 48)
            info = SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o600)
            with patch.object(metering_admin, 'DEPLOY', root), \
                 patch.object(metering_admin.os, 'geteuid', return_value=0), \
                 patch.object(metering_admin.os, 'fstat', return_value=info), \
                 patch.object(metering_admin.pwd, 'getpwnam', side_effect=AssertionError('rootless storage selected')), \
                 patch.object(metering_admin.subprocess, 'run', return_value=SimpleNamespace(stdout='[]')) as run:
                self.assertEqual(metering_admin.request('GET', 'prices'), [])
                self.assertEqual(metering_admin.request('PUT', 'prices', {'model': 'fixture'}), [])
            command = run.call_args.args[0]
            self.assertEqual(command[:5], ['/usr/bin/podman', '--remote=false', 'exec', '-i', 'a' * 64])
            self.assertNotIn('/usr/bin/sudo', command)
            self.assertNotIn('x' * 48, ' '.join(command))

    def test_rootful_fixture_rejects_untrusted_files_without_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / 'rootful-management-container'
            target.write_text('a' * 64)
            for uid, mode in ((1000, stat.S_IFREG | 0o600), (0, stat.S_IFREG | 0o644),
                              (0, stat.S_IFIFO | 0o600)):
                with self.subTest(uid=uid, mode=mode), patch.object(metering_admin, 'DEPLOY', root), \
                     patch.object(metering_admin.os, 'fstat', return_value=SimpleNamespace(st_uid=uid, st_mode=mode)), \
                     patch.object(metering_admin.pwd, 'getpwnam', side_effect=AssertionError('unsafe fallback')):
                    with self.assertRaises(ValueError): metering_admin.management_command()
            target.unlink()
            source = root / 'real'
            source.write_text('a' * 64)
            target.symlink_to(source)
            with patch.object(metering_admin, 'DEPLOY', root), \
                 patch.object(metering_admin.pwd, 'getpwnam', side_effect=AssertionError('unsafe fallback')):
                with self.assertRaises(OSError): metering_admin.management_command()

    def test_rootful_fixture_rejects_names_options_and_malformed_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for value in ('pricetag-ci-metering', '--remote=true', 'a' * 63, 'a' * 65, 'a' * 64 + '\nextra'):
                (root / 'rootful-management-container').write_text(value)
                with self.subTest(value=value), patch.object(metering_admin, 'DEPLOY', root), \
                     patch.object(metering_admin.os, 'fstat', return_value=SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o600)), \
                     patch.object(metering_admin.pwd, 'getpwnam', side_effect=AssertionError('unsafe fallback')):
                    with self.assertRaises(ValueError): metering_admin.management_command()

    def test_curl_stdin_configuration_preserves_json_and_refuses_redirect(self):
        seen = []
        class Backend(BaseHTTPRequestHandler):
            redirect = False
            def log_message(self, *args): pass
            def do_PUT(self):
                seen.append((self.path, self.headers.get('Authorization'),
                             json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                self.send_response(302 if self.redirect else 200)
                if self.redirect: self.send_header('Location', '/redirect-target')
                self.end_headers()
                if not self.redirect: self.wfile.write(b'{"updated":true}')
        server = HTTPServer(('127.0.0.1', 0), Backend)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        run = subprocess.run
        def container_exec(args, **kwargs):
            # Exercise the real curl parser/HTTP behavior; only replace the
            # protected Podman exec channel with a local fixture destination.
            kwargs['input'] = kwargs['input'].replace('127.0.0.1:8080', '127.0.0.1:' + str(server.server_port))
            return run(args[args.index('/usr/bin/curl'):], **kwargs)
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'management-secret').write_text('x' * 48)
                with patch.object(metering_admin, 'DEPLOY', root), \
                     patch.object(metering_admin.os, 'geteuid', return_value=0), \
                     patch.object(metering_admin.pwd, 'getpwnam', return_value=SimpleNamespace(pw_uid=995)), \
                     patch.object(metering_admin.subprocess, 'run', side_effect=container_exec):
                    payload = {'model': 'quoted"\\model\nline', 'provider': 'registry-test'}
                    self.assertEqual(metering_admin.request('PUT', 'prices', payload), {'updated': True})
                    Backend.redirect = True
                    with self.assertRaises(ValueError): metering_admin.request('PUT', 'prices', payload)
            self.assertEqual(seen, [('/api/v1/management/prices', 'Bearer ' + 'x' * 48, payload)] * 2)
        finally:
            server.shutdown(); server.server_close()

    def test_bearer_uses_authenticated_container_exec_stdin_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            secret = 'synthetic-management-secret-' + 'x' * 32
            (root / 'management-secret').write_text(secret)
            with patch.object(metering_admin, 'DEPLOY', root), \
                 patch.object(metering_admin.os, 'geteuid', return_value=0), \
                 patch.object(metering_admin.pwd, 'getpwnam', return_value=SimpleNamespace(pw_uid=995)), \
                 patch.object(metering_admin.subprocess, 'run', return_value=SimpleNamespace(stdout='{"updated":true}')) as run:
                payload = {'model': 'quotes"and\\slashes', 'provider': 'registry-test'}
                self.assertEqual(metering_admin.request('PUT', 'prices', payload), {'updated': True})
            args, kwargs = run.call_args
            self.assertNotIn(secret, ' '.join(args[0]))
            self.assertIn('pricetag-metering', args[0])
            self.assertIn('/usr/bin/podman', args[0])
            self.assertIn('/usr/bin/curl', args[0])
            self.assertNotIn('--location', args[0])
            self.assertIn('http://127.0.0.1:8080/api/v1/management/prices', kwargs['input'])
            self.assertNotIn('18087', kwargs['input'])
            self.assertIn(secret, kwargs['input'])
            encoded = next(line.partition(' = ')[2] for line in kwargs['input'].splitlines() if line.startswith('data = '))
            self.assertEqual(json.loads(json.loads(encoded)), payload)
            self.assertEqual(kwargs['timeout'], 35)

    def test_runtime_failure_has_no_host_http_fallback_or_credential_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            secret = 'synthetic-management-secret-' + 'x' * 32
            (root / 'management-secret').write_text(secret)
            with patch.object(metering_admin, 'DEPLOY', root), \
                 patch.object(metering_admin.os, 'geteuid', return_value=0), \
                 patch.object(metering_admin.pwd, 'getpwnam', return_value=SimpleNamespace(pw_uid=995)), \
                 patch.object(metering_admin.subprocess, 'run', side_effect=subprocess.CalledProcessError(125, 'podman', stderr=secret)) as run:
                with self.assertRaisesRegex(ValueError, '^authenticated PriceTag management request failed for prices$'):
                    metering_admin.request('GET', 'prices')
                self.assertEqual(run.call_count, 1)

class ProvisioningTest(unittest.TestCase):
    @patch('metering_admin.request')
    @patch('metering_admin.os.geteuid',return_value=0)
    def test_rotation_preserves_budget_and_role(self,uid,request):
        metering_admin.provision('alice')
        request.assert_called_once_with('PUT','users',{'subject':'alice'})

    @patch('metering_admin.request')
    @patch('metering_admin.os.geteuid',return_value=0)
    def test_explicit_budget_is_separate_api_operation(self,uid,request):
        metering_admin.provision('alice','Alice',5)
        self.assertEqual(request.call_args_list[0].args,('PUT','users',{'subject':'alice','name':'Alice'}))
        self.assertEqual(request.call_args_list[1].args,('PUT','budgets',{'subject':'alice','monthly_usd':5}))

    @patch('metering_admin.request')
    @patch('metering_admin.os.geteuid',return_value=0)
    def test_reject_invalid_identity_budget_and_admin(self,uid,request):
        for subject,budget,admin in [("bad'subject",5,False),('alice',float('nan'),False),('alice',0,False),('alice',.001,False),('alice',5,True)]:
            with self.assertRaises(ValueError):metering_admin.provision(subject,budget=budget,admin=admin)
        request.assert_not_called()

class PricingTest(unittest.TestCase):
    @patch('metering_admin.request')
    def test_existing_upstream_rate_needs_no_alias_copy(self, request):
        request.return_value = [{'Model': 'upstream-model'}]
        metering_admin.ensure_prices([{'id': 'external/model', 'model': 'upstream-model', 'provider': 'external'}])
        request.assert_called_once_with('GET', 'prices')

    @patch('metering_admin.request')
    def test_explicit_source_populates_billed_id_once(self, request):
        request.return_value = [{'Model': 'source-model'}]
        models = [{'id': alias, 'model': 'upstream-model', 'provider': 'external'}
                  for alias in ('external/one', 'external/two')]
        metering_admin.ensure_prices(models, {m['id']: 'source-model' for m in models})
        self.assertEqual(request.call_count, 2)
        request.assert_called_with('PUT', 'prices', {
            'model': 'upstream-model', 'provider': 'external', 'source_model': 'source-model'})

    @patch('metering_admin.request')
    def test_missing_rate_uses_service_fallback_without_writes(self, request):
        request.return_value = []
        metering_admin.ensure_prices([{'id': 'external/model', 'model': 'missing-model', 'provider': 'external'}])
        request.assert_called_once_with('GET', 'prices')

if __name__=='__main__':unittest.main()
