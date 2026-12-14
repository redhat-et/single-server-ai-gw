"""Root-operated standalone model registry. No public gateway management route."""
import argparse
import copy
from decimal import Decimal
import fcntl
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.machinery
import importlib.util
import ipaddress
import json
import math
import os
from pathlib import Path
import pwd
import re
import secrets
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit, unquote
import urllib.request
import urllib.error
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = Path('/etc/praxis-pricetag')
USER_UNITS = Path('/etc/containers/systemd/users')
GATEWAY_LOCK = Path('/run/lock/praxis-gateway.lock')
SYSTEMD_UNITS = Path('/etc/systemd/system')
REGISTRY_ADDRESS = ('127.0.0.1', 18088)
REQUEST_TIMEOUT = 30
MAX_CONNECTIONS = 16
FIELDS = {'id', 'model', 'endpoint', 'context', 'output', 'credential',
          'input_usd_per_million', 'output_usd_per_million'}
ID = r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}'
PRIVATE = [ipaddress.ip_network(x) for x in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')]
ASSETS = Path(__file__).with_name('registry-web')


def read_private(path):
    """Only root-owned private regular files; never include their content in errors."""
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise ValueError('expected root-owned private regular file')
        value = source.read(262145)
    if len(value) > 262144:
        raise ValueError('private file exceeds size limit')
    return value.decode('utf-8').strip()


def validate_config(config):
    if not isinstance(config, dict) or set(config) != {'allowed_backends', 'credentials'}:
        raise ValueError('config requires allowed_backends and credentials')
    if not isinstance(config['allowed_backends'], list) or not config['allowed_backends']:
        raise ValueError('configure at least one private IPv4 /32 backend')
    for value in config['allowed_backends']:
        try:
            network = ipaddress.ip_network(value)
        except (ValueError, TypeError):
            raise ValueError('invalid backend /32') from None
        if network.version != 4 or network.prefixlen != 32 or not any(network.network_address in n for n in PRIVATE):
            raise ValueError('backends must be RFC1918 IPv4 /32 entries')
    if not isinstance(config['credentials'], dict) or not config['credentials']:
        raise ValueError('configure credential aliases')
    for alias, value in config['credentials'].items():
        if not isinstance(alias, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,31}', alias):
            raise ValueError('invalid credential alias')
        if not isinstance(value, str) or not Path(value).is_absolute() or '..' in Path(value).parts:
            raise ValueError('credential paths must be absolute without traversal')
        # Parent directories must not allow unprivileged replacement or symlink traversal.
        for parent in Path(value).parents:
            if parent.is_symlink() or parent.stat().st_uid != 0 or parent.stat().st_mode & 0o022:
                raise ValueError('credential path parents must be root-owned and not writable by others')
    return config


def validate_definition(item, config):
    if not isinstance(item, dict) or set(item) != FIELDS:
        raise ValueError('definition requires exactly: ' + ', '.join(sorted(FIELDS)))
    for field in ('id', 'model'):
        if not isinstance(item[field], str) or not re.fullmatch(ID, item[field]):
            raise ValueError('invalid ' + field)
    if type(item['context']) is not int or type(item['output']) is not int or not 0 < item['output'] < item['context'] <= 262144:
        raise ValueError('limits require 0 < output < context <= 262144')
    for field in ('input_usd_per_million', 'output_usd_per_million'):
        rate = item[field]
        if (type(rate) not in (int, float) or not 0 <= rate <= 999999.9999 or not math.isfinite(rate)
                or Decimal(str(rate)) * 10000 != (Decimal(str(rate)) * 10000).to_integral_value()):
            raise ValueError('rates must be finite, 0–999999.9999 with at most four decimal places')
    if not isinstance(item['credential'], str) or item['credential'] not in config['credentials']:
        raise ValueError('unknown credential alias')
    try:
        if not isinstance(item['endpoint'], str) or any(c.isspace() for c in item['endpoint']):
            raise ValueError()
        parsed = urlsplit(item['endpoint'])
        address = ipaddress.IPv4Address(parsed.hostname)
        if (item['endpoint'] != 'http://' + parsed.netloc or parsed.scheme != 'http' or parsed.username or parsed.password or parsed.path != ''
                or parsed.query or parsed.fragment or '?' in item['endpoint'] or '#' in item['endpoint']
                or not any(address in n for n in PRIVATE) or str(address) != parsed.hostname
                or not 1 <= (parsed.port if parsed.port is not None else 80) <= 65535
                or not any(address == ipaddress.ip_network(n).network_address for n in config['allowed_backends'])
                or parsed.netloc != str(address) + ((':' + str(parsed.port)) if parsed.port is not None else '')):
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ValueError('endpoint must be an allowlisted private IPv4 HTTP origin') from None
    return copy.deepcopy(item)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def confirm_model(item, catalog):
    if not isinstance(catalog, dict) or not isinstance(catalog.get('data'), list):
        raise ValueError('upstream returned an invalid model catalog')
    found = [m for m in catalog['data'] if isinstance(m, dict) and m.get('id') == item['model']]
    if len(found) != 1:
        raise ValueError('upstream does not advertise the requested model')
    # vLLM exposes max_model_len. Accept explicit context fields for compatible servers.
    limits = [found[0][k] for k in ('max_model_len', 'context', 'context_length') if k in found[0]]
    if not limits or any(type(n) is not int or n < item['context'] for n in limits):
        raise ValueError('upstream does not confirm the requested context limit')


def probe(item, key):
    req = urllib.request.Request(item['endpoint'].rstrip('/') + '/v1/models',
                                 headers={'Authorization': 'Bearer ' + key})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(req, timeout=15) as response:
            data = response.read(1048577)
            if response.status != 200 or len(data) > 1048576:
                raise ValueError()
        confirm_model(item, json.loads(data))
    except urllib.error.HTTPError as error:
        error.close()
        raise ValueError('authenticated upstream model/context probe failed') from None
    except Exception:
        raise ValueError('authenticated upstream model/context probe failed') from None


def provider(item):
    return 'registry-' + hashlib.sha256(item['id'].encode()).hexdigest()[:20]


def model_entry(item):
    return dict(
        id=item['id'], model=item['model'], context=item['context'], output=item['output'],
        provider=provider(item), apis=['openai'])


def registry_clusters(item):
    name = provider(item) + '-openai'
    authority = urlsplit(item['endpoint']).netloc
    return ({'name': name, 'endpoints': [authority if ':' in authority else authority + ':80'],
             'http': {'authority': authority, 'application_provider': name}},
            {'name': name, 'env_var': 'REGISTRY_' + provider(item)[9:].upper() + '_API_KEY',
             'header': 'Authorization', 'header_prefix': 'Bearer '})


def one(filters, kind):
    selected = [f for f in filters if f['filter'] == kind]
    if len(selected) != 1:
        raise ValueError('expected exactly one ' + kind + ' filter; active config unsupported')
    return selected[0]


def patch_gateway(current, previous, selected, base_models):
    """Edit owned entries in the installed config; preserve unrelated filter settings."""
    from_path = str(ROOT / 'scripts/common')
    if from_path not in sys.path:
        sys.path.insert(0, from_path)
    from unified_config import catalog
    if previous and [m for m in base_models if m['id'] == previous['id']] != [model_entry(previous)]:
        raise ValueError('registry model catalog changed outside registry')
    updated = copy.deepcopy(current)
    chains = {c['name']: c for c in updated['filter_chains']}
    fs = chains['openai']['filters']
    routing = one(fs, 'intelligent_route')
    if routing.get('model_header') != 'X-Gateway-Model':
        raise ValueError('unsupported routing model header')
    access = one(fs, 'model_access')
    if access.get('mode') != 'allowlist':
        raise ValueError('expected upstream model allowlist')
    lb, credentials = one(fs, 'load_balancer'), one(fs, 'credential_injection')
    guards = [f for f in fs if f['filter'] == 'static_response' and f.get('body') == 'Unknown model']
    if len(guards) != 1:
        raise ValueError('expected one unknown model admission guard')
    guard = guards[0]
    if previous:
        name = provider(previous) + '-openai'
        routing['candidates'] = [c for c in routing['candidates'] if c['name'] != previous['id']]
        access['models'] = [m for m in access['models'] if m != previous['model']]
        guard['conditions'] = [c for c in guard['conditions'] if c != {'unless': {'headers': {'X-Gateway-Model': previous['id']}}}]
        condition = [{'when': {'methods': ['POST'], 'headers': {'X-Gateway-Model': previous['id']}}}]
        rewrite = {'filter': 'json_body', 'on_invalid': 'reject',
                   'request_replace': [{'pointer': '/model', 'value': previous['model']}], 'conditions': condition}
        if fs.count(rewrite) != 1:
            raise ValueError('registry rewrite changed outside registry; review before modifying')
        fs.remove(rewrite)
        for f in (lb, credentials):
            f['clusters'] = [c for c in f['clusters'] if c['name'] != name]
    if selected:
        name = provider(selected) + '-openai'
        if any(c['name'] == name for c in lb['clusters']):
            raise ValueError('registry cluster name collision')
        routing['candidates'].append({'kind': 'inference_model', 'name': selected['id'], 'site': 'single-server', 'cluster': name})
        access['models'].append(selected['model'])
        guard['conditions'].append({'unless': {'headers': {'X-Gateway-Model': selected['id']}}})
        fs.insert(fs.index(routing) + 1, {'filter': 'json_body', 'on_invalid': 'reject',
            'request_replace': [{'pointer': '/model', 'value': selected['model']}],
            'conditions': [{'when': {'methods': ['POST'], 'headers': {'X-Gateway-Model': selected['id']}}}]})
        backend, credential = registry_clusters(selected)
        lb['clusters'].append(backend)
        credentials['clusters'].append(credential)

    for chain_name in ('openai', 'edge'):
        catalogs = [f for f in chains[chain_name]['filters'] if f['filter'] == 'static_response'
                    and f.get('status') == 200 and any(c.get('when', {}).get('path') == '/v1/models' for c in f.get('conditions', []))]
        if len(catalogs) != 1:
            raise ValueError('expected exactly one static model catalog')
        # Preserve metadata and formatting of preexisting catalog entries.
        body = json.loads(catalogs[0]['body'])
        body['data'] = [m for m in body['data'] if not previous or m['id'] != previous['id']]
        if selected:
            entry = catalog([model_entry(selected)], 'openai')['data'][0]
            if chain_name == 'edge':
                entry['praxis']['apis'] = ['openai']
            body['data'].append(entry)
        catalogs[0]['body'] = json.dumps(body)
    return updated


def sync_directory(path):
    descriptor = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write(path, data, info=None, gid=0):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix='.registry-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            os.fchmod(output.fileno(), stat.S_IMODE(info.st_mode) if info else 0o640)
            os.fchown(output.fileno(), info.st_uid if info else 0, info.st_gid if info else gid)
        os.replace(temporary, str(path))
        directory_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def journal_write(path, value):
    data = (json.dumps(value, indent=2) + '\n').encode()
    atomic_write(path, data)
    path.chmod(0o600)
    descriptor = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def pending_transactions(directory):
    pending = []
    for manifest in directory.glob('*/manifest.json'):
        # A previous guard unlink may have succeeded visibly but failed fsync.
        # Make that deletion durable before accepting even a completed journal;
        # otherwise a crash could resurrect its guard after a later commit.
        sync_directory(manifest.parent)
        if (json.loads(manifest.read_text()).get('status') == 'pending'
                or (manifest.parent / 'recovery-required').exists()):
            pending.append(manifest)
    return pending


def finish_transaction(manifest, journal, status):
    # The guard remains recoverable even if journal_write publishes a terminal
    # status and then fails its directory sync. Never roll back on that failure.
    journal['status'] = status
    journal_write(manifest, journal)
    (manifest.parent / 'recovery-required').unlink(missing_ok=True)
    sync_directory(manifest.parent)


def commit_files(changes, activate, relabel=lambda paths: None, gid=0, recovery=None,
                 prepare=lambda: None, rollback_prepare=lambda: None, metadata=None,
                 after_rollback=lambda manifest, journal: None):
    recovery = recovery or next(iter(changes)).parent / '.registry-transactions'
    recovery.mkdir(mode=0o700, exist_ok=True)
    recovery.chmod(0o700)
    if pending_transactions(recovery):
        raise ValueError('pending transaction requires operator recovery')
    backup = Path(tempfile.mkdtemp(prefix='change-', dir=str(recovery)))
    backup.chmod(0o700)
    records, originals = [], {}
    for index, path in enumerate(changes):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError('expected regular configuration file')
        entry = (path.read_bytes(), path.stat()) if path.exists() else None
        originals[path] = entry
        record = {'path': str(path), 'exists': entry is not None}
        if entry:
            data, info = entry
            saved = backup / str(index)
            atomic_write(saved, data)
            saved.chmod(0o600)
            record.update(backup=saved.name, uid=info.st_uid, gid=info.st_gid, mode=stat.S_IMODE(info.st_mode))
        records.append(record)
    manifest = backup / 'manifest.json'
    journal = dict(status='pending', files=records, metadata=metadata or {})
    journal_write(manifest, journal)
    atomic_write(backup / 'recovery-required', b'Recovery required until final marker is durable.\n')
    sync_directory(recovery)
    sync_directory(recovery.parent)
    try:
        for path, data in changes.items():
            atomic_write(path, data, originals[path][1] if originals[path] else None, gid)
        relabel(changes)
        prepare()
        activate()
    except BaseException:
        for path, entry in originals.items():
            if entry:
                atomic_write(path, entry[0], entry[1])
            else:
                path.unlink(missing_ok=True)
        surviving = [path for path in changes if path.exists()]
        if surviving:
            relabel(surviving)
        try:
            rollback_prepare()
            activate()
        except Exception:
            raise RuntimeError('activation failed; recovery required using ' + str(manifest)) from None
        finish_transaction(manifest, journal, 'rolled_back')
        after_rollback(manifest, journal)
        raise
    # Activation succeeded. A commit-publication failure must not undo it; the
    # durable guard blocks subsequent changes and permits explicit recovery.
    finish_transaction(manifest, journal, 'committed')


def cleanup_candidate(manifest, journal, helpers):
    """Discard only a failed candidate after durable recovery, never old keys."""
    candidate = journal.get('metadata', {}).get('candidate_secret')
    units = journal.get('metadata', {}).get('candidate_units', [])
    if not candidate or not units or pending_transactions(manifest.parent.parent):
        return False
    for unit in units:
        if any(line.split(',', 1)[0] == 'Secret=' + candidate for line in Path(unit).read_text().splitlines()):
            return False
    # Creation may not have been reached or its result may have been ambiguous.
    # Inspect before removal; an unavailable engine leaves the metadata intact.
    result = helpers.service('podman', 'secret', 'inspect', candidate, check=False)
    if result.returncode != 0:
        return False
    helpers.service('podman', 'secret', 'rm', candidate, check=True)
    return True


def recover_transaction(manifest, helpers, prices):
    journal = json.loads(manifest.read_text())
    if journal['status'] != 'pending' and not (manifest.parent / 'recovery-required').exists():
        raise ValueError('only pending transactions require recovery')
    paths = []
    for record in journal['files']:
        path = Path(record['path'])
        paths.append(path)
        if record['exists']:
            info = SimpleNamespace(st_mode=record['mode'], st_uid=record['uid'], st_gid=record['gid'])
            atomic_write(path, (manifest.parent / record['backup']).read_bytes(), info)
        else:
            path.unlink(missing_ok=True)
    surviving = [path for path in paths if path.exists()]
    if surviving:
        helpers.relabel(surviving)
    if journal.get('metadata', {}).get('restore_price'):
        prices('PUT', 'prices', journal['metadata']['restore_price'])
    helpers.activate_gateway()
    finish_transaction(manifest, journal, 'rolled_back')
    cleanup_candidate(manifest, journal, helpers)


def load_helpers():
    loader = importlib.machinery.SourceFileLoader('registry_provider_helpers', str(Path(__file__).with_name('providers')))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Registry:
    def __init__(self, config, deploy=DEPLOY, helpers=None, prices=None):
        self.config, self.deploy = config, Path(deploy)
        self.directory = self.deploy / 'registry'
        self.helpers = helpers if helpers is not None else load_helpers()
        if prices is None:
            from metering_admin import request
            prices = request
        self.prices = prices
        self.account = pwd.getpwnam('praxis-svc')
        self.lock = threading.Lock()
        if pending_transactions(self.directory / 'transactions'):
            raise ValueError('pending registry transaction; run model-registry recover --transaction MANIFEST')

    def list(self):
        with self.lock:
            path = self.directory / 'models.json'
            return json.loads(path.read_text()) if path.exists() else []

    def register(self, value):
        item = validate_definition(value, self.config)
        key = read_private(self.config['credentials'][item['credential']])
        if not re.fullmatch(r'[\x21-\x7e]{1,16384}', key):
            raise ValueError('invalid credential file contents')
        probe(item, key)
        self.change(item['id'], item, key)
        return item

    def remove(self, ident):
        if not re.fullmatch(ID, ident):
            raise ValueError('invalid model id')
        self.change(ident, None, None)

    def preflight(self, data, target=None):
        # Existing container bind-mounts the whole directory read-only, so it can
        # validate a sibling candidate while still serving the active config.
        path = self.deploy / 'gateway/registry-candidate.json'
        try:
            atomic_write(path, data, gid=self.account.pw_gid)
            self.helpers.relabel([path])
            result = self.helpers.service('podman', 'inspect', 'pricetag-gateway', '--format', '{{.Path}}',
                                          text=True, check=True)
            binary = result.stdout.strip()
            if binary not in ('praxis', 'praxis-ai', '/usr/local/bin/praxis', '/usr/local/bin/praxis-ai'):
                raise ValueError('unsupported gateway executable for preflight')
            env = ['--env', target + '=registry-preflight-placeholder'] if target else []
            self.helpers.service('podman', 'exec', *env, 'pricetag-gateway', binary, '--validate', '--config',
                                 '/etc/praxis/registry-candidate.json', check=True)
        except Exception:
            raise ValueError('gateway candidate validation failed; active configuration unchanged') from None
        finally:
            path.unlink(missing_ok=True)

    def set_price(self, item):
        self.prices('PUT', 'prices', {'model': item['model'], 'provider': provider(item),
            'input_cost_per_mtok': item['input_usd_per_million'],
            'output_cost_per_mtok': item['output_usd_per_million'],
            'cache_write_cost_per_mtok': item['input_usd_per_million'],
            'cache_read_cost_per_mtok': item['input_usd_per_million']})

    def change(self, ident, selected, key):
        with self.lock, open(GATEWAY_LOCK, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if pending_transactions(self.directory / 'transactions'):
                raise ValueError('pending transaction requires recovery')
            old_price = None
            state_path = self.directory / 'models.json'
            state = json.loads(state_path.read_text()) if state_path.exists() else []
            matches = [m for m in state if m['id'] == ident]
            previous = matches[0] if matches else None
            if not selected and not previous:
                raise KeyError('model not registered')
            models_path = self.deploy / 'models.json'
            models = json.loads(models_path.read_text())
            if selected:
                if any(m['id'] == ident for m in models) and not previous:
                    raise ValueError('model id belongs to an unmanaged model')
                if any(m['model'] == selected['model'] and m['id'] != ident for m in models):
                    raise ValueError('upstream model id already used; shared pricing would be ambiguous')
                # A preexisting historic/unmanaged price must never be overwritten
                # by registering a fresh public alias for the upstream model.
                prices = self.prices('GET', 'prices') or []
                existing = [p for p in prices if p.get('Model', p.get('model')) == selected['model']]
                if existing:
                    price = existing[0]
                    if price.get('Provider', price.get('provider')) != provider(selected) or price.get('Managed', price.get('managed')) is not True:
                        raise ValueError('upstream model already has an unmanaged price')
                    old_price = {'model': selected['model'], 'provider': provider(selected),
                                 'input_cost_per_mtok': price['InputCost'], 'output_cost_per_mtok': price['OutputCost'],
                                 'cache_write_cost_per_mtok': price['CacheWriteCost'], 'cache_read_cost_per_mtok': price['CacheReadCost']}
            gateway_path = self.deploy / 'gateway/gateway.json'
            gateway = patch_gateway(json.loads(gateway_path.read_text()), previous, selected, models)
            updated_models = [m for m in models if m['id'] != ident]
            state = [m for m in state if m['id'] != ident]
            if selected:
                updated_models.append(model_entry(selected))
                state.append(selected)
            sources_path = self.deploy / 'price-sources.json'
            sources = json.loads(sources_path.read_text())
            if selected:
                sources[ident] = selected['model']
            # Historical source mappings and PriceTag price rows survive removal.
            values = {gateway_path: gateway, models_path: updated_models,
                      self.deploy / 'catalog/models.json': [{k: m[k] for k in ('id', 'model', 'provider')} for m in updated_models],
                      sources_path: sources, state_path: state}
            changes = {p: (json.dumps(v, indent=2) + '\n').encode() for p, v in values.items()}
            if selected:
                secret = provider(selected) + '-' + secrets.token_hex(6)
                target = 'REGISTRY_' + provider(selected)[9:].upper() + '_API_KEY'
            else:
                target = 'REGISTRY_' + provider(previous)[9:].upper() + '_API_KEY'
            units = (self.deploy / 'quadlets/pricetag-gateway.container',
                     USER_UNITS / str(self.account.pw_uid) / 'pricetag-gateway.container')
            for path in units:
                lines = [line for line in path.read_text().splitlines() if not line.startswith('Secret=') or not line.endswith(',type=env,target=' + target)]
                if selected:
                    lines.insert(lines.index('[Container]') + 1, 'Secret=' + secret + ',type=env,target=' + target)
                changes[path] = ('\n'.join(lines) + '\n').encode()
            self.preflight(changes[gateway_path], target if selected else None)
            def prepare():
                if selected:
                    # Only after preflight and durable candidate metadata, stdin only.
                    self.helpers.service('podman', 'secret', 'create', secret, '-', input=key, text=True, check=True)
                    self.set_price(selected)
            def restore_price():
                if old_price:
                    self.prices('PUT', 'prices', old_price)
            commit_files(changes, self.helpers.activate_gateway, self.helpers.relabel, self.account.pw_gid,
                         recovery=self.directory / 'transactions',
                         prepare=prepare, rollback_prepare=restore_price,
                         metadata={'restore_price': old_price, 'candidate_secret': secret if selected else None,
                                   'candidate_units': [str(path) for path in units]},
                         after_rollback=lambda manifest, journal: cleanup_candidate(manifest, journal, self.helpers))


def ensure_tls(directory):
    """Create a separate, root-private registry identity; preserve it on reinstall."""
    certificate, key = directory / 'tls.pem', directory / 'tls-key.pem'
    if certificate.exists() != key.exists():
        raise ValueError('incomplete registry TLS identity; restore the certificate/key pair')
    if not certificate.exists():
        with tempfile.TemporaryDirectory(prefix='.tls-', dir=str(directory)) as temporary:
            temporary = Path(temporary)
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:3072', '-nodes',
                '-keyout', str(temporary / 'key.pem'), '-out', str(temporary / 'cert.pem'),
                '-days', '365', '-subj', '/CN=localhost',
                '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1',
                '-addext', 'basicConstraints=critical,CA:TRUE',
                '-addext', 'keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign',
                '-addext', 'extendedKeyUsage=serverAuth'], check=True, capture_output=True)
            for path, data in ((key, (temporary / 'key.pem').read_bytes()),
                               (certificate, (temporary / 'cert.pem').read_bytes())):
                atomic_write(path, data, SimpleNamespace(st_mode=0o600, st_uid=0, st_gid=0))
    # Also validate retained files rather than silently replacing an unsafe pair.
    return server_tls_context(directory)


