#!/usr/bin/env python3
"""Smoke-test the two application images against disposable PostgreSQL."""
import argparse
from contextlib import contextmanager
import http.client
import json
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts/pricetag'))
from prepare import POSTGRES
from maas_transport import CA_DIR, MAAS_HOST, TLS_DIR, VALIDATE_PATH, origin, server_tls
from maas_tls_fixture import bundle, mount_options

METERING_ORIGIN = 'https://gateway.example'
OWNER_LABEL = 'io.single-server-ai-gw.component-test'


def podman(*args, **kwargs):
    return subprocess.run(['podman', *map(str, args)], check=True, text=True,
                          stdout=subprocess.PIPE, **kwargs).stdout.strip()


def full_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise RuntimeError('Podman did not return a full resource ID')
    return value


def owned_id(kind, name, owner):
    info, = json.loads(podman(kind, 'inspect', name, stderr=subprocess.PIPE))
    if kind == 'network':
        actual, labels, identity = info['name'], info.get('labels'), info['id']
    else:
        actual, labels, identity = info['Name'], info['Config'].get('Labels'), info['Id']
    if actual != name or (labels or {}).get(OWNER_LABEL) != owner:
        raise RuntimeError('Podman resource does not belong to this fixture')
    return full_id(identity)


def verify_absent(kind, identity):
    result = subprocess.run(['podman', kind, 'exists', identity], check=False,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode != 1:
        raise RuntimeError('Podman did not confirm resource absence')


@contextmanager
def fixture_resources(network):
    # Create may leave a resource even if Podman fails to return its ID.
    owner = secrets.token_hex(16)
    label = f'{OWNER_LABEL}={owner}'
    containers = {}
    network_id = None
    root = Path(tempfile.mkdtemp(prefix='pricetag-image-test-'))
    completed = False

    def run(name, *args):
        containers[name] = None
        identity = full_id(podman('run', '-d', '--name', name, '--label', label, *args))
        containers[name] = identity
        return identity

    try:
        podman('network', 'create', '--label', label, network)
        network_id = owned_id('network', network, owner)
        yield root, run
        completed = True
    finally:
        errors = []

        def cleanup(message, action, *args, **kwargs):
            try:
                return action(*args, **kwargs)
            except (Exception, KeyboardInterrupt):
                errors.append(message)

        for name, identity in reversed(containers.items()):
            if identity is None:
                identity = cleanup(f'cannot verify ownership of container {name}',
                                   owned_id, 'container', name, owner)
            if identity is not None:
                # A positional ID can fall back to a name in Podman.
                cleanup(f'cannot remove container {name}', podman,
                        'container', 'rm', '-f', '--time', '0', '--volumes',
                        '--filter', f'id={identity}', stderr=subprocess.PIPE)
                cleanup(f'cannot confirm absence of container {name}', verify_absent, 'container', identity)
        if network_id is None:
            network_id = cleanup('cannot verify ownership of fixture network', owned_id, 'network', network, owner)
        if network_id is not None:
            cleanup('cannot remove fixture network', podman, 'network', 'rm', network_id, stderr=subprocess.PIPE)
            cleanup('cannot confirm absence of fixture network', verify_absent, 'network', network_id)
        cleanup('cannot remove private scratch directory', shutil.rmtree, root)
        if cleanup('cannot verify scratch removal', root.exists):
            errors.append('private scratch directory still exists')
        if errors:
            message = 'fixture cleanup failed: ' + '; '.join(errors)
            if completed:
                raise RuntimeError(message)
            print(message, file=sys.stderr)


def status(url, data=None):
    request = urllib.request.Request(url, data=data, headers={'Content-Type': 'application/json'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=3) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def ready(url):
    for _ in range(90):
        try:
            if status(url) == 200:
                return
        except OSError:
            pass
        time.sleep(1)
    raise RuntimeError('Service did not become ready: ' + url)


def verify_metering_login(url, key, *, trusted):
    # This host hop goes directly to the disposable loopback-published PriceTag
    # port. PriceTag itself must make the key-validation request over MaaS TLS.
    client = http.client.HTTPConnection(urllib.parse.urlsplit(url).netloc, timeout=5)
    try:
        client.request('POST', '/login', urllib.parse.urlencode({'api_key': key}), {
            'Content-Type': 'application/x-www-form-urlencoded',
            'Origin': METERING_ORIGIN, 'Sec-Fetch-Site': 'same-origin',
        })
        with client.getresponse() as response:
            location = response.getheader('Location', '')
            session = any(name.lower() == 'set-cookie' and value.startswith('metering_session=')
                          for name, value in response.getheaders())
            expected = (session and location.startswith('/') and not location.startswith('/login')
                        if trusted else not session and location == '/login?error=invalid')
            if response.status != 302 or not expected:
                raise RuntimeError('PriceTag MaaS HTTPS login did not match the expected trust result')
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--maas-image', required=True)
    parser.add_argument('--metering-image', required=True)
    parser.add_argument('--maas-tls', action='store_true',
                        help='exercise a verified HTTPS MaaS listener with compatible PriceTag')
    args = parser.parse_args()
    prefix = 'pricetag-ci-' + uuid.uuid4().hex[:12]
    db, maas, metering = (f'{prefix}-{role}' for role in ('db', 'maas', 'metering'))
    with fixture_resources(prefix) as (root, run):
        # Synthetic credentials only; nothing is published beyond loopback.
        password = secrets.token_hex(24)
        pg_env = root / 'postgres.env'
        pg_env.write_text('POSTGRES_PASSWORD=' + password + '\n')
        pg_env.chmod(0o600)
        # The image account creates its own 0700 PGDATA below a writable
        # tmpfs (root-owned on podman 5), so no chown of the mount is
        # needed; 1 GiB holds bootstrap databases plus WAL.
        db = run(db, '--network', prefix, '--network-alias', 'db',
                 '--env-file', pg_env, '--tmpfs', '/var/lib/postgresql/data:rw,size=1g,mode=1777',
                 '-e', 'PGDATA=/var/lib/postgresql/data/pgdata', POSTGRES)
        for _ in range(90):
            if subprocess.run(['podman', 'exec', db, 'pg_isready', '-U', 'postgres'],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError('PostgreSQL did not become ready')
        for database in ('maas', 'metering'):
            podman('exec', db, 'createdb', '-U', 'postgres', database)
        maas_mounts, metering_mounts = [], []
        ca = None
        maas_host = MAAS_HOST if args.maas_tls else 'maas'
        internal = origin(args.maas_tls, f'{maas_host}:8080')
        tls_environment = ''
        if args.maas_tls:
            source = bundle(root / 'maas-input')
            (root / TLS_DIR).mkdir(mode=0o700)
            (root / CA_DIR).mkdir(mode=0o700)
            for name in ('server.pem', 'server.key'):
                shutil.copyfile(source / name, root / TLS_DIR / name)
                (root / TLS_DIR / name).chmod(0o600)
            ca = source / 'ca.pem'
            mounted_ca = root / CA_DIR / 'ca.pem'
            shutil.copyfile(bundle(root / 'wrong-ca') / 'ca.pem', mounted_ca)
            maas_mounts = mount_options(root, 'maas')
            metering_mounts = mount_options(root, 'metering')
            tls_environment = ''.join(f'{key}={value}\n' for key, value in server_tls().items())
        maas_env = root / 'maas.env'
        # Synthetic credentials only; the env file is read client-side by
        # podman, so it never needs to be readable inside a container.
        maas_env.write_text(f'DATABASE_URL=postgres://postgres:{password}@db:5432/maas?sslmode=disable\n'
                            'TENANT_NAME=models-as-a-service\nAPI_KEY_MAX_EXPIRATION_DAYS=90\n'
                            'MAAS_DEPLOYMENT_PROFILE=enmaas\nMAAS_SUBSCRIPTION_MODE=standalone\n'
                            'MAAS_ADMIN_USERS=admin\nMETRICS_SECURE=false\nADDRESS=0.0.0.0:8080\n'
                            + tls_environment)
        maas_env.chmod(0o600)
        common = ['--network', prefix, '--read-only', '--cap-drop', 'all',
                  '--security-opt', 'no-new-privileges', '--user', '1001:1001', '--http-proxy=false',
                  '-p', '127.0.0.1::8080']
        maas = run(maas, *common, '--network-alias', maas_host,
                   '--env-file', maas_env, *maas_mounts, args.maas_image)
        maas_url = origin(args.maas_tls, podman('port', maas, '8080/tcp'))
        import runpy
        runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts/pricetag/maas-ready.py'))['verify'](maas_url, ca=ca)
        env = root / 'metering.env'
        # Keep upstream's HTTP allowance in the disposable legacy fixture only.
        metering_transport = 'MAAS_VALIDATE_ALLOW_HTTP=true\n'
        if args.maas_tls:
            metering_transport = (f'MAAS_API_URL={internal}\nKEY_SERVICE_URL={internal}\n'
                                  'MAAS_API_CA_FILE=/etc/pricetag-maas-ca/ca.pem\nDEPLOYMENT_MODE=standalone\n'
                                  f'MANAGEMENT_PUBLIC_ORIGIN={METERING_ORIGIN}\n'
                                  f'MANAGEMENT_API_SECRET={secrets.token_hex(32)}\n')
        env.write_text(f'DATABASE_URL=postgres://postgres:{password}@db:5432/metering?sslmode=disable\n'
                       'M2M_AUTH_REQUIRED=true\nM2M_SHARED_SECRET=' + secrets.token_hex(32) + '\n'
                       'SESSION_SECRET=' + secrets.token_hex(32) + '\n'
                       f'MAAS_VALIDATE_URL={internal}{VALIDATE_PATH}\n'
                       + metering_transport)
        env.chmod(0o600)
        metering = run(metering, *common, '--env-file', env, *metering_mounts, args.metering_image)
        metering_url = 'http://' + podman('port', metering, '8080/tcp')
        ready(metering_url + '/ready')
        if status(metering_url + '/api/v1/events', b'{}') != 401:
            raise RuntimeError('Metering accepted a request without machine credentials')
        if args.maas_tls:
            key_file = root / 'recipient.key'
            maas_key = Path(__file__).resolve().parents[2] / 'scripts/pricetag/maas-key'
            subprocess.run([sys.executable, maas_key, 'create', '--subject', 'tls-smoke',
                            '--url', maas_url, '--ca', ca, '--output', key_file],
                           check=True, stdout=subprocess.DEVNULL)
            key = key_file.read_text().strip()
            verify_metering_login(metering_url, key, trusted=False)
            shutil.copyfile(ca, mounted_ca)
            podman('restart', metering)
            metering_url = 'http://' + podman('port', metering, '8080/tcp')
            ready(metering_url + '/ready')
            verify_metering_login(metering_url, key, trusted=True)
            print('PASS: PriceTag login rejected under the wrong CA and accepted the same key under the trusted CA')
        # Both services migrate their databases at startup, without Kubernetes.
        for database in ('maas', 'metering'):
            count = podman('exec', db, 'psql', '-U', 'postgres', '-d', database, '-Atc',
                           "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'")
            if int(count) == 0:
                raise RuntimeError(database + ' migrations created no tables')
        print('PASS: standalone readiness, database migrations and metering authentication')


if __name__ == '__main__':
    main()
