#!/usr/bin/env python3
"""Small fixture controls for HTTPS login responses and owned cleanup."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location(
    'component_images', Path(__file__).with_name('component-images.py'))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


class FixtureTests(unittest.TestCase):
    def test_login_requires_expected_redirect_and_session(self):
        for trusted, status, location, session, passes in [
            (False, 302, '/login?error=invalid', False, True),
            (True, 302, '/', True, True),
            (False, 503, '', False, False),
            (False, 302, '/login?error=invalid', True, False),
            (True, 302, '/login?error=invalid', False, False),
            (True, 302, '/', False, False),
        ]:
            with self.subTest(trusted=trusted, status=status, session=session):
                client = MagicMock()
                response = client.getresponse.return_value.__enter__.return_value
                response.status = status
                response.getheader.return_value = location
                response.getheaders.return_value = [('Set-Cookie', 'metering_session=synthetic')] if session else []
                with patch.object(fixture.http.client, 'HTTPConnection', return_value=client):
                    if passes:
                        fixture.verify_metering_login('http://127.0.0.1:8080', 'fixture-key', trusted=trusted)
                    else:
                        with self.assertRaises(RuntimeError):
                            fixture.verify_metering_login('http://127.0.0.1:8080', 'fixture-key', trusted=trusted)
                client.close.assert_called_once()

    def test_cleanup_preserves_foreign_containers_and_recovers_owned_creates(self):
        net, first, second = ('1' * 64, '2' * 64, '3' * 64)
        for owns_second in (True, False):
            with self.subTest(owns_second=owns_second):
                initiating = KeyboardInterrupt('create result lost')
                owner = 'test-owner'
                network = json.dumps([{'name': 'bridge', 'id': net, 'labels': {fixture.OWNER_LABEL: owner}}])
                pending = json.dumps([{'Name': 'second', 'Id': second,
                                       'Config': {'Labels': {fixture.OWNER_LABEL: owner if owns_second else 'foreign'}}}])
                with patch.object(fixture.secrets, 'token_hex', return_value=owner), \
                        patch.object(fixture, 'podman',
                                     side_effect=['bridge', network, first, initiating, pending] +
                                     [''] * (3 if owns_second else 2)) as commands, \
                        patch.object(fixture, 'verify_absent', side_effect=[OSError(), None, None]) as absence, \
                        contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(KeyboardInterrupt) as raised:
                        with fixture.fixture_resources('bridge') as (root, run):
                            run('first', 'image')
                            run('second', 'image')
                self.assertIs(raised.exception, initiating)
                self.assertFalse(root.exists())
                removed = [call.args[-1] for call in commands.call_args_list if call.args[1] == 'rm']
                self.assertEqual(removed, ([f'id={second}'] if owns_second else []) + [f'id={first}', net])
                self.assertEqual(absence.call_args.args, ('network', net))

    def test_foreign_network_is_never_removed_after_create_refusal(self):
        initiating = subprocess.CalledProcessError(125, ['podman', 'network', 'create'])
        foreign = json.dumps([{'name': 'bridge', 'id': '1' * 64}])
        with patch.object(fixture, 'podman', side_effect=[initiating, foreign]) as commands, \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                with fixture.fixture_resources('bridge'):
                    self.fail('fixture ran after a network collision')
        self.assertIs(raised.exception, initiating)
        self.assertEqual([call.args[1] for call in commands.call_args_list], ['create', 'inspect'])

    def test_cleanup_failure_fails_successful_body(self):
        with patch.object(fixture, 'podman', side_effect=['bridge', OSError()]), \
                patch.object(fixture, 'owned_id', return_value='1' * 64), \
                patch.object(fixture, 'verify_absent'):
            with self.assertRaisesRegex(RuntimeError, 'cannot remove fixture network'):
                with fixture.fixture_resources('bridge'):
                    pass


if __name__ == '__main__':
    unittest.main(verbosity=2)