def server_tls_context(directory):
    certificate, key = directory / 'tls.pem', directory / 'tls-key.pem'
    read_private(certificate)
    read_private(key)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(certificate), str(key))
    return context


def client_tls_context():
    certificate = DEPLOY / 'registry/tls.pem'
    read_private(certificate)
    # Trust only this installation's registry certificate, not a process that
    # happens to own its unprivileged loopback port or a system-trusted issuer.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=str(certificate))
    return context


def make_server(address, registry, token, tls_context=None):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'ModelRegistry'
        timeout = REQUEST_TIMEOUT

        def setup(self):
            super().setup()
            self._read_lock = threading.Lock()
            self._read_complete = False
            self._read_expired = False
            self._deadline = time.monotonic() + REQUEST_TIMEOUT
            self._read_timer = threading.Timer(REQUEST_TIMEOUT, self.expire_read)
            self._read_timer.daemon = True
            self._read_timer.start()

        def expire_read(self):
            with self._read_lock:
                if self._read_complete:
                    return
                self._read_expired = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        def finish_read(self):
            with self._read_lock:
                if self._read_complete:
                    return
                if self._read_expired or time.monotonic() >= self._deadline:
                    raise TimeoutError('request read deadline exceeded')
                self._read_complete = True
                self._read_timer.cancel()

        def handle(self):
            try:
                super().handle()
            except (ssl.SSLError, OSError):
                self.close_connection = True

        def finish(self):
            self._read_timer.cancel()
            try:
                super().finish()
            except OSError:
                pass

        def log_message(self, *args):
            pass  # Paths and headers can contain operator mistakes; never log credentials.

        def respond(self, status, value, content_type='application/json'):
            self.finish_read()
            data = json.dumps(value).encode() if content_type == 'application/json' else value
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(data)

        def dispatch(self):
            hosts = {'127.0.0.1:' + str(self.server.server_port), 'localhost:' + str(self.server.server_port)}
            host = self.headers.get('Host')
            if (len(self.headers.get_all('Host', [])) != 1 or host not in hosts
                    or (self.headers.get('Origin') is not None and self.headers['Origin'] != self.server.origin_scheme + '://' + host)):
                return self.respond(403, {'error': 'invalid Host or Origin'})
            if '?' in self.path or '#' in self.path:
                return self.respond(400, {'error': 'query strings are not accepted'})
            if self.command == 'GET' and self.path in ('/', '/registry.js', '/registry.css'):
                name, mime = {'/': ('index.html', 'text/html; charset=utf-8'),
                              '/registry.js': ('registry.js', 'text/javascript; charset=utf-8'),
                              '/registry.css': ('registry.css', 'text/css; charset=utf-8')}[self.path]
                return self.respond(200, (ASSETS / name).read_bytes(), mime)
            if len(self.headers.get_all('Authorization', [])) != 1 or not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + token):
                return self.respond(401, {'error': 'operator bearer token required'})
            if self.path == '/api/v1/models':
                if self.command == 'GET':
                    self.finish_read()
                    return self.respond(200, {'models': registry.list()})
                if self.command == 'POST':
                    if self.headers.get_content_type() != 'application/json':
                        return self.respond(415, {'error': 'application/json required'})
                    if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
                        return self.respond(400, {'error': 'one Content-Length required'})
                    length = int(self.headers['Content-Length'])
                    if not 0 < length <= 16384:
                        return self.respond(413, {'error': 'definition exceeds size limit'})
                    def unique(pairs):
                        obj = {}
                        for k, v in pairs:
                            if k in obj:
                                raise ValueError('duplicate JSON field')
                            obj[k] = v
                        return obj
                    value = json.loads(self.rfile.read(length), object_pairs_hook=unique)
                    self.finish_read()
                    return self.respond(200, {'status': 'registered', 'model': registry.register(value)})
            prefix = '/api/v1/models/'
            if self.command == 'DELETE' and self.path.startswith(prefix):
                ident = unquote(self.path[len(prefix):], errors='strict')
                if not re.fullmatch(ID, ident):
                    raise ValueError('invalid model id')
                self.finish_read()
                registry.remove(ident)
                return self.respond(200, {'status': 'removed', 'id': ident})
            return self.respond(404, {'error': 'route not available'})

        def handle_request(self):
            try:
                self.dispatch()
            except (TimeoutError, BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except KeyError:
                self.respond(404, {'error': 'model not registered'})
            except (ValueError, UnicodeError) as error:
                self.respond(400, {'error': str(error) if isinstance(error, ValueError) else 'invalid encoding'})
            except Exception:
                self.respond(503, {'error': 'operation failed; inspect service health before retrying'})
        do_GET = do_POST = do_DELETE = do_OPTIONS = handle_request
    class OperatorServer(ThreadingHTTPServer):
        # A local operator needs only a few browser/CLI connections. Reject
        # excess accepted sockets before creating a thread rather than queueing
        # unbounded workers behind a semaphore.
        request_queue_size = MAX_CONNECTIONS
        origin_scheme = 'https' if tls_context else 'http'

        def get_request(self):
            connection, address = super().get_request()
            if tls_context:
                try:
                    connection = tls_context.wrap_socket(connection, server_side=True,
                                                         do_handshake_on_connect=False)
                except Exception:
                    connection.close()
                    raise
            return connection, address

        def __init__(self, *args):
            self.connection_slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
            super().__init__(*args)

        def process_request(self, request, client_address):
            if not self.connection_slots.acquire(blocking=False):
                self.shutdown_request(request)
                return
            try:
                super().process_request(request, client_address)
            except BaseException:
                self.connection_slots.release()
                raise

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                self.connection_slots.release()

    return OperatorServer(address, Handler)


def wait_ready(token, timeout=30):
    """systemd Type=simple startup is asynchronous; require the authenticated API."""
    deadline = time.monotonic() + timeout
    host, port = REGISTRY_ADDRESS
    context = client_tls_context()
    request = urllib.request.Request('https://' + host + ':' + str(port) + '/api/v1/models',
                                     headers={'Authorization': 'Bearer ' + token})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                         urllib.request.HTTPSHandler(context=context))
    while time.monotonic() < deadline:
        try:
            remaining = max(0.001, deadline - time.monotonic())
            with opener.open(request, timeout=min(1, remaining)) as response:
                data = response.read(1048577)
                if response.status == 200 and len(data) <= 1048576:
                    body = json.loads(data)
                    if isinstance(body, dict) and isinstance(body.get('models'), list):
                        return
        except urllib.error.HTTPError as error:
            error.close()
        except (OSError, ValueError):
            pass
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    raise ValueError('registry API did not become ready; inspect model-registry.service before retrying')


