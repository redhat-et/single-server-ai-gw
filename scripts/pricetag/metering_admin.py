"""Private management API client; no deployment-owned business-table writes."""
import json
import math
import os
from pathlib import Path
import re
import urllib.error
import urllib.request

DEPLOY = Path('/etc/praxis-pricetag')
MAX_LIST_ROWS = 100000
MAX_PAGE_BYTES = 2 * 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def listing(resource, fetch):
    """Keep the helper's list contract across upstream paginated responses.

    Never return an incomplete list after a malformed page or a failed fetch:
    callers use these rows to verify identity ownership before management writes.
    Offset pagination is not an atomic snapshot; a changing directory still
    requires callers to recheck the selected identities before mutation.
    """
    limit = 500 if resource == 'users' else 50
    rows, seen = [], set()
    while True:
        page = fetch(f'?limit={limit}&offset={len(rows)}')
        if isinstance(page, list) and not rows:
            batch, more = page, False  # Older service versions returned one list.
        elif isinstance(page, dict) and isinstance(page.get('data'), list) and type(page.get('has_more')) is bool:
            batch, more = page['data'], page['has_more']
            if len(batch) > limit or (more and not batch):
                raise ValueError('Invalid management listing page for ' + resource)
        else:
            raise ValueError('Invalid management listing response for ' + resource)
        if len(rows) + len(batch) > MAX_LIST_ROWS:
            raise ValueError('Management listing exceeds client row bound for ' + resource)
        for row in batch:
            if not isinstance(row, dict):
                raise ValueError('Invalid management listing row for ' + resource)
            identity = (row.get('user_id'),) if resource == 'users' else (row.get('scope'), row.get('principal'))
            if any(not isinstance(value, str) or not value for value in identity) or identity in seen:
                raise ValueError('Invalid or repeated management identity for ' + resource)
            seen.add(identity)
        rows.extend(batch)
        if not more:
            return rows


def request(method, resource, payload=None):
    if os.geteuid() != 0:
        raise ValueError('run with sudo on the gateway host')
    if resource not in ('users', 'budgets', 'prices', 'policy', 'keys', 'key-revocations'):
        raise ValueError('unsupported management resource')
    secret = (DEPLOY / 'management-secret').read_text().strip()
    if not secret:
        raise ValueError('management credential is not configured')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def fetch(query=''):
        req = urllib.request.Request('http://127.0.0.1:18087/api/v1/management/' + resource + query,
            None if payload is None else json.dumps(payload).encode(), method=method,
            headers={'Authorization': 'Bearer ' + secret, 'Content-Type': 'application/json'})
        try:
            with opener.open(req, timeout=30) as response:
                if not query:
                    return json.load(response)
                raw = response.read(MAX_PAGE_BYTES + 1)
                if len(raw) > MAX_PAGE_BYTES:
                    raise ValueError('Management listing exceeds client page bound for ' + resource)
                return json.loads(raw)
        except urllib.error.HTTPError as error:
            raise ValueError(f'PriceTag management returned HTTP {error.code} for {resource}') from None

    return listing(resource, fetch) if method == 'GET' and resource in ('users', 'budgets') else fetch()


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
