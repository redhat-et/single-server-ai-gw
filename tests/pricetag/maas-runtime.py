#!/usr/bin/env python3
"""Readiness must require the complete standalone management contract."""
import importlib.util
import io
import os
import shlex
import shutil
import ssl
import sys
import threading
import http.server
import contextlib
from types import SimpleNamespace
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts/pricetag'))
from maas_transport import CA_DIR, TLS_DIR, VALIDATE_PATH, host_client, prepared_tls
import maas_transport
import prepare

spec = importlib.util.spec_from_file_location('maas_ready', ROOT / 'scripts/pricetag/maas-ready.py')
ready = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ready)


def response(body, status=200):
    value = io.StringIO(json.dumps(body))
    value.status = status
    return value


class Readiness(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        deployment = patch.object(maas_transport, 'DEPLOY', Path(temporary.name) / 'deployment')
        deployment.start()
        self.addCleanup(deployment.stop)

    def test_owner_scoped_read_only_probe(self):
        client = Mock()
        client.open.side_effect = [response({'status': 'healthy'}), response({'dryRun': True, 'revokedCount': 0})]
        with patch.object(ready.urllib.request, 'build_opener', return_value=client):
            ready.verify()
        request = client.open.call_args.args[0]
        self.assertEqual(request.full_url, 'http://127.0.0.1:18086/v1/api-keys/bulk-revoke')
        self.assertEqual(json.loads(request.data), {'username': 'enmaas-readiness-probe', 'dryRun': True})
        self.assertEqual(request.get_header('X-maas-username'), 'enmaas-readiness-probe')
        self.assertNotIn('admin', request.get_header('X-maas-group'))

    def test_healthy_service_with_missing_or_invalid_contract_is_rejected(self):
        for failure in (urllib.error.HTTPError('http://localhost', 404, 'missing', {}, None),
                        response({'revokedCount': 0}), response({'dryRun': True, 'revokedCount': True}),
                        response({'dryRun': True, 'revokedCount': '0'}),
                        response({'dryRun': True, 'revokedCount': -1}), response([]), response(None)):
            with self.subTest(failure=type(failure).__name__):
                client = Mock()
                client.open.side_effect = [response({}), failure]
                with patch.object(ready.urllib.request, 'build_opener', return_value=client):
                    with self.assertRaisesRegex(ValueError, 'required bulk-revocation'):
                        ready.verify()

    def test_health_failure_never_probes_management(self):
        client = Mock()
        client.open.side_effect = OSError('synthetic')
        with patch.object(ready.urllib.request, 'build_opener', return_value=client), patch.object(ready.time, 'sleep'):
            with self.assertRaisesRegex(ValueError, 'left running'):
                ready.verify(attempts=2)
        self.assertEqual(client.open.call_count, 2)

    def test_existing_service_wait_does_not_require_new_management_routes(self):
        client = Mock()
        client.open.side_effect = [response({})]
        with patch.object(ready.urllib.request, 'build_opener', return_value=client):
            ready.verify(health_only=True)
        self.assertEqual(client.open.call_count, 1)

    def test_start_does_not_interrupt_migration_on_retry(self):
        source = (ROOT / 'scripts/pricetag/start').read_text()
        block = source[source.index('maas_state='):source.index('if [[ "${external_database}" == 1 ]]; then',
                       source.index('maas_state='))]
        for state, health, restarted in (('active', 1, False), ('activating', 1, False),
                                         ('active', 0, True), ('inactive', 1, True),
                                         ('failed', 1, True), ('deactivating', 0, False)):
            with self.subTest(state=state, health=health), tempfile.TemporaryDirectory() as directory:
                script = Path(directory) / 'start.sh'
                script.write_text('set -eu\nSCRIPT_DIR=/unused\n'
                    f'as_service() {{ case "$*" in *show*) echo {state};; *restart*) echo RESTART;; esac; }}\n' +
                    f'python3() {{ case "$*" in *--health-only*) return {health};; *) return 0;; esac; }}\n'
                    'die() { exit 1; }\n' + block)
                result = subprocess.run(['bash', str(script)], capture_output=True, text=True)
                self.assertEqual('RESTART' in result.stdout, restarted)
                self.assertEqual(result.returncode == 0, restarted)

    def test_schema_check_requires_clean_version_and_valid_index(self):
        for condition in ('version=6', 'NOT dirty', 'i.indisvalid', 'current_schema()', 'idx_api_keys_labels_gin'):
            self.assertIn(condition, ready.SCHEMA_SQL)
        self.assertNotIn('CREATE', ready.SCHEMA_SQL)


class HTTPSProfile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.root = Path(scratch.name)
        for folder, hostname, alt in (
                ('maas', 'pricetag-maas', ['localhost', '127.0.0.1']),
                ('wrong-name', 'wrong.example', ['localhost']),
                ('gateway', 'localhost', ['127.0.0.1'])):
            source = cls.root / folder
            args = [ROOT / 'scripts/remote-gateway/credentials', 'lab-tls',
                    '--directory', source, '--hostname', hostname]
            for alias in alt:
                args.extend(['--alt-hostname', alias])
            subprocess.run(args, check=True, stdout=subprocess.DEVNULL)
            (source / 'server-key.pem').rename(source / 'server.key')

    def prepare_profile(self, deploy, maas_bundle=None):
        admin = deploy.with_name(deploy.name + '-admin')
        prices = deploy.with_suffix('.json')
        prices.write_text('{}')
        args = ['prepare.py', '--hostname', 'localhost', '--mock-provider',
                '--price-sources', str(prices), '--directory', str(deploy),
                '--admin-directory', str(admin), '--tls-bundle', str(self.root / 'gateway')]
        for flag in ('--praxis-image', '--maas-image', '--metering-image'):
            args.extend([flag, 'sha256:' + 'a' * 64])
        if maas_bundle is not None:
            args.extend(['--maas-tls-bundle', str(maas_bundle)])
        output = io.StringIO()
        old_umask = os.umask(0o077)
        try:
            with patch.object(sys, 'argv', args), patch.object(prepare, 'os', wraps=os) as host, \
                 patch.object(prepare.pwd, 'getpwnam', return_value=SimpleNamespace(pw_gid=os.getgid())), \
                 patch.object(prepare, 'praxis_family', return_value='praxis-ai'), \
                 contextlib.redirect_stdout(output):
                host.geteuid.return_value = 0
                host.chown.return_value = None
                prepare.main()
        finally:
            os.umask(old_umask)
        return output.getvalue()

    def test_prepare_rejects_mixed_or_invalid_ca_before_writing_deployment(self):
        source = self.root / 'maas'
        der = ssl.PEM_cert_to_DER_cert((source / 'ca.pem').read_text())
        trailing_data = ssl.DER_cert_to_PEM_cert(der + b'non-certificate data').encode()
        for label, extra in (
                ('signing key', (source / 'ca-key.pem').read_bytes()),
                ('unsupported PEM', b'-----BEGIN PUBLIC KEY-----\nAA==\n-----END PUBLIC KEY-----\n'),
                ('malformed certificate', b'-----BEGIN CERTIFICATE-----\nAA==\n-----END CERTIFICATE-----\n'),
                ('data in certificate block', trailing_data)):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                bundle = root / 'bundle'
                shutil.copytree(source, bundle)
                with (bundle / 'ca.pem').open('ab') as ca:
                    ca.write(extra)
                deploy = root / 'deploy'
                with self.assertRaisesRegex(ValueError, 'CA bundle must contain only valid PEM certificates'):
                    self.prepare_profile(deploy, bundle)
                self.assertFalse(deploy.exists())
                self.assertFalse(deploy.with_name('deploy-admin').exists())

    def test_prepare_renders_verified_transport_and_refuses_repeat_preparation(self):
        for secure in (False, True):
            with self.subTest(secure=secure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                deploy = root / 'deploy'
                bundle = None
                if secure:
                    bundle = root / 'bundle'
                    shutil.copytree(self.root / 'maas', bundle)
                    # Exercise a served leaf/intermediate chain and a multi-cert CA file.
                    intermediate = root / 'intermediate.pem'
                    gateway = self.root / 'gateway'
                    csr = root / 'intermediate.csr'
                    commands = (
                        ['openssl', 'req', '-new', '-key', gateway / 'ca-key.pem', '-subj',
                         '/CN=Mini test intermediate', '-out', csr],
                        ['openssl', 'x509', '-req', '-in', csr, '-CA', bundle / 'ca.pem',
                         '-CAkey', bundle / 'ca-key.pem', '-set_serial', '42', '-days', '30',
                         '-extfile', gateway / 'ca.cnf', '-extensions', 'ca', '-out', intermediate],
                        ['openssl', 'x509', '-req', '-in', bundle / 'server.csr', '-CA', intermediate,
                         '-CAkey', gateway / 'ca-key.pem', '-set_serial', '43', '-days', '30',
                         '-extfile', bundle / 'server.cnf', '-out', bundle / 'server.pem'],
                    )
                    for command in commands:
                        subprocess.run(command, check=True, capture_output=True)
                    with (bundle / 'server.pem').open('ab') as server:
                        server.write(intermediate.read_bytes())
                    with (bundle / 'ca.pem').open('ab') as ca:
                        ca.write((gateway / 'ca.pem').read_bytes())
                output = self.prepare_profile(deploy, bundle)
                env = (deploy / 'maas.env').read_bytes()
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    self.prepare_profile(deploy, bundle)
                self.assertEqual((deploy / 'maas.env').read_bytes(), env)
                self.assertEqual(prepared_tls(deploy), secure)
                with patch.object(maas_transport, 'DEPLOY', deploy):
                    maas_transport.check_prepared_transport()
                metering = (deploy / 'metering.env').read_text()
                internal = ('https' if secure else 'http') + '://pricetag-maas:8080'
                self.assertIn(f'MAAS_VALIDATE_URL={internal}{VALIDATE_PATH}\n', metering)
                self.assertIn(f'KEY_SERVICE_URL={internal}\n', metering)
                self.assertNotIn('MODEL_CATALOG_SOURCE=', metering)
                self.assertNotIn('INSECURE_SKIP_VERIFY=', metering)
                gateway = json.loads((deploy / 'gateway/gateway.json').read_text())
                filters = [item for chain in gateway['filter_chains'] for item in chain['filters']
                           if item['filter'] == 'api_key_auth']
                self.assertEqual({item['token_header'] for item in filters}, {'authorization', 'x-api-key'})
                self.assertTrue(all(item['validate_url'] == internal + VALIDATE_PATH
                                    and item['cache_ttl_seconds'] == 0 for item in filters))
                units = {name: (deploy / f'quadlets/pricetag-{name}.container').read_text()
                         for name in ('maas', 'gateway', 'metering')}
                self.assertIn('PublishPort=127.0.0.1:18086:8080', units['maas'])
                self.assertNotIn('pricetag-maas-tls', units['gateway'] + units['metering'])
                if secure:
                    self.assertIn(f'MAAS_API_URL={internal}\n', metering)
                    self.assertIn('MAAS_API_CA_FILE=/etc/pricetag-maas-ca/ca.pem\n', metering)
                    self.assertIn('SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt', units['gateway'])
                    self.assertIn('SSL_CERT_DIR=/etc/pricetag-maas-ca', units['gateway'])
                    self.assertIn(':/etc/pricetag-maas-tls:ro', units['maas'])
                    ca_mount = (
                        f'Volume={deploy / CA_DIR / "ca.pem"}'
                        ':/etc/pricetag-maas-ca/ca.pem:ro\n'
                    )
                    for consumer in ('gateway', 'metering'):
                        self.assertIn(ca_mount, units[consumer])
                    self.assertEqual((deploy / TLS_DIR / 'server.key').stat().st_mode & 0o777, 0o640)
                    self.assertEqual((deploy / CA_DIR / 'ca.pem').read_bytes(), (bundle / 'ca.pem').read_bytes())
                    self.assertEqual(set(x.name for x in (deploy / CA_DIR).iterdir()), {'ca.pem'})
                    self.assertNotIn('PRIVATE KEY', output)
                    self.assertEqual(host_client(directory=deploy, required=True)[0],
                                     'https://127.0.0.1:18086')
                    with self.assertRaisesRegex(ValueError, 'requires a legacy'):
                        host_client('http://127.0.0.1:18086', directory=deploy)
                    (deploy / 'maas.env').write_bytes(env.replace(b'SECURE=true\n', b'SECURE=false\n'))
                    with self.assertRaisesRegex(ValueError, 'inconsistent with legacy HTTP'):
                        host_client(directory=deploy)
                    (deploy / 'maas.env').write_bytes(env)
                    (deploy / CA_DIR / 'ca.pem').unlink()
                    with self.assertRaisesRegex(ValueError, 'missing or invalid'):
                        host_client(directory=deploy)
                else:
                    self.assertNotIn('MAAS_API_CA_FILE', metering)
                    self.assertNotIn('SSL_CERT_DIR', units['gateway'])
                    self.assertEqual(host_client(directory=deploy, required=True)[0],
                                     'http://127.0.0.1:18086')

    def test_restart_preflight_checks_replacements_before_first_service_change(self):
        source = (ROOT / 'scripts/pricetag/start').read_text()
        block = source[source.index('[[ -f "${DEPLOY_DIR}/bootstrap.json"'):source.index('external_database=0')]
        bundle = self.root / 'maas'
        alternate = self.root / 'gateway'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy = root / 'deploy'
            self.prepare_profile(deploy, bundle)
            managed = {'server.pem': deploy / TLS_DIR / 'server.pem',
                       'server.key': deploy / TLS_DIR / 'server.key', 'ca.pem': deploy / CA_DIR / 'ca.pem'}
            script_dir = ROOT / 'scripts/pricetag'
            launcher = root / 'preflight.py'
            launcher.write_text(f'import runpy, sys\nfrom pathlib import Path\n'
                                f'sys.path.insert(0, {str(script_dir)!r})\nimport maas_transport\n'
                                f'maas_transport.DEPLOY = Path({str(deploy)!r})\n'
                                'sys.argv = sys.argv[1:]\nrunpy.run_path(sys.argv[0], run_name="__main__")\n')
            script = root / 'start.sh'
            script.write_text('set -euo pipefail\n'
                              f'DEPLOY_DIR={shlex.quote(str(deploy))}\nSCRIPT_DIR={shlex.quote(str(script_dir))}\n'
                              f'python3() {{ {shlex.quote(sys.executable)} {shlex.quote(str(launcher))} "$@"; }}\n'
                              'service_uid() { printf 1001; }\ninstall() { echo CHANGE; }\n' + block)
            renewal_csr = root / 'renewal.csr'
            subprocess.run(['openssl', 'req', '-new', '-key', alternate / 'server.key',
                            '-subj', '/CN=pricetag-maas', '-out', renewal_csr],
                           check=True, capture_output=True)
            replacements = []
            for name, csr, key, extensions, issuer, days in (
                    ('renewed', renewal_csr, alternate / 'server.key', bundle / 'server.cnf', bundle, '30'),
                    ('expired', bundle / 'server.csr', bundle / 'server.key', bundle / 'server.cnf', bundle, '0'),
                    ('untrusted', bundle / 'server.csr', bundle / 'server.key', bundle / 'server.cnf', alternate, '30'),
                    ('wrong-name', alternate / 'server.csr', alternate / 'server.key', alternate / 'server.cnf', bundle, '30')):
                cert = root / (name + '.pem')
                subprocess.run(['openssl', 'x509', '-req', '-in', csr,
                                '-CA', issuer / 'ca.pem', '-CAkey', issuer / 'ca-key.pem', '-set_serial', '42',
                                '-extfile', extensions, '-days', days, '-out', cert],
                               check=True, capture_output=True)
                replacements.append((name, cert, key, bundle / 'ca.pem'))
            replacements += [('mismatched', bundle / 'server.pem', alternate / 'server.key', bundle / 'ca.pem'),
                             ('mixed-ca', bundle / 'server.pem', bundle / 'server.key', None)]
            for name, cert, key, ca in replacements:
                with self.subTest(name=name):
                    shutil.copyfile(cert, managed['server.pem'])
                    shutil.copyfile(key, managed['server.key'])
                    if ca is None:
                        managed['ca.pem'].write_bytes((bundle / 'ca.pem').read_bytes() + (bundle / 'ca-key.pem').read_bytes())
                    else:
                        shutil.copyfile(ca, managed['ca.pem'])
                    before = {path: (path.read_bytes(), path.stat().st_mode)
                              for path in deploy.rglob('*') if path.is_file()}
                    result = subprocess.run(['bash', str(script)], capture_output=True, text=True)
                    if name == 'renewed':
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout.strip(), 'CHANGE')
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, '')
                        self.assertIn('Prepared MaaS TLS', result.stderr)
                    self.assertEqual({path: (path.read_bytes(), path.stat().st_mode)
                                      for path in deploy.rglob('*') if path.is_file()}, before)

    @contextlib.contextmanager
    def listener(self, profile, *, redirect=False):
        state = []
        class Server(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                state.append(self.path)
                self.send_response(200)
                self.end_headers()

            def do_POST(self):
                state.append(self.path)
                self.rfile.read(int(self.headers['Content-Length']))
                if redirect and self.path != '/unintended':
                    self.send_response(307)
                    self.send_header('Location', '/unintended')
                else:
                    self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"dryRun":true,"revokedCount":0,"key":"synthetic-key"}')

        with http.server.HTTPServer(('127.0.0.1', 0), Server) as server:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(self.root / profile / 'server.pem', self.root / profile / 'server.key')
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02})
            thread.start()
            try:
                yield f'https://127.0.0.1:{server.server_port}', state
            finally:
                server.shutdown()
                thread.join()

    def test_readiness_trust_and_hostname(self):
        for profile, ca, ok in (('maas', 'maas', True), ('maas', 'gateway', False),
                                ('wrong-name', 'wrong-name', False), ('maas', None, False)):
            with self.subTest(profile=profile, ca=ca), self.listener(profile) as (url, calls), \
                 patch.object(ready.time, 'sleep'), patch.object(maas_transport, 'DEPLOY', self.root / 'absent'):
                cafile = self.root / ca / 'ca.pem' if ca else None
                if ok:
                    ready.verify(url, attempts=1, ca=cafile)
                    self.assertEqual(calls, ['/health', '/v1/api-keys/bulk-revoke'])
                else:
                    with self.assertRaisesRegex(ValueError, 'did not become ready'):
                        ready.verify(url, attempts=1, ca=cafile)
                    self.assertEqual(calls, [])

    def test_key_creation_uses_verified_https_and_refuses_redirect(self):
        for redirect in (False, True):
            with self.subTest(redirect=redirect), self.listener('maas', redirect=redirect) as (url, calls), \
                 tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / 'recipient.key'
                result = subprocess.run([sys.executable, ROOT / 'scripts/pricetag/maas-key', 'create',
                                         '--subject', 'synthetic', '--url', url,
                                         '--ca', self.root / 'maas/ca.pem', '--output', output],
                                        capture_output=True, text=True)
                self.assertEqual(calls, ['/v1/api-keys'])
                if redirect:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('HTTP 307', result.stderr)
                    self.assertFalse(output.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output.read_text(), 'synthetic-key\n')

    def test_readiness_rejects_redirect_before_bootstrap(self):
        with self.listener('maas', redirect=True) as (url, calls), \
             patch.object(maas_transport, 'DEPLOY', self.root / 'absent'):
            with self.assertRaisesRegex(ValueError, 'required bulk-revocation'):
                ready.verify(url, attempts=1, ca=self.root / 'maas/ca.pem')
            self.assertEqual(calls, ['/health', '/v1/api-keys/bulk-revoke'])


if __name__ == '__main__':
    unittest.main()
