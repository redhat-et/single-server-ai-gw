#!/usr/bin/env python3
"""Qualify a MaaS Single Server AI Gateway-profile image with disposable PostgreSQL and synthetic keys."""
import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts/pricetag'))
from prepare import POSTGRES


def podman(*args):
    return subprocess.run(['podman', *map(str, args)], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True)
    parser.add_argument('--previous-image', help='Optional Python enmaas-api image to seed migration compatibility')
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    prefix = 'maas-contract-' + uuid.uuid4().hex[:12]
    db, api = prefix + '-db', prefix + '-api'
    checks = []
    report = {'passed': False, 'checks': checks}
    os.umask(0o077)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = ''

    def request(method, path, body=None, user='alice', group='system:authenticated'):
        headers = {'Content-Type': 'application/json'}
        if user:
            headers.update({'X-MaaS-Username': user, 'X-MaaS-Group': json.dumps([group])})
        req = urllib.request.Request(base + path, method=method, headers=headers,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with opener.open(req, timeout=10) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, {}

    def ready():
        for _ in range(90):
            try:
                if request('GET', '/health', user=None)[0] == 200:
                    return
            except (OSError, ValueError):
                pass
            time.sleep(1)
        raise AssertionError('key service readiness')

    def create(user, name='test'):
        status, result = request('POST', '/v1/api-keys', {'name': name, 'expiresIn': '1h'}, user)
        assert status == 201 and result.get('key') and result.get('id'), 'key creation contract'
        return result

    def valid(key):
        status, result = request('POST', '/internal/v1/api-keys/validate', {'key': key}, user=None)
        assert status == 200, 'validation status'
        return result.get('valid')

    def check(name, condition):
        checks.append({'name': name, 'passed': bool(condition)})
        print(('PASS: ' if condition else 'FAIL: ') + name, flush=True)

    try:
        podman('network', 'create', prefix)
        with tempfile.TemporaryDirectory(prefix=prefix) as directory:
            directory = Path(directory)
            password = secrets.token_hex(24)
            pg_env = directory / 'postgres.env'
            pg_env.write_text('POSTGRES_PASSWORD=' + password + '\n')
            podman('run', '-d', '--name', db, '--network', prefix, '--network-alias', 'db',
                   '--env-file', pg_env, '--tmpfs', '/var/lib/postgresql/data:rw,size=1g,mode=1777',
                   '-e', 'PGDATA=/var/lib/postgresql/data/pgdata', POSTGRES)
            for _ in range(90):
                try:
                    # Wait for the final TCP server, not initdb's temporary Unix socket.
                    podman('exec', db, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres')
                    break
                except subprocess.CalledProcessError:
                    time.sleep(1)
            else:
                raise AssertionError('database readiness')
            podman('exec', db, 'createdb', '-U', 'postgres', 'maas')
            env = directory / 'maas.env'
            dsn = f'DATABASE_URL=postgres://postgres:{password}@db:5432/maas?sslmode=disable\n'
            common = ['--network', prefix, '--read-only', '--cap-drop', 'all',
                      '--security-opt', 'no-new-privileges', '--user', '1001:1001',
                      '--memory', '512m', '--pids-limit', '256', '--env-file', env]
            prior = None
            if args.previous_image:
                env.write_text(dsn + 'TENANT=models-as-a-service\nAPI_KEY_MAX_EXPIRATION_DAYS=90\nMETRICS_ENABLED=false\nPYTHONDONTWRITEBYTECODE=1\n')
                podman('run', '--rm', *common, args.previous_image, 'python', '-m', 'app.migrate')
                podman('run', '-d', '--name', api, *common, '-p', '127.0.0.1::8080', args.previous_image)
                base = 'http://' + podman('port', api, '8080/tcp')
                ready()
                prior = create('prior-user')
                podman('rm', '-f', api)
            env.write_text(dsn + 'MAAS_DEPLOYMENT_PROFILE=enmaas\nMAAS_SUBSCRIPTION_MODE=standalone\n'
                           'TENANT_NAME=models-as-a-service\nMAAS_ADMIN_USERS=admin\n'
                           'API_KEY_MAX_EXPIRATION_DAYS=90\nMETRICS_SECURE=false\n'
                           'ADDRESS=0.0.0.0:8080\nKUBECONFIG=/nonexistent\n')
            podman('run', '-d', '--name', api, *common, '-p', '127.0.0.1::8080', args.image)
            base = 'http://' + podman('port', api, '8080/tcp')
            ready()
            check('cluster-free hardened startup', True)
            if prior:
                check('pre-existing Python-service key remains valid', valid(prior['key']))
            alice = create('alice'); bob = create('bob')
            check('create and validate', valid(alice['key']) and valid(bob['key']))
            check('finite lifetime ceiling', request('POST', '/v1/api-keys', {'name': 'too-long', 'expiresIn': '91d'})[0] == 400)
            status, result = request('POST', '/v1/api-keys/search', {'filters': {'username': 'bob'}})
            check('personal search cannot list another user', status == 403 or (status == 200 and all(r['username'] == 'alice' for r in result.get('data', []))))
            check('personal revoke cannot affect another user', request('DELETE', '/v1/api-keys/' + bob['id'])[0] in (403, 404) and valid(bob['key']))
            status, result = request('POST', '/v1/api-keys/search', {'filters': {'username': 'bob'}}, 'admin')
            check('configured administrator can search target user', status == 200 and any(r['id'] == bob['id'] for r in result.get('data', [])))
            check('group spoof does not grant administrator', request('DELETE', '/v1/api-keys/' + bob['id'], user='alice', group='single-server-admin')[0] in (403, 404))
            status, result = request('POST', '/v1/api-keys/bulk-revoke', {'username': 'alice', 'dryRun': True})
            check('owner bulk-revoke dry-run', status == 200 and result.get('revokedCount') == 1 and valid(alice['key']))
            check('cross-user bulk revoke denied', request('POST', '/v1/api-keys/bulk-revoke', {'username': 'bob'})[0] == 403 and valid(bob['key']))
            status, result = request('POST', '/v1/api-keys/bulk-revoke', {'username': 'alice'})
            check('owner bulk revoke and unrelated key isolation', status == 200 and result.get('revokedCount') == 1 and not valid(alice['key']) and valid(bob['key']))
            check('individual revocation', request('DELETE', '/v1/api-keys/' + bob['id'], user='bob')[0] == 200 and not valid(bob['key']))
            retained = create('restart-user')
            podman('restart', api); ready()
            check('restart preserves keys and migrations', valid(retained['key']) and not valid(bob['key']))
            schema = podman('exec', db, 'psql', '-XAt', '-U', 'postgres', '-d', 'maas', '-c',
                            "SELECT version::text || ':' || dirty::text FROM schema_migrations")
            index = podman('exec', db, 'psql', '-XAt', '-U', 'postgres', '-d', 'maas', '-c',
                           "SELECT indisvalid FROM pg_index JOIN pg_class ON indexrelid=oid WHERE relname='idx_api_keys_labels_gin'")
            check('schema v6 and valid labels index', schema == '6:false' and index == 't')
            report['passed'] = all(c['passed'] for c in checks)
    except (OSError, ValueError, AssertionError, subprocess.SubprocessError) as error:
        report['error_type'] = type(error).__name__
        print('Contract stopped; credential-bearing diagnostics suppressed', file=sys.stderr)
    finally:
        for name in (api, db):
            subprocess.run(['podman', 'rm', '-f', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(['podman', 'network', 'rm', prefix], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + '\n')
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
