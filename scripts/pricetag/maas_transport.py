"""Resolve the prepared MaaS transport for private and host-side callers."""
from pathlib import Path
import ssl
import urllib.parse
import urllib.request

from tls_bundle import validate_maas_pair

DEPLOY = Path('/etc/praxis-pricetag')
MAAS_HOST = 'pricetag-maas'
LOOPBACK = '127.0.0.1:18086'
VALIDATE_PATH = '/internal/v1/api-keys/validate'
TLS_DIR = 'maas-tls'
CA_DIR = 'maas-ca'


def origin(secure, address=f'{MAAS_HOST}:8080'):
    return ('https://' if secure else 'http://') + address


def server_tls():
    return {'SECURE': 'true', 'TLS_CERT': f'/etc/{MAAS_HOST}-tls/server.pem',
            'TLS_KEY': f'/etc/{MAAS_HOST}-tls/server.key', 'TLS_MIN_VERSION': '1.2'}


def prepared_tls(directory, *, required=False):
    """Treat only a complete generated profile or an existing legacy profile as valid."""
    env = directory / 'maas.env'
    if not directory.exists() and not directory.is_symlink() and not required:
        return False
    if env.is_symlink() or not env.is_file():
        raise ValueError('Prepared MaaS environment is missing or invalid')
    settings = {}
    expected = server_tls()
    for line in env.read_text().splitlines():
        key, _, value = line.partition('=')
        if key in expected or key == 'TLS_SELF_SIGNED':
            if key in settings:
                raise ValueError('Prepared MaaS transport contains duplicate settings')
            settings[key] = value
    if settings.get('SECURE') == 'true':
        if settings != expected:
            raise ValueError('Prepared MaaS HTTPS settings are incomplete or inconsistent')
        for folder, name in ((TLS_DIR, 'server.pem'), (TLS_DIR, 'server.key'), (CA_DIR, 'ca.pem')):
            path = directory / folder / name
            if (path.parent.is_symlink() or path.is_symlink() or not path.is_file()
                    or not path.stat().st_size):
                raise ValueError('Prepared MaaS HTTPS certificate, key or CA is missing or invalid')
        return True
    if (settings not in ({}, {'SECURE': 'false'})
            or any((directory / folder).exists() or (directory / folder).is_symlink()
                   for folder in (TLS_DIR, CA_DIR))):
        raise ValueError('Prepared MaaS transport is inconsistent with legacy HTTP')
    return False


def check_prepared_transport():
    if prepared_tls(DEPLOY, required=True):
        server = DEPLOY / TLS_DIR
        try:
            validate_maas_pair(server / 'server.pem', server / 'server.key',
                               DEPLOY / CA_DIR / 'ca.pem', MAAS_HOST)
        except ValueError as error:
            raise ValueError(f'Prepared MaaS TLS validation failed: {error}. '
                             'Restore the trusted certificate bundle before starting.') from None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def host_client(url=None, ca=None, *, directory=None, required=False):
    """Return a verified direct client and its normalized MaaS origin."""
    directory = DEPLOY if directory is None else directory
    secure = prepared_tls(directory, required=required)
    local = origin(secure, LOOPBACK)
    url = local if url is None else url.rstrip('/')
    if any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise ValueError('--url must be an HTTP(S) origin without whitespace or control characters')
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.query or parsed.fragment or '?' in url or '#' in url):
        raise ValueError('--url must be an HTTP(S) origin without credentials, path, query or fragment')
    handlers = [urllib.request.ProxyHandler({}), NoRedirect()]
    if parsed.scheme == 'http':
        if secure or parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
            raise ValueError('Plaintext MaaS access requires a legacy loopback profile')
        if ca is not None:
            raise ValueError('--ca is valid only with HTTPS')
    else:
        if ca is None and secure and url == local:
            ca = directory / CA_DIR / 'ca.pem'
        context = ssl.create_default_context(cafile=str(ca) if ca is not None else None)
        context.hostname_checks_common_name = False
        handlers.append(urllib.request.HTTPSHandler(context=context))
    return url, urllib.request.build_opener(*handlers)