def install(config_path):
    config = validate_config(json.loads(read_private(config_path)))
    for value in config['credentials'].values():
        read_private(value)
    directory = DEPLOY / 'registry'
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    # Persist the registry root itself before any transaction can rely on it.
    sync_directory(DEPLOY)
    installed_config = directory / 'config.json'
    atomic_write(installed_config, (json.dumps(config, indent=2) + '\n').encode())
    installed_config.chmod(0o600)
    token_path = directory / 'operator-token'
    if not token_path.exists():
        fd = os.open(str(token_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(secrets.token_urlsafe(48) + '\n')
    token = read_private(token_path)
    ensure_tls(directory)
    unit = SYSTEMD_UNITS / 'model-registry.service'
    unit.write_text('[Unit]\nDescription=Local operator model registry\nAfter=network.target\n\n[Service]\n'
                    'Type=simple\nUser=root\nUMask=0077\nExecStart=/usr/bin/python3 ' + str(Path(__file__).resolve()) +
                    ' serve\nRestart=on-failure\n\n[Install]\nWantedBy=multi-user.target\n')
    unit.chmod(0o644)
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'enable', 'model-registry.service'], check=True)
    subprocess.run(['systemctl', 'restart', 'model-registry.service'], check=True)
    wait_ready(token)
    print('Local operator registry: https://127.0.0.1:18088/; trust certificate: ' +
          str(directory / 'tls.pem') + '; token file: ' + str(token_path))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('install', 'serve', 'recover'))
    parser.add_argument('--config', type=Path, help='install: root-private JSON {allowed_backends:[RFC1918/32],credentials:{alias:absolute-keyfile}}')
    parser.add_argument('--transaction', type=Path, help='recover: pending root-private transactions/change-*/manifest.json; restores files/prior price and restarts gateway')
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('run as root on the standalone gateway host')
    os.umask(0o077)
    if args.action == 'recover':
        if not args.transaction or args.config:
            parser.error('recover requires --transaction MANIFEST and no --config')
        base = DEPLOY / 'registry/transactions'
        if args.transaction.name != 'manifest.json' or args.transaction.parent.parent != base:
            parser.error('transaction must be an installed registry manifest')
        read_private(args.transaction)
        from metering_admin import request
        with open(GATEWAY_LOCK, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            recover_transaction(args.transaction, load_helpers(), request)
        print('Previous gateway restored; restart model-registry.service to resume.')
        return
    if args.transaction:
        parser.error('--transaction applies only to recover')
    if args.action == 'install':
        if not args.config:
            parser.error('install requires --config')
        install(args.config)
    else:
        if args.config:
            parser.error('serve uses installed configuration')
        directory = DEPLOY / 'registry'
        config = validate_config(json.loads(read_private(directory / 'config.json')))
        token = read_private(directory / 'operator-token')
        if not re.fullmatch(r'[A-Za-z0-9_-]{32,200}', token):
            raise ValueError('invalid operator token file')
        make_server(REGISTRY_ADDRESS, Registry(config), token,
                    tls_context=server_tls_context(directory)).serve_forever()


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SystemExit('Registry operation failed; inspect private configuration and service health') from None
