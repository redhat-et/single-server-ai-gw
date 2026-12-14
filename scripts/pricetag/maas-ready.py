#!/usr/bin/env python3
"""Verify the standalone key-service runtime before bootstrapping users."""
import argparse
import json
from pathlib import Path
import time
import urllib.error
import urllib.request

from maas_transport import check_prepared_transport, host_client

SCHEMA_SQL = """SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE version=6 AND NOT dirty)
AND EXISTS (SELECT 1 FROM pg_index i JOIN pg_class c ON i.indexrelid=c.oid
JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=current_schema()
AND c.relname='idx_api_keys_labels_gin' AND i.indisvalid)"""


def verify(url=None, attempts=60, health_only=False, ca=None):
    url, opener = host_client(url, ca)
    for _ in range(attempts):
        try:
            with opener.open(url + '/health', timeout=2) as response:
                if response.status == 200:
                    break
        except OSError:
            pass
        time.sleep(1)
    else:
        raise ValueError('MaaS API did not become ready; the service was left running')
    if health_only:
        return
    # This owner-scoped dry-run does not create identities/keys or revoke any.
    subject = 'enmaas-readiness-probe'
    req = urllib.request.Request(url + '/v1/api-keys/bulk-revoke', method='POST',
        data=json.dumps({'username': subject, 'dryRun': True}).encode(),
        headers={'Content-Type': 'application/json', 'X-MaaS-Username': subject,
                 'X-MaaS-Group': '["system:authenticated"]'})
    try:
        with opener.open(req, timeout=5) as response:
            result = json.load(response)
            if (response.status != 200 or not isinstance(result, dict)
                    or result.get('dryRun') is not True
                    or type(result.get('revokedCount')) is not int
                    or result['revokedCount'] < 0):
                raise ValueError('MaaS bulk-revocation dry-run contract is unavailable')
    except (OSError, ValueError):
        raise ValueError('MaaS image does not provide the required bulk-revocation contract; no user bootstrap performed') from None


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--schema-sql', action='store_true')
    modes.add_argument('--check-transport', action='store_true', help='check the prepared profile without sending requests')
    parser.add_argument('--url')
    parser.add_argument('--ca', type=Path)
    modes.add_argument('--health-only', action='store_true',
                        help='wait for an already running service before restarting it')
    args = parser.parse_args()
    if args.schema_sql:
        print(SCHEMA_SQL)
    else:
        try:
            if args.check_transport:
                check_prepared_transport()
            else:
                verify(args.url, health_only=args.health_only, ca=args.ca)
        except (OSError, ValueError) as error:
            raise SystemExit(str(error)) from None
