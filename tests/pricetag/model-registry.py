#!/usr/bin/env python3
"""Standalone operator registry contracts against a deployed mock-only gateway."""
import copy
import contextlib
import io
import time
import http.client
import json
import os
import stat
import socket
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts/pricetag'))
sys.path.insert(0, str(ROOT / 'scripts/common'))
try:
    import model_registry as registry
except ImportError:
    registry = None

DEFINITION = dict(id='lab/llama', model='org/llama', endpoint='http://10.20.30.40:8000',
                  context=32768, output=4096, credential='gpu',
                  input_usd_per_million=0.2, output_usd_per_million=0.4)
MODELS = [dict(id='mock/fixture', provider='mock', model='fixture', apis=['openai', 'anthropic'], context=32768, output=4096),
          dict(id='mock/demo-cheap', provider='mock', model='fixture-cheap', apis=['openai', 'anthropic'], context=32768, output=2048)]


class RootStat:
    def __init__(self, info):
        self.st_mode, self.st_uid = info.st_mode, 0


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(registry, 'standalone registry module must be implemented')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = dict(allowed_backends=['10.20.30.40/32'], credentials={'gpu': str(self.root / 'key')})
        (self.root / 'key').write_text('test-upstream-key\n')
        (self.root / 'key').chmod(0o600)
        self.gateway = json.loads((ROOT / 'tests/pricetag/fixtures/registry-gateway.json').read_text())

    def test_first_registration_rollback_relabels_only_surviving_files(self):
        store = self.make_store()
        relabeled, activations = [], []
        def relabel(paths):
            paths = list(paths)
            self.assertTrue(all(path.exists() for path in paths))
            relabeled.append(paths)
        def activate():
            activations.append(1)
            if len(activations) == 1:
                raise RuntimeError('injected first activation failure')
        store.helpers.relabel, store.helpers.activate_gateway = relabel, activate
        with self.assertRaisesRegex(RuntimeError, 'first activation'):
            store.change(DEFINITION['id'], DEFINITION, 'synthetic-key')
        self.assertEqual(len(activations), 2)
        self.assertFalse((self.root / 'registry/models.json').exists())
        self.assertEqual(store.list(), [])
        self.assertEqual(registry.pending_transactions(self.root / 'registry/transactions'), [])
        self.assertEqual(self.secrets, {'existing'})

    def test_first_registration_recovery_relabels_only_surviving_files(self):
        store = self.make_store()
        def relabel(paths):
            self.assertTrue(all(path.exists() for path in paths))
        def unavailable(): raise RuntimeError('activation unavailable')
        store.helpers.relabel, store.helpers.activate_gateway = relabel, unavailable
        with self.assertRaises(RuntimeError):
            store.change(DEFINITION['id'], DEFINITION, 'synthetic-key')
        pending = registry.pending_transactions(self.root / 'registry/transactions')
        self.assertEqual(len(pending), 1)
        activations = []
        store.helpers.activate_gateway = lambda: activations.append(1)
        registry.recover_transaction(pending[0], store.helpers, store.prices)
        self.assertEqual(activations, [1])
        self.assertFalse((self.root / 'registry/models.json').exists())
        self.assertEqual(store.list(), [])
        self.assertEqual(registry.pending_transactions(self.root / 'registry/transactions'), [])
        self.assertEqual(self.secrets, {'existing'})

    def test_first_private_model_on_actual_anthropic_only_render(self):
        import yaml
        from provider_config import render
        from gateway import render as gateway
        for authoritative in (False, True):
            original = render(yaml.safe_load((ROOT / 'configs/all-in-one/shared-gateway.yaml').read_text()),
                              vllm=False, openai=False, anthropic=True)
            models = [dict(id='anthropic/fixture', model='fixture', provider='anthropic',
                           apis=['anthropic'], context=8192, output=2048)]
            before = gateway(original, models, body_authoritative=authoritative,
                             maas_validate_url='https://pricetag-maas:8080/internal/v1/api-keys/validate')
            after = registry.patch_gateway(before, None, DEFINITION, models)
            chains = {c['name']: c for c in after['filter_chains']}
            old = {c['name']: c for c in before['filter_chains']}
            self.assertEqual(chains['anthropic'], old['anthropic'])
            fs = chains['openai']['filters']
            self.assertEqual(registry.one(fs, 'api_key_auth'), registry.one(old['openai']['filters'], 'api_key_auth'))
            self.assertEqual(registry.one(fs, 'model_access')['models'], [DEFINITION['model']])
            route = registry.one(fs, 'intelligent_route')
            self.assertEqual(route['candidates'][0]['name'], DEFINITION['id'])
            self.assertEqual(bool(route.get('body_authoritative')), authoritative)
            self.assertEqual(registry.one(fs, 'load_balancer')['clusters'], [registry.registry_clusters(DEFINITION)[0]])
            restored = registry.patch_gateway(after, DEFINITION, None, models + [registry.model_entry(DEFINITION)])
            self.assertEqual(restored, before)

    def test_rollback_unlink_sync_failure_keeps_guard_for_both_paths(self):
        store = self.make_store()
        state = self.root / 'registry/models.json'
        sync = registry.sync_directory
        def fail_unlink_sync(path):
            if path == state.parent and not state.exists():
                raise OSError('injected unlink directory sync failure')
            sync(path)
        store.helpers.activate_gateway = lambda: (_ for _ in ()).throw(RuntimeError('activation failure'))
        with patch.object(registry, 'sync_directory', side_effect=fail_unlink_sync), self.assertRaises(OSError):
            store.change(DEFINITION['id'], DEFINITION, 'key')
        manifest, = registry.pending_transactions(self.root / 'registry/transactions')
        self.assertTrue((manifest.parent / 'recovery-required').exists())
        self.assertEqual(json.loads(manifest.read_text())['status'], 'pending')
        with patch.object(registry, 'sync_directory', side_effect=fail_unlink_sync), self.assertRaises(OSError):
            registry.recover_transaction(manifest, store.helpers, store.prices)
        self.assertTrue((manifest.parent / 'recovery-required').exists())
        store.helpers.activate_gateway = lambda: None
        registry.recover_transaction(manifest, store.helpers, store.prices)
        self.assertFalse((manifest.parent / 'recovery-required').exists())

    def test_rollback_syncs_unlink_before_terminal_journal(self):
        store = self.make_store()
        state = self.root / 'registry/models.json'
        sync, write = registry.sync_directory, registry.journal_write
        events = []
        def synced(path):
            if path == state.parent and not state.exists(): events.append('unlink-sync')
            sync(path)
        def journal(path, value):
            if value['status'] == 'rolled_back':
                self.assertIn('unlink-sync', events)
                events.append('rolled_back')
            write(path, value)
        calls = []
        def activate():
            calls.append(1)
            if len(calls) == 1: raise RuntimeError('activation')
        store.helpers.activate_gateway = activate
        with patch.object(registry, 'sync_directory', side_effect=synced), \
             patch.object(registry, 'journal_write', side_effect=journal), self.assertRaises(RuntimeError):
            store.change(DEFINITION['id'], DEFINITION, 'key')
        self.assertLess(events.index('unlink-sync'), events.index('rolled_back'))

    def tls_identity(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        with patch.object(registry, 'read_private', side_effect=lambda p: Path(p).read_text().strip()), \
             patch.object(registry.os, 'fchown'):
            return registry.ensure_tls(directory)

    def test_tls_identity_is_private_preserved_and_fails_closed_on_partial_pair(self):
        directory = self.root / 'registry'
        self.tls_identity(directory)
        paths = [directory / name for name in ('tls.pem', 'tls-key.pem')]
        before = {p: p.read_bytes() for p in paths}
        self.assertTrue(all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in paths))
        with patch.object(registry, 'read_private', side_effect=lambda p: Path(p).read_text().strip()), \
             patch.object(registry.subprocess, 'run', side_effect=AssertionError('identity must be preserved')):
            registry.ensure_tls(directory)
        self.assertEqual(before, {p: p.read_bytes() for p in paths})
        paths[0].unlink()
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            registry.ensure_tls(directory)
        self.assertEqual(before[paths[1]], paths[1].read_bytes())

    def test_explicit_tls_renewal_validates_pair_and_rolls_back_failed_activation(self):
        directory, replacement = self.root / 'registry', self.root / 'replacement'
        self.tls_identity(directory)
        self.tls_identity(replacement)
        before = {name: (directory / name).read_bytes() for name in ('tls.pem', 'tls-key.pem')}
        calls = []
        def activate():
            registry.server_tls_context(directory)  # Always a matching pair at activation.
            calls.append((directory / 'tls.pem').read_bytes())
            if len(calls) == 1: raise RuntimeError('restart failed')
        with patch.object(registry, 'DEPLOY', self.root), \
             patch.object(registry, 'GATEWAY_LOCK', self.root / 'gateway.lock'), \
             patch.object(registry, 'read_private', side_effect=lambda p: Path(p).read_text().strip()), \
             patch.object(registry.os, 'fchown'), patch.object(registry, 'activate_registry', side_effect=activate):
            with self.assertRaisesRegex(RuntimeError, 'restart failed'):
                registry.renew_tls(replacement / 'tls.pem', replacement / 'tls-key.pem')
            self.assertEqual({name: (directory / name).read_bytes() for name in before}, before)
            registry.renew_tls(replacement / 'tls.pem', replacement / 'tls-key.pem')
        self.assertEqual((directory / 'tls.pem').read_bytes(), (replacement / 'tls.pem').read_bytes())
        self.assertEqual((directory / 'tls-key.pem').read_bytes(), (replacement / 'tls-key.pem').read_bytes())
        self.assertEqual(registry.pending_transactions(directory / 'tls-transactions'), [])

    def test_tls_renewal_rejects_mismatched_key_before_installed_writes(self):
        directory, replacement = self.root / 'registry', self.root / 'replacement'
        self.tls_identity(directory)
        self.tls_identity(replacement)
        before = (directory / 'tls.pem').read_bytes()
        with patch.object(registry, 'DEPLOY', self.root), \
             patch.object(registry, 'GATEWAY_LOCK', self.root / 'gateway.lock'), \
             patch.object(registry, 'read_private', side_effect=lambda p: Path(p).read_text().strip()), \
             patch.object(registry.os, 'fchown'), \
             patch.object(registry, 'activate_registry', side_effect=AssertionError('invalid pair activated')):
            with self.assertRaises(registry.ssl.SSLError):
                registry.renew_tls(replacement / 'tls.pem', directory / 'tls-key.pem')
        self.assertEqual((directory / 'tls.pem').read_bytes(), before)
        self.assertFalse((directory / 'tls-transactions').exists())

    def test_tls_renewal_rejects_wrong_names_and_near_expiry(self):
        directory, replacement = self.root / 'registry', self.root / 'replacement'
        self.tls_identity(directory)
        self.tls_identity(replacement)
        before = (directory / 'tls.pem').read_bytes()
        for san, days in (('DNS:wrong.example,IP:127.0.0.1', '365'),
                          ('DNS:localhost,IP:127.0.0.2', '365'),
                          ('DNS:localhost,IP:127.0.0.1', '1')):
            registry.subprocess.run(['openssl', 'req', '-x509', '-key', str(replacement / 'tls-key.pem'),
                '-out', str(replacement / 'tls.pem'), '-days', days, '-subj', '/CN=localhost',
                '-addext', 'subjectAltName=' + san], check=True, capture_output=True)
            with self.subTest(san=san, days=days), patch.object(registry, 'DEPLOY', self.root), \
                 patch.object(registry, 'GATEWAY_LOCK', self.root / 'gateway.lock'), \
                 patch.object(registry, 'read_private', side_effect=lambda p: Path(p).read_text().strip()), \
                 patch.object(registry.os, 'fchown'), \
                 patch.object(registry, 'activate_registry', side_effect=AssertionError('invalid identity activated')):
                with self.assertRaises((ValueError, registry.subprocess.CalledProcessError)):
                    registry.renew_tls(replacement / 'tls.pem', replacement / 'tls-key.pem')
            self.assertEqual((directory / 'tls.pem').read_bytes(), before)

    def test_tls_renewal_crash_can_restore_previous_pair(self):
        directory, replacement = self.root / 'registry', self.root / 'replacement'
        self.tls_identity(directory)
        self.tls_identity(replacement)
        before = {name: (directory / name).read_bytes() for name in ('tls.pem', 'tls-key.pem')}
        def crash(): raise SystemExit('interrupted restart')
        with patch.object(registry, 'DEPLOY', self.root), \
             patch.object(registry, 'GATEWAY_LOCK', self.root / 'gateway.lock'), \
             patch.object(registry, 'read_private', side_effect=lambda p: Path(p).read_text().strip()), \
             patch.object(registry.os, 'fchown'), patch.object(registry, 'activate_registry', side_effect=crash):
            with self.assertRaises(SystemExit):
                registry.renew_tls(replacement / 'tls.pem', replacement / 'tls-key.pem')
            manifest, = registry.pending_transactions(directory / 'tls-transactions')
            # A crash may leave either file new; recovery handles partial replacement.
            (directory / 'tls.pem').write_bytes((replacement / 'tls.pem').read_bytes())
            helpers = SimpleNamespace(relabel=lambda paths: None,
                                      activate_gateway=lambda: registry.server_tls_context(directory))
            registry.recover_transaction(manifest, helpers, lambda *args: self.fail('TLS recovery must not use prices'))
        self.assertEqual({name: (directory / name).read_bytes() for name in before}, before)

    def test_service_runtime_is_copied_and_refreshed_without_checkout_dependency(self):
        source, installed = self.root / 'checkout', self.root / 'installed'
        for relative in ('scripts/pricetag', 'scripts/common', 'configs'):
            registry.shutil.copytree(ROOT / relative, source / relative,
                                     ignore=registry.shutil.ignore_patterns('__pycache__', '*.pyc'))
        lstat = Path.lstat
        def root_parent(path, *args, **kwargs):
            info = lstat(path, *args, **kwargs)
            if path in (installed, *installed.parents):
                return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
            return info
        with patch.object(registry, 'ROOT', source), patch.object(registry, 'INSTALL_ROOT', installed), \
             patch.object(Path, 'lstat', root_parent), patch.object(registry.os, 'chown'):
            first = registry.stage_runtime()
            asset = source / 'scripts/pricetag/registry-web/index.html'
            original = asset.read_bytes()
            asset.write_text('changed checkout asset')
            second = registry.stage_runtime()
        self.assertNotEqual(first, second)
        self.assertEqual((first.parent / 'registry-web/index.html').read_bytes(), original)
        self.assertEqual((second.parent / 'registry-web/index.html').read_text(), 'changed checkout asset')
        registry.shutil.rmtree(source)
        result = registry.subprocess.run([sys.executable, '-I', str(first), '--help'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('renew-tls', result.stdout)
        code = ('import runpy,sys; from pathlib import Path; '
                'sys.path.insert(0,str(Path(sys.argv[1]).parent)); '
                'm=runpy.run_path(sys.argv[1]); '
                'h=m["load_helpers"](); assert h.PRESETS; '
                'assert (m["ASSETS"]/"index.html").is_file(); '
                'm["patch_gateway"](*__import__("json").load(sys.stdin))')
        result = registry.subprocess.run([sys.executable, '-I', '-c', code, str(first)],
            input=json.dumps([self.gateway, None, DEFINITION, MODELS]), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in installed.rglob('*'):
            self.assertFalse(path.is_symlink())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755 if path.is_dir() else 0o644)

    def test_service_runtime_rejects_writable_parent(self):
        installed = self.root / 'installed'
        with patch.object(registry, 'INSTALL_ROOT', installed), self.assertRaisesRegex(ValueError, 'root-controlled'):
            registry.stage_runtime()
        self.assertFalse(installed.exists())

    def test_readiness_authenticates_the_tls_server_before_sending_bearer(self):
        trusted = self.root / 'trusted/registry'
        rogue = self.root / 'rogue/registry'
        trusted_context, rogue_context = self.tls_identity(trusted), self.tls_identity(rogue)
        class Store:
            calls = 0
            def list(self): self.calls += 1; return []
        for context, succeeds in ((rogue_context, False), (trusted_context, True)):
            store = Store()
            server = registry.make_server(('127.0.0.1', 0), store, 'synthetic-operator', tls_context=context)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with patch.object(registry, 'DEPLOY', trusted.parent), \
                     patch.object(registry, 'read_private', side_effect=lambda p: Path(p).read_text().strip()), \
                     patch.object(registry, 'REGISTRY_ADDRESS', server.server_address):
                    if succeeds:
                        registry.wait_ready('synthetic-operator', timeout=2)
                        self.assertGreater(store.calls, 0)
                    else:
                        with self.assertRaises(ValueError):
                            registry.wait_ready('synthetic-operator', timeout=.15)
                        self.assertEqual(store.calls, 0, 'untrusted listener must never receive an HTTP bearer')
            finally:
                server.shutdown(); server.server_close()

    def test_readiness_does_not_send_bearer_to_plaintext_impersonator(self):
        import socketserver
        captured = []
        class Capture(socketserver.BaseRequestHandler):
            def handle(self):
                captured.append(self.request.recv(4096))
                self.request.sendall(b'HTTP/1.0 200 OK\r\n\r\n{"models":[]}')
        server = socketserver.TCPServer(('127.0.0.1', 0), Capture)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with patch.object(registry, 'REGISTRY_ADDRESS', server.server_address), \
                 patch.object(registry, 'client_tls_context', return_value=registry.ssl.SSLContext(registry.ssl.PROTOCOL_TLS_CLIENT)):
                with self.assertRaises(ValueError): registry.wait_ready('synthetic-secret-bearer', timeout=.15)
            self.assertTrue(captured)
            self.assertNotIn(b'synthetic-secret-bearer', b''.join(captured))
        finally:
            server.shutdown(); server.server_close()

    def test_absolute_deadline_releases_slots_despite_trickled_headers(self):
        class Store:
            def list(self): return []
        with patch.object(registry, 'REQUEST_TIMEOUT', .15), patch.object(registry, 'MAX_CONNECTIONS', 2):
            server = registry.make_server(('127.0.0.1', 0), Store(), 'test-token')
            threading.Thread(target=server.serve_forever, daemon=True).start()
            clients = [socket.create_connection(server.server_address, timeout=1) for _ in range(2)]
            try:
                for client in clients: client.sendall(b'GET /api/v1/models HTTP/1.1\r\nHost: ')
                until = time.monotonic() + .35
                while time.monotonic() < until:
                    for client in clients:
                        try: client.sendall(b' ')
                        except OSError: pass
                    time.sleep(.02)
                connection = http.client.HTTPConnection(*server.server_address, timeout=1)
                connection.request('GET', '/api/v1/models', headers={'Authorization':'Bearer test-token'})
                self.assertEqual(connection.getresponse().status, 200)
                connection.close()
            finally:
                for client in clients: client.close()
                server.shutdown(); server.server_close()

    def test_tls_handshakes_are_bounded_without_blocking_accept(self):
        context = self.tls_identity(self.root / 'registry')
        client_context = registry.ssl.create_default_context(cafile=str(self.root / 'registry/tls.pem'))
        class Store:
            def list(self): return []
        with patch.object(registry, 'REQUEST_TIMEOUT', .15), patch.object(registry, 'MAX_CONNECTIONS', 2):
            server = registry.make_server(('127.0.0.1', 0), Store(), 'test-token', tls_context=context)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            idle = socket.create_connection(server.server_address, timeout=1)
            try:
                connection = http.client.HTTPSConnection(*server.server_address, context=client_context, timeout=1)
                connection.request('GET', '/api/v1/models', headers={'Authorization':'Bearer test-token'})
                self.assertEqual(connection.getresponse().status, 200)
                connection.close()
                time.sleep(.25)
                idle.settimeout(1)
                self.assertEqual(idle.recv(1), b'')
            finally:
                idle.close(); server.shutdown(); server.server_close()

    def test_absolute_body_deadline_prevents_mutation_after_trickle(self):
        class Store:
            calls = 0
            def register(self, value): self.calls += 1; return value
        store = Store()
        with patch.object(registry, 'REQUEST_TIMEOUT', .1):
            server = registry.make_server(('127.0.0.1', 0), store, 'test-token')
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with socket.create_connection(server.server_address, timeout=1) as client:
                    client.sendall(('POST /api/v1/models HTTP/1.1\r\nHost: 127.0.0.1:' + str(server.server_port) +
                        '\r\nAuthorization: Bearer test-token\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{').encode())
                    time.sleep(.2)
                    try: client.sendall(b'}')
                    except OSError: pass
                self.assertEqual(store.calls, 0)
            finally:
                server.shutdown(); server.server_close()

    def test_completed_request_does_not_time_out_a_valid_mutation(self):
        class Store:
            def register(self, value): time.sleep(.2); return value
        with patch.object(registry, 'REQUEST_TIMEOUT', .1):
            server = registry.make_server(('127.0.0.1', 0), Store(), 'test-token')
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                connection = http.client.HTTPConnection(*server.server_address, timeout=1)
                connection.request('POST', '/api/v1/models', '{}', {'Authorization':'Bearer test-token','Content-Type':'application/json'})
                self.assertEqual(connection.getresponse().status, 200)
                connection.close()
            finally:
                server.shutdown(); server.server_close()

    def test_strict_definitions_and_private_literal_origins(self):
        self.assertEqual(registry.validate_definition(DEFINITION, self.config), DEFINITION)
        bad = [dict(endpoint=x) for x in ('http://example.test:8000', 'http://127.0.0.1',
               'http://169.254.169.254', 'http://10.20.30.41:8000', 'https://10.20.30.40',
               'http://10.20.30.40:8000/v1/else', 'http://u:p@10.20.30.40:8000',
               'http://10.20.30.40:8000?x=y', 'http://0x0a141e28:8000', 'http://10.20.30.40:0', 'http://10.20.30.40:8000/', 'http://10.20.30.40:8000\n', '\x01http://10.20.30.40:8000', 'HTTP://10.20.30.40:8000', 'http://10.20.30.40:8000\\evil')]
        bad += [dict(context=262145), dict(output=32768), dict(context=True), dict(id='../bad'),
                dict(credential='secret-value'), dict(input_usd_per_million=float('nan')),
                dict(output_usd_per_million=-1), dict(extra='field'), dict(model='bad\nmodel')]
        for change in bad:
            with self.subTest(change=change), self.assertRaises(ValueError):
                registry.validate_definition(dict(DEFINITION, **change), self.config)
        with self.assertRaises(ValueError):
            registry.validate_config(dict(self.config, allowed_backends=['10.20.30.0/24']))

    def test_keyfiles_reject_permissions_and_symlinks(self):
        with patch.object(registry.os, 'fstat', side_effect=lambda fd: RootStat(os.stat(self.root / 'key'))):
            self.assertEqual(registry.read_private(self.root / 'key'), 'test-upstream-key')
        (self.root / 'key').chmod(0o644)
        with patch.object(registry.os, 'fstat', side_effect=lambda fd: RootStat(os.stat(self.root / 'key'))), self.assertRaises(ValueError):
            registry.read_private(self.root / 'key')
        (self.root / 'link').symlink_to(self.root / 'key')
        with self.assertRaises((ValueError, OSError)):
            registry.read_private(self.root / 'link')

    def test_probe_rejects_unconfirmed_model_limits(self):
        for data in ({'data': []}, {'data': [{'id': 'org/llama'}]},
                     {'data': [{'id': 'org/llama', 'max_model_len': 16384}]}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                registry.confirm_model(DEFINITION, data)
        registry.confirm_model(DEFINITION, {'data': [{'id': 'org/llama', 'max_model_len': 32768}]})

    def test_patch_preserves_existing_filters_and_updates_all_consumers(self):
        self.gateway['filter_chains'][0]['filters'].insert(1, {'filter': 'custom-audit', 'setting': 'keep'})
        original = copy.deepcopy(self.gateway)
        updated = registry.patch_gateway(self.gateway, None, DEFINITION, MODELS)
        self.assertEqual(self.gateway, original)
        old_chains = {c['name']: c for c in original['filter_chains']}
        chains = {c['name']: c for c in updated['filter_chains']}
        self.assertEqual(chains['anthropic'], old_chains['anthropic'])
        self.assertEqual(chains['dashboard'], old_chains['dashboard'])
        self.assertEqual(updated['admin'], original['admin'])
        fs = chains['openai']['filters']
        self.assertIn({'filter': 'custom-audit', 'setting': 'keep'}, fs)
        route = next(f for f in fs if f['filter'] == 'intelligent_route')
        self.assertTrue(route['body_authoritative'])
        self.assertEqual(route['candidates'][:2], next(f for f in old_chains['openai']['filters'] if f['filter'] == 'intelligent_route')['candidates'])
        cluster = route['candidates'][-1]['cluster']
        self.assertIn('org/llama', next(f for f in fs if f['filter'] == 'model_access')['models'])
        self.assertTrue(any(f.get('request_replace') == [{'pointer': '/model', 'value': 'org/llama'}] for f in fs))
        lb = next(f for f in fs if f['filter'] == 'load_balancer')['clusters'][-1]
        self.assertEqual(lb, {'name': cluster, 'endpoints': ['10.20.30.40:8000'], 'http': {'authority': '10.20.30.40:8000', 'application_provider': cluster}})
        key = next(f for f in fs if f['filter'] == 'credential_injection')['clusters'][-1]
        self.assertEqual(key['name'], cluster)
        self.assertEqual(key['header_prefix'], 'Bearer ')
        for name in ('edge', 'openai'):
            catalogs = [json.loads(f['body']) for f in chains[name]['filters'] if f['filter'] == 'static_response' and f['status'] == 200]
            self.assertIn('lab/llama', [m['id'] for m in catalogs[0]['data']])
        restored = registry.patch_gateway(updated, DEFINITION, None, MODELS + [registry.model_entry(DEFINITION)])
        self.assertEqual(restored, original)

    def test_removal_preserves_custom_per_model_filters(self):
        updated = registry.patch_gateway(self.gateway, None, DEFINITION, MODELS)
        fs = updated['filter_chains'][0]['filters']
        custom = {'filter': 'json_body', 'on_invalid': 'reject', 'request_add': [{'pointer': '/custom', 'value': True}],
                  'conditions': [{'when': {'methods': ['POST'], 'headers': {'X-Gateway-Model': DEFINITION['id']}}}]}
        fs.insert(0, custom)
        removed = registry.patch_gateway(updated, DEFINITION, None, MODELS + [registry.model_entry(DEFINITION)])
        self.assertIn(custom, removed['filter_chains'][0]['filters'])

    def test_file_transaction_restores_after_activation_failure(self):
        target = self.root / 'gateway.json'
        target.write_text('original')
        new = self.root / 'new.json'
        activations = []
        def activate():
            activations.append(target.read_text())
            if len(activations) == 1:
                raise RuntimeError('unhealthy')
        with patch.object(registry.os, 'fchown'), self.assertRaises(RuntimeError):
            registry.commit_files({target: b'changed', new: b'new'}, activate)
        self.assertEqual(target.read_text(), 'original')
        self.assertFalse(new.exists())
        self.assertEqual(activations, ['changed', 'original'])

    def test_recovery_directory_entries_are_synced_before_active_write(self):
        target = self.root / 'active.json'
        target.write_bytes(b'old')
        recovery = self.root / 'transactions'
        events = []
        sync, write = registry.os.fsync, registry.atomic_write
        def fsync(fd):
            info = os.fstat(fd)
            if stat.S_ISDIR(info.st_mode): events.append(('sync', info.st_ino))
            return sync(fd)
        def atomic(path, *args, **kwargs):
            if path == target: events.append(('active', None))
            return write(path, *args, **kwargs)
        with patch.object(registry.os, 'fchown'), patch.object(registry.os, 'fsync', side_effect=fsync), \
             patch.object(registry, 'atomic_write', side_effect=atomic):
            registry.commit_files({target: b'new'}, lambda: None, recovery=recovery)
        before = events[:events.index(('active', None))]
        self.assertIn(('sync', recovery.stat().st_ino), before)
        self.assertIn(('sync', recovery.parent.stat().st_ino), before)

    def test_recovery_directory_sync_failure_prevents_active_writes(self):
        target = self.root / 'active.json'
        target.write_bytes(b'old')
        recovery = self.root / 'transactions'
        sync = registry.os.fsync
        def fsync(fd):
            if recovery.exists() and os.fstat(fd).st_ino == recovery.stat().st_ino:
                raise OSError('injected recovery-directory sync failure')
            return sync(fd)
        activated = []
        with patch.object(registry.os, 'fchown'), patch.object(registry.os, 'fsync', side_effect=fsync), self.assertRaises(OSError):
            registry.commit_files({target: b'new'}, lambda: activated.append(True), recovery=recovery)
        self.assertEqual(target.read_bytes(), b'old')
        self.assertEqual(activated, [])

    def test_published_commit_marker_failure_stays_guarded_without_rollback(self):
        store = self.make_store()
        target = self.root / 'gateway/gateway.json'
        original = target.read_bytes()
        recovery = self.root / 'registry/transactions'
        write = registry.journal_write
        activations = []
        def fail_after_publish(path, value):
            write(path, value)
            if value['status'] == 'committed': raise OSError('injected post-rename fsync failure')
        with patch.object(registry, 'journal_write', side_effect=fail_after_publish), self.assertRaises(OSError):
            registry.commit_files({target: b'consistent-new'}, lambda: activations.append(target.read_bytes()), recovery=recovery)
        self.assertEqual(target.read_bytes(), b'consistent-new')
        self.assertEqual(activations, [b'consistent-new'])
        pending = registry.pending_transactions(recovery)
        self.assertEqual(len(pending), 1)
        manifest = pending[0]
        self.assertEqual(json.loads(manifest.read_text())['status'], 'committed')
        with self.assertRaises(ValueError): store.change(DEFINITION['id'], DEFINITION, 'test-key')
        with self.assertRaises(ValueError):
            registry.Registry(self.config, self.root, store.helpers, store.prices)
        registry.recover_transaction(manifest, store.helpers, store.prices)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(registry.pending_transactions(recovery), [])
        self.assertFalse((manifest.parent / 'recovery-required').exists())

    def test_unguarded_historical_commits_remain_nonrecoverable(self):
        store = self.make_store()
        folder = self.root / 'registry/transactions/old'
        folder.mkdir(parents=True)
        manifest = folder / 'manifest.json'
        manifest.write_text(json.dumps(dict(status='committed', files=[], metadata={})))
        self.assertEqual(registry.pending_transactions(folder.parent), [])
        with self.assertRaises(ValueError): registry.recover_transaction(manifest, store.helpers, store.prices)
        registry.Registry(self.config, self.root, store.helpers, store.prices)

    def test_guard_removal_sync_failure_never_rolls_back_committed_files(self):
        target = self.root / 'active.json'
        target.write_bytes(b'old')
        recovery = self.root / 'transactions'
        activated = []
        sync = registry.sync_directory
        def fail_after_remove(path):
            if path.name.startswith('change-') and (path / 'manifest.json').exists():
                status = json.loads((path / 'manifest.json').read_text())['status']
                if status == 'committed' and not (path / 'recovery-required').exists():
                    raise OSError('injected guard removal directory sync failure')
            sync(path)
        with patch.object(registry.os, 'fchown'), patch.object(registry, 'sync_directory', side_effect=fail_after_remove), self.assertRaises(OSError):
            registry.commit_files({target: b'new'}, lambda: activated.append(target.read_bytes()), recovery=recovery)
        self.assertEqual(target.read_bytes(), b'new')
        self.assertEqual(activated, [b'new'])

    def test_failed_guard_deletion_sync_blocks_restart_and_next_mutation_until_resynced(self):
        store = self.make_store()
        sync = registry.sync_directory
        def fail_after_remove(path):
            manifest = path / 'manifest.json'
            if manifest.exists() and json.loads(manifest.read_text())['status'] == 'committed' and not (path / 'recovery-required').exists():
                raise OSError('injected unsynced guard deletion')
            sync(path)
        with patch.object(registry, 'sync_directory', side_effect=fail_after_remove):
            with self.assertRaises(OSError): store.change(DEFINITION['id'], DEFINITION, 'test-key')
            snapshots = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file() and 'transactions' not in p.parts}
            price, keys, calls = copy.deepcopy(self.price_rows), self.secrets.copy(), len(self.calls)
            with self.subTest(operation='fresh constructor'), self.assertRaises(OSError):
                registry.Registry(self.config, self.root, store.helpers, store.prices)
            with self.subTest(operation='existing daemon mutation'), self.assertRaises(OSError):
                store.change(DEFINITION['id'], dict(DEFINITION, output=2048), 'test-key')
            for path, content in snapshots.items():
                self.assertEqual(path.read_bytes(), content, str(path))
            self.assertEqual(self.price_rows, price)
            self.assertEqual(self.secrets, keys)
            self.assertEqual(len(self.calls), calls)
        resumed = registry.Registry(self.config, self.root, store.helpers, store.prices)
        self.assertEqual(resumed.list(), [DEFINITION])
        resumed.change(DEFINITION['id'], dict(DEFINITION, output=2048), 'test-key')
        self.assertEqual(resumed.list()[0]['output'], 2048)

    def test_fresh_constructor_syncs_completed_unguarded_directories_before_reading_status(self):
        store = self.make_store()
        recovery = self.root / 'registry/transactions'
        folders = [recovery / name for name in ('older', 'newer')]
        for folder in folders:
            folder.mkdir(parents=True)
            (folder / 'manifest.json').write_text(json.dumps(dict(status='committed', files=[], metadata={})))
        events = []
        sync, read = registry.sync_directory, Path.read_text
        def directory_sync(path):
            events.append(('sync', path))
            sync(path)
        def read_text(path, *args, **kwargs):
            if path.name == 'manifest.json': events.append(('read', path.parent))
            return read(path, *args, **kwargs)
        with patch.object(registry, 'sync_directory', side_effect=directory_sync), patch.object(Path, 'read_text', read_text):
            registry.Registry(self.config, self.root, store.helpers, store.prices)
        for folder in folders:
            self.assertIn(('sync', folder), events)
            self.assertLess(events.index(('sync', folder)), events.index(('read', folder)))

    def make_store(self):
        for folder in ('registry', 'gateway', 'catalog', 'quadlets', 'units/995'):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
        for name, value in [('gateway/gateway.json', self.gateway), ('models.json', MODELS),
                            ('price-sources.json', {'mock/fixture': 'fixture'}),
                            ('catalog/models.json', [{k: m[k] for k in ('id', 'model', 'provider')} for m in MODELS])]:
            (self.root / name).write_text(json.dumps(value))
        for folder in ('quadlets', 'units/995'):
            (self.root / folder / 'pricetag-gateway.container').write_text('[Container]\nSecret=existing,type=env,target=CUSTOM_MOCK_API_KEY\n')
        self.calls, self.price_rows, self.activation_count = [], [], 0
        self.secrets = {'existing'}
        def service(*args, **kwargs):
            self.calls.append((args, kwargs))
            if args[:3] == ('podman', 'secret', 'create'): self.secrets.add(args[3])
            if args[:3] == ('podman', 'secret', 'rm'): self.secrets.discard(args[3])
            if args[:2] == ('podman', 'inspect'):
                return SimpleNamespace(stdout='/usr/local/bin/praxis-ai\n')
            return SimpleNamespace(stdout='', returncode=0)
        def prices(method, resource, payload=None):
            if method == 'GET': return copy.deepcopy(self.price_rows)
            self.price_rows[:] = [p for p in self.price_rows if p['Model'] != payload['model']]
            self.price_rows.append(dict(Model=payload['model'], Provider=payload['provider'], Managed=True,
                                       InputCost=payload['input_cost_per_mtok'], OutputCost=payload['output_cost_per_mtok'],
                                       CacheWriteCost=payload['cache_write_cost_per_mtok'], CacheReadCost=payload['cache_read_cost_per_mtok']))
            return {}
        def activate(): self.activation_count += 1
        helpers = SimpleNamespace(service=service, relabel=lambda paths: None, activate_gateway=activate)
        patches = [patch.object(registry, 'USER_UNITS', self.root / 'units'),
                   patch.object(registry, 'GATEWAY_LOCK', self.root / 'gateway.lock'),
                   patch.object(registry.pwd, 'getpwnam', return_value=SimpleNamespace(pw_uid=995, pw_gid=os.getgid())),
                   patch.object(registry.os, 'fchown')]
        for item in patches:
            item.start(); self.addCleanup(item.stop)
        return registry.Registry(self.config, self.root, helpers, prices)

    def test_full_lifecycle_retains_prices_and_permits_owned_readd(self):
        store = self.make_store()
        store.change(DEFINITION['id'], DEFINITION, 'test-upstream-key')
        self.assertEqual(store.list(), [DEFINITION])
        self.assertEqual(self.price_rows, [dict(Model='org/llama', Provider=registry.provider(DEFINITION), Managed=True,
                                             InputCost=0.2, OutputCost=0.4, CacheWriteCost=0.2, CacheReadCost=0.2)])
        candidate = [call for call in self.calls if call[0][:2] == ('podman', 'exec')][0]
        self.assertIn('--env', candidate[0])
        self.assertNotIn('test-upstream-key', ' '.join(candidate[0]))
        for folder in ('quadlets', 'units/995'):
            text = (self.root / folder / 'pricetag-gateway.container').read_text()
            self.assertIn('target=CUSTOM_MOCK_API_KEY', text)
            self.assertIn('target=REGISTRY_', text)
        store.remove(DEFINITION['id'])
        self.assertEqual(store.list(), [])
        self.assertEqual(len(self.price_rows), 1)
        self.assertEqual(json.loads((self.root / 'gateway/gateway.json').read_text()), self.gateway)
        store.change(DEFINITION['id'], DEFINITION, 'test-upstream-key')
        self.assertEqual(store.list(), [DEFINITION])
        self.assertEqual(self.activation_count, 3)

    def test_rejects_shared_upstream_and_unmanaged_historical_price(self):
        store = self.make_store()
        original = (self.root / 'gateway/gateway.json').read_bytes()
        for model in ('fixture', 'historical'):
            self.price_rows[:] = [dict(Model='historical', Provider='unmanaged', InputCost=1, OutputCost=2)]
            with self.assertRaises(ValueError):
                store.change(DEFINITION['id'], dict(DEFINITION, model=model), 'test-upstream-key')
        self.assertEqual((self.root / 'gateway/gateway.json').read_bytes(), original)
        self.assertEqual(self.activation_count, 0)

    def test_failed_activation_restores_configuration_and_previous_price(self):
        store = self.make_store()
        store.change(DEFINITION['id'], DEFINITION, 'test-upstream-key')
        original = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file() and 'transactions' not in p.parts}
        calls = []
        def fail_once():
            calls.append(True)
            if len(calls) == 1: raise RuntimeError('unhealthy')
        store.helpers.activate_gateway = fail_once
        with self.assertRaises(RuntimeError):
            store.change(DEFINITION['id'], dict(DEFINITION, input_usd_per_million=1), 'test-upstream-key')
        for path, value in original.items():
            self.assertEqual(path.read_bytes(), value, str(path))
        self.assertEqual(self.price_rows[0]['InputCost'], 0.2)
        self.assertEqual(store.list(), [DEFINITION])
        manifests = list((self.root / 'registry/transactions').glob('*/manifest.json'))
        self.assertTrue(manifests)
        statuses = [json.loads(p.read_text())['status'] for p in manifests]
        self.assertIn('rolled_back', statuses)
        for p in manifests:
            self.assertEqual(p.stat().st_mode & 0o077, 0)

    def test_preflight_failure_changes_no_active_files_or_prices(self):
        store = self.make_store()
        original = (self.root / 'gateway/gateway.json').read_bytes()
        original_service = store.helpers.service
        def fail(*args, **kwargs):
            if args[:2] == ('podman', 'exec'): raise RuntimeError('invalid candidate')
            return original_service(*args, **kwargs)
        store.helpers.service = fail
        with self.assertRaises(ValueError):
            store.change(DEFINITION['id'], DEFINITION, 'test-upstream-key')
        self.assertEqual((self.root / 'gateway/gateway.json').read_bytes(), original)
        self.assertEqual(self.price_rows, [])
        self.assertEqual(store.list(), [])
        self.assertEqual(self.secrets, {'existing'}, 'preflight failure must create no candidate secret')

    def test_only_failed_candidate_secret_is_removed_after_confirmed_rollback(self):
        store = self.make_store()
        store.change(DEFINITION['id'], DEFINITION, 'test-key')
        original_secrets = self.secrets.copy()
        calls = []
        def fail_once():
            calls.append(1)
            if len(calls) == 1: raise RuntimeError('activation failure')
        store.helpers.activate_gateway = fail_once
        with self.assertRaises(RuntimeError):
            store.change(DEFINITION['id'], dict(DEFINITION, output=2048), 'rotated-key')
        self.assertEqual(self.secrets, original_secrets)
        self.assertEqual(store.list(), [DEFINITION])
        manifests = list((self.root / 'registry/transactions').glob('*/manifest.json'))
        failed = next(json.loads(p.read_text()) for p in manifests if json.loads(p.read_text())['status']=='rolled_back')
        self.assertTrue(failed['metadata']['candidate_secret'].startswith('registry-'))
        self.assertNotIn(failed['metadata']['candidate_secret'], self.secrets)
        store.remove(DEFINITION['id'])
        self.assertEqual(self.secrets, original_secrets, 'committed secrets remain for backup replay')

    def test_cleanup_retry_after_engine_outage_does_not_replay_files_or_prices(self):
        store = self.make_store()
        service = store.helpers.service
        def unavailable(*args, **kwargs):
            if args[:3] == ('podman', 'secret', 'exists'):
                return SimpleNamespace(returncode=125)
            return service(*args, **kwargs)
        store.helpers.service = unavailable
        calls = []
        def activate():
            calls.append(1)
            if len(calls) == 1: raise RuntimeError('activation')
        store.helpers.activate_gateway = activate
        with self.assertRaises(RuntimeError): store.change(DEFINITION['id'], DEFINITION, 'key')
        manifest, = (self.root / 'registry/transactions').glob('*/manifest.json')
        journal = json.loads(manifest.read_text())
        self.assertEqual(journal['status'], 'rolled_back')
        self.assertEqual(journal['candidate_cleanup'], 'pending')
        self.assertIn(journal['metadata']['candidate_secret'], self.secrets)
        store.helpers.service = service
        store.helpers.activate_gateway = lambda: self.fail('cleanup retry must not restart')
        def prices(*args): self.fail('cleanup retry must not restore historical prices')
        registry.recover_transaction(manifest, store.helpers, prices)
        registry.recover_transaction(manifest, store.helpers, prices)
        self.assertEqual(self.secrets, {'existing'})
        self.assertEqual(json.loads(manifest.read_text())['candidate_cleanup'], 'complete')

    def test_failed_first_price_claim_can_be_reused_by_another_alias(self):
        store = self.make_store()
        calls = []
        def activate():
            calls.append(1)
            if len(calls) == 1: raise RuntimeError('activation')
        store.helpers.activate_gateway = activate
        with self.assertRaises(RuntimeError): store.change(DEFINITION['id'], DEFINITION, 'key')
        self.assertEqual(self.price_rows[0]['Provider'], registry.UNCLAIMED_PRICE)
        replacement = dict(DEFINITION, id='local/retry')
        store.change(replacement['id'], replacement, 'key')
        store.remove(replacement['id'])
        with self.assertRaisesRegex(ValueError, 'unmanaged price'):
            store.change(DEFINITION['id'], DEFINITION, 'key')

    def test_explicit_recovery_releases_ambiguous_new_price_claim(self):
        store = self.make_store()
        store.helpers.activate_gateway = lambda: (_ for _ in ()).throw(RuntimeError('unavailable'))
        prices = store.prices
        def outage(method, *args):
            if method == 'GET' and self.price_rows: raise OSError('management unavailable')
            return prices(method, *args)
        store.prices = outage
        with self.assertRaises(RuntimeError): store.change(DEFINITION['id'], DEFINITION, 'key')
        manifest, = registry.pending_transactions(self.root / 'registry/transactions')
        self.assertTrue(json.loads(manifest.read_text())['metadata']['price_was_absent'])
        store.helpers.activate_gateway = lambda: None
        registry.recover_transaction(manifest, store.helpers, prices)
        self.assertEqual(self.price_rows[0]['Provider'], registry.UNCLAIMED_PRICE)
        store.prices = prices
        replacement = dict(DEFINITION, id='local/recovered')
        store.change(replacement['id'], replacement, 'key')

    def test_secret_creation_failure_does_not_create_a_compensating_price_row(self):
        store = self.make_store()
        service = store.helpers.service
        def fail(*args, **kwargs):
            if args[:3] == ('podman', 'secret', 'create'): raise RuntimeError('creation failed')
            return service(*args, **kwargs)
        store.helpers.service = fail
        with self.assertRaises(RuntimeError): store.change(DEFINITION['id'], DEFINITION, 'key')
        self.assertEqual(self.price_rows, [])

    def test_uncertain_candidate_retained_until_successful_recovery(self):
        store = self.make_store()
        def fail(): raise RuntimeError('activation and recovery unavailable')
        store.helpers.activate_gateway = fail
        with self.assertRaises(RuntimeError): store.change(DEFINITION['id'], DEFINITION, 'test-key')
        pending = registry.pending_transactions(self.root / 'registry/transactions')
        self.assertEqual(len(pending), 1)
        journal = json.loads(pending[0].read_text())
        candidate = journal['metadata']['candidate_secret']
        self.assertIn(candidate, self.secrets)
        self.assertFalse(any(call[0][:3] == ('podman','secret','rm') for call in self.calls))
        store.helpers.activate_gateway = lambda: None
        registry.recover_transaction(pending[0], store.helpers, store.prices)
        self.assertEqual(self.secrets, {'existing'})
        self.assertEqual(store.list(), [])

    def test_candidate_cleanup_refuses_active_or_pending_references(self):
        store = self.make_store()
        folder = self.root / 'registry/transactions/failed'
        folder.mkdir(parents=True)
        manifest = folder / 'manifest.json'
        unit = self.root / 'quadlets/pricetag-gateway.container'
        candidate = 'registry-test-candidate'
        self.secrets.add(candidate)
        journal = dict(status='rolled_back', files=[], metadata=dict(candidate_secret=candidate, candidate_units=[str(unit)]))
        manifest.write_text(json.dumps(journal))
        unit.write_text('[Container]\nSecret=' + candidate + ',type=env,target=REGISTRY_TEST_API_KEY\n')
        self.assertFalse(registry.cleanup_candidate(manifest, journal, store.helpers))
        self.assertIn(candidate, self.secrets)
        unit.write_text('[Container]\n')
        other = folder.parent / 'pending'
        other.mkdir()
        (other / 'manifest.json').write_text(json.dumps(dict(status='pending', files=[])))
        self.assertFalse(registry.cleanup_candidate(manifest, journal, store.helpers))
        self.assertIn(candidate, self.secrets)
        (other / 'manifest.json').unlink()
        self.assertTrue(registry.cleanup_candidate(manifest, journal, store.helpers))
        self.assertNotIn(candidate, self.secrets)

    def test_cleanup_retry_marks_an_already_removed_candidate_complete(self):
        store = self.make_store()
        folder = self.root / 'registry/transactions/failed'
        folder.mkdir(parents=True)
        manifest = folder / 'manifest.json'
        journal = dict(status='rolled_back', files=[], candidate_cleanup='pending',
                       metadata=dict(candidate_secret='already-removed',
                                     candidate_units=[str(self.root / 'quadlets/pricetag-gateway.container')]))
        manifest.write_text(json.dumps(journal))
        def service(*args, **kwargs):
            self.assertEqual(args[:3], ('podman', 'secret', 'exists'))
            return SimpleNamespace(returncode=1)
        store.helpers.service = service
        registry.recover_transaction(manifest, store.helpers, store.prices)
        self.assertEqual(json.loads(manifest.read_text())['candidate_cleanup'], 'complete')

    def test_candidate_creation_has_durable_transaction_metadata(self):
        store = self.make_store()
        service = store.helpers.service
        def checked(*args, **kwargs):
            if args[:3] == ('podman', 'secret', 'create'):
                pending = registry.pending_transactions(self.root / 'registry/transactions')
                self.assertEqual(len(pending), 1)
                journal = json.loads(pending[0].read_text())
                self.assertEqual(journal['metadata']['candidate_secret'], args[3])
                self.assertEqual(len(journal['metadata']['candidate_units']), 2)
            return service(*args, **kwargs)
        store.helpers.service = checked
        store.change(DEFINITION['id'], DEFINITION, 'test-key')
        self.assertEqual(store.list(), [DEFINITION])

    def test_rates_match_management_precision_and_bounds(self):
        for rate in (1000000, 0.00001, 999999.99991, 10 ** 400):
            with self.subTest(rate=rate), self.assertRaises(ValueError):
                registry.validate_definition(dict(DEFINITION, input_usd_per_million=rate), self.config)
        for rate in (0, 0.0001, 999999.9999):
            registry.validate_definition(dict(DEFINITION, input_usd_per_million=rate), self.config)

    def test_pending_journal_blocks_writes_and_can_restore(self):
        store = self.make_store()
        target = self.root / 'gateway/gateway.json'
        original = target.read_bytes()
        def crash(): raise SystemExit('simulated abrupt interruption')
        # A recovery failure leaves a pending manifest, never a false success.
        with self.assertRaises(SystemExit):
            registry.commit_files({target: b'candidate'}, crash, recovery=self.root / 'registry/transactions')
        pending = registry.pending_transactions(self.root / 'registry/transactions')
        self.assertEqual(len(pending), 1)
        with self.assertRaises(ValueError): store.change(DEFINITION['id'], DEFINITION, 'test-key')
        store.helpers.activate_gateway = lambda: None
        registry.recover_transaction(pending[0], store.helpers, store.prices)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(registry.pending_transactions(self.root / 'registry/transactions'), [])

    def test_probe_authenticates_and_does_not_follow_redirects(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        requests = []
        class Backend(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                requests.append((self.path, self.headers.get('Authorization')))
                if self.path == '/v1/models':
                    self.send_response(302)
                    self.send_header('Location', 'http://127.0.0.1:' + str(self.server.server_port) + '/redirect-target')
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"data": []}')
        backend = HTTPServer(('127.0.0.1', 0), Backend)
        thread = threading.Thread(target=backend.serve_forever, daemon=True); thread.start()
        self.addCleanup(backend.server_close); self.addCleanup(backend.shutdown)
        with self.assertRaises(ValueError):
            registry.probe(dict(DEFINITION, endpoint='http://127.0.0.1:' + str(backend.server_port)), 'test-key')
        self.assertEqual(requests, [('/v1/models', 'Bearer test-key')])
        self.assertFalse(any(path == '/redirect-target' for path, _ in requests))

    def test_probe_absolute_deadline_bounds_progressing_headers_and_body(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        for headers in (True, False):
            closed = threading.Event()
            class Backend(BaseHTTPRequestHandler):
                def log_message(self, *args): pass
                def do_GET(self):
                    try:
                        self.connection.settimeout(.5)
                        if not headers:
                            self.send_response(200)
                            self.send_header('Content-Length', '10000')
                            self.end_headers()
                        for _ in range(100):
                            self.wfile.write(b'x' if headers else b' ')
                            self.wfile.flush()
                            time.sleep(.01)
                    except OSError:
                        pass
                    finally: closed.set()
            backend = ThreadingHTTPServer(('127.0.0.1', 0), Backend)
            threading.Thread(target=backend.serve_forever, daemon=True).start()
            try:
                item = dict(DEFINITION, endpoint='http://127.0.0.1:' + str(backend.server_port))
                started = time.monotonic()
                with patch.object(registry, 'PROBE_TIMEOUT', .12), self.assertRaises(ValueError):
                    registry.probe(item, 'synthetic-key')
                self.assertLess(time.monotonic() - started, .6)
                self.assertTrue(closed.wait(.6), 'probe must close its transport before returning')
            finally:
                backend.shutdown(); backend.server_close()

    def test_post_rejects_short_valid_json_and_accepts_correct_length(self):
        class Store:
            calls = 0
            def register(self, value): self.calls += 1; return value
        store = Store()
        server = registry.make_server(('127.0.0.1', 0), store, 'test-token')
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for length, status in ((4, 400), (2, 200)):
                with socket.create_connection(server.server_address, timeout=1) as client:
                    client.sendall(('POST /api/v1/models HTTP/1.1\r\nHost: 127.0.0.1:' + str(server.server_port) +
                        '\r\nAuthorization: Bearer test-token\r\nContent-Type: application/json\r\nContent-Length: ' +
                        str(length) + '\r\n\r\n{}').encode())
                    client.shutdown(socket.SHUT_WR)
                    self.assertIn((' ' + str(status) + ' ').encode(), client.recv(4096).split(b'\r\n')[0])
            self.assertEqual(store.calls, 1)
        finally:
            server.shutdown(); server.server_close()

    def test_idle_and_partial_headers_expire_before_dispatch(self):
        timeout = patch.object(registry, 'REQUEST_TIMEOUT', 0.05, create=True)
        timeout.start(); self.addCleanup(timeout.stop)
        server = registry.make_server(('127.0.0.1', 0), None, 'test-token')
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        for data in (b'', b'GET /api/v1/models HTTP/1.1\r\nHost: 127.0.0.1'):
            with self.subTest(data=data), socket.create_connection(server.server_address, timeout=0.5) as client:
                if data: client.sendall(data)
                client.settimeout(0.5)
                try: result = client.recv(1)
                except socket.timeout: self.fail('idle connection survived the parser timeout')
                self.assertEqual(result, b'', 'idle connection must close before headers finish')

    def test_connection_cap_rejects_excess_and_releases_slots(self):
        class Store:
            def list(self): return []
        limit = patch.object(registry, 'MAX_CONNECTIONS', 2, create=True)
        limit.start(); self.addCleanup(limit.stop)
        server = registry.make_server(('127.0.0.1', 0), Store(), 'test-token')
        self.addCleanup(server.server_close)
        started = []
        ready = threading.Event()
        setup = server.RequestHandlerClass.setup
        def observed(handler):
            setup(handler)
            started.append(1)
            if len(started) == 2: ready.set()
        server.RequestHandlerClass.setup = observed
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        first = socket.create_connection(server.server_address, timeout=1)
        second = socket.create_connection(server.server_address, timeout=1)
        self.addCleanup(first.close); self.addCleanup(second.close)
        self.assertTrue(ready.wait(1))
        with socket.create_connection(server.server_address, timeout=1) as excess:
            excess.settimeout(1)
            try: result = excess.recv(1)
            except socket.timeout: self.fail('excess connection consumed an unbounded handler')
            self.assertEqual(result, b'')
        self.assertEqual(len(started), 2, 'excess connection must not spawn a handler')
        request = ('GET /api/v1/models HTTP/1.1\r\nHost: 127.0.0.1:' + str(server.server_port) +
                   '\r\nAuthorization: Bearer test-token\r\nConnection: close\r\n\r\n').encode()
        first.sendall(request)
        self.assertIn(b'200', first.recv(4096).split(b'\r\n',1)[0])
        second.close()
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            try:
                conn = http.client.HTTPConnection(*server.server_address, timeout=0.2)
                conn.request('GET', '/api/v1/models', headers={'Authorization': 'Bearer test-token'})
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                response.read(); conn.close()
                break
            except (OSError, http.client.HTTPException):
                conn.close(); time.sleep(0.01)
        else: self.fail('connection slots were not released')

    def test_install_waits_for_authenticated_api_without_double_restart(self):
        token_path = self.root / 'registry/operator-token'
        token = 'test-installed-operator-token-12345'
        class Store:
            lists = 0
            def list(self): self.lists += 1; return []
        store = Store()
        context = self.tls_identity(self.root / 'registry')
        server = registry.make_server(('127.0.0.1', 0), store, token, tls_context=context)
        self.addCleanup(server.server_close)
        started, directory_events = [], []
        sync = registry.sync_directory
        def directory_sync(path):
            directory_events.append(path)
            sync(path)
        def command(args, **kwargs):
            started.append(args)
            if args == ['systemctl', 'restart', 'model-registry.service']:
                self.assertIn(self.root, directory_events, 'new registry directory entry must be durable before startup')
                timer = threading.Timer(0.15, lambda: threading.Thread(target=server.serve_forever, daemon=True).start())
                timer.start()
                self.addCleanup(server.shutdown)
            return SimpleNamespace(returncode=0)
        def private(path):
            return json.dumps(self.config) if path == self.root / 'config.json' else Path(path).read_text().strip()
        output = io.StringIO()
        (self.root / 'systemd').mkdir()
        with patch.object(registry, 'DEPLOY', self.root), patch.object(registry, 'SYSTEMD_UNITS', self.root / 'systemd'), \
             patch.object(registry, 'REGISTRY_ADDRESS', server.server_address, create=True), \
             patch.object(registry, 'read_private', side_effect=private), patch.object(registry, 'validate_config', return_value=self.config), \
             patch.object(registry.os, 'fchown'), patch.object(registry.secrets, 'token_urlsafe', return_value=token), \
             patch.object(registry, 'sync_directory', side_effect=directory_sync), \
             patch.object(registry, 'stage_runtime', return_value=Path('/usr/local/lib/praxis-model-registry/release-test/scripts/pricetag/model_registry.py')), \
             patch.object(registry.subprocess, 'run', side_effect=command), contextlib.redirect_stdout(output):
            registry.install(self.root / 'config.json')
            self.assertGreater(store.lists, 0, 'installer must observe authenticated API before success')
        self.assertIn('Local operator registry:', output.getvalue())
        unit = (self.root / 'systemd/model-registry.service').read_text()
        self.assertIn('ExecStart=/usr/bin/python3 -I /usr/local/lib/praxis-model-registry/release-test/', unit)
        self.assertNotIn(str(ROOT), unit)
        self.assertNotIn(['systemctl', 'enable', '--now', 'model-registry.service'], started)
        self.assertEqual(started.count(['systemctl', 'restart', 'model-registry.service']), 1)

    def test_readiness_times_out_without_disclosing_token(self):
        server = registry.make_server(('127.0.0.1', 0), None, 'unused')
        address = server.server_address
        server.server_close()
        started = time.monotonic()
        with patch.object(registry, 'REGISTRY_ADDRESS', address, create=True), \
             patch.object(registry, 'client_tls_context', return_value=registry.ssl.SSLContext(registry.ssl.PROTOCOL_TLS_CLIENT)), \
             self.assertRaises(ValueError) as error:
            registry.wait_ready('private-test-token', timeout=0.1)
        self.assertLess(time.monotonic() - started, 1)
        self.assertNotIn('private-test-token', str(error.exception))

    def test_http_auth_host_origin_and_escaped_delete(self):
        class Store:
            def list(self): return [DEFINITION]
            def register(self, value): return value
            def remove(self, value): self.removed = value
        store = Store()
        server = registry.make_server(('127.0.0.1', 0), store, 'test-operator-token')
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        port = server.server_port
        def request(method, path, headers=None, body=None):
            conn = http.client.HTTPConnection('127.0.0.1', port)
            conn.request(method, path, body, headers or {})
            res = conn.getresponse()
            result = res.status, dict(res.getheaders()), res.read()
            conn.close()
            return result
        self.assertEqual(request('GET', '/api/v1/models')[0], 401)
        auth = {'Authorization': 'Bearer test-operator-token'}
        self.assertEqual(request('GET', '/api/v1/models', auth)[0], 200)
        self.assertEqual(request('GET', '/api/v1/models?token=test-operator-token', auth)[0], 400)
        self.assertEqual(request('GET', '/api/v1/models', dict(auth, Host='evil.test'))[0], 403)
        self.assertEqual(request('GET', '/api/v1/models', dict(auth, Origin='http://evil.test'))[0], 403)
        self.assertEqual(request('POST', '/api/v1/models', auth, '{}')[0], 415)
        status, headers, body = request('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn("script-src 'self'", headers['Content-Security-Policy'])
        self.assertNotIn(b'test-operator-token', body)
        self.assertEqual(request('DELETE', '/api/v1/models/lab%2Fllama', auth)[0], 200)
        self.assertEqual(store.removed, 'lab/llama')


if __name__ == '__main__': unittest.main()
