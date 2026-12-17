"""Private management API client; no deployment-owned business-table writes."""
import json
import math
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import urllib.request

DEPLOY = Path('/etc/praxis-pricetag')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Shared by non-management browser/OIDC callers."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def management_command():
    """Production rootless target, or an explicit root-owned fixture identity."""
    target = DEPLOY / 'rootful-management-container'
    try:
        fd = os.open(str(target), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        uid = pwd.getpwnam('praxis-svc').pw_uid
        return ['/usr/bin/sudo', '-u', 'praxis-svc', '/usr/bin/env',
                'XDG_RUNTIME_DIR=/run/user/' + str(uid),
                '/usr/bin/podman', '--remote=false', 'exec', '-i', 'pricetag-metering']
    with os.fdopen(fd) as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise ValueError('rootful management target must be a root-private regular file')
        container = source.read(256).strip()
    if not re.fullmatch(r'[0-9a-f]{64}', container):
        raise ValueError('rootful management target must contain an immutable container ID')
    # The disposable rootful demo has no containers in praxis-svc storage.
    # Its root-private target persists across CLI subprocesses; it is never
    # inferred from an engine error, an environment variable or a host port.
    return ['/usr/bin/podman', '--remote=false', 'exec', '-i', container]


def request(method, resource, payload=None):
    if os.geteuid() != 0:
        raise ValueError('run with sudo on the gateway host')
    if resource not in ('users', 'budgets', 'prices', 'policy', 'keys', 'key-revocations'):
        raise ValueError('unsupported management resource')
    if method not in ('GET', 'PUT', 'POST', 'DELETE'):
        raise ValueError('unsupported management method')
    secret = (DEPLOY / 'management-secret').read_text().strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,200}', secret):
        raise ValueError('management credential is not configured')
    # Authenticate the destination through the service account's protected
    # Podman control channel. Never send the bearer to the host's claimable
    # 18087 port. curl runs inside the actual metering container; the supported
    # UBI minimal images include it. Missing curl/runtime fails closed.
    # Pass both headers and payload through stdin, never argv or environment.
    config = {
        'url': 'http://127.0.0.1:8080/api/v1/management/' + resource,
        'request': method,
        'header': 'Authorization: Bearer ' + secret,
    }
    lines = [key + ' = ' + json.dumps(value) for key, value in config.items()]
    lines.append('header = "Content-Type: application/json"')
    if payload is not None:
        lines.append('data = ' + json.dumps(json.dumps(payload)))
    try:
        result = subprocess.run([*management_command(), '/usr/bin/curl',
            '--disable', '--silent', '--show-error', '--fail', '--max-time', '30',
            '--proxy', '', '--noproxy', '*', '--proto', '=http', '--config', '-'],
            input='\n'.join(lines) + '\n', text=True, capture_output=True, check=True,
            timeout=35, cwd='/')
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ValueError('authenticated PriceTag management request failed for ' + resource) from None


def provision(subject, name=None, budget=None, admin=False):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}', subject):
        raise ValueError('invalid subject')
    if budget is not None and (not math.isfinite(budget) or not .01 <= budget <= 10000
            or not math.isclose(budget * 100, round(budget * 100), rel_tol=0, abs_tol=1e-8)):
        raise ValueError('monthly-usd must be 0.01–10000 with at most two decimal places')
    if admin and subject != 'admin':
        raise ValueError('bootstrap administrator must be admin')
    body = {'subject': subject}
    if name is not None:
        body['name'] = name
    if admin:
        body['role'] = 'super_admin'
    request('PUT', 'users', body)
    if budget is not None:
        request('PUT', 'budgets', {'subject': subject, 'monthly_usd': budget})


def ensure_prices(models, sources=None):
    # Praxis rewrites the public alias before metering; usage contains the
    # upstream ID. Creating alias-only rows would not price those events.
    prices = {p['Model'] for p in request('GET', 'prices') or []}
    for model in models:
        billed_model = model['model']
        source = (sources or {}).get(model['id'], billed_model)
        if billed_model in prices:
            continue
        if source not in prices:
            print(f'No source price for {billed_model}; configured PriceTag fallback rates apply.')
            continue
        request('PUT', 'prices', {'model': billed_model, 'provider': model['provider'], 'source_model': source})
        prices.add(billed_model)


def bootstrap(path):
    config = json.loads(Path(path).read_text())
    request('PUT', 'policy', {'default_monthly_usd': config['monthly_usd'], 'enforced': True,
                            'allowed_over_limit_models': []})
    ensure_prices(config['models'], config['sources'])


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bootstrap', required=True, type=Path)
    args = parser.parse_args()
    bootstrap(args.bootstrap)
