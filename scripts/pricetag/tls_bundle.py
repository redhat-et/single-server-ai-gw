"""Validate pre-issued TLS bundles and managed MaaS certificates."""
import base64
import os
from pathlib import Path
import re
import stat
import ssl
import subprocess

ROOT=Path(__file__).resolve().parents[2]
CERTIFICATE_PEM = re.compile(r'-----BEGIN CERTIFICATE-----[ \t]*\r?\n'
                             r'([A-Za-z0-9+/= \t\r\n]+)\r?\n-----END CERTIFICATE-----')


def _input_files(directory):
    directory=Path(directory)
    if not directory.is_absolute() or directory.is_symlink() or not directory.is_dir():
        raise ValueError('TLS bundle must be an absolute regular directory')
    info=directory.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError('TLS bundle directory must be owned by the invoking user and not writable by others')
    files={name:directory/name for name in ('server.pem','server.key','ca.pem')}
    for name,path in files.items():
        try:info=path.lstat()
        except OSError:raise ValueError('TLS bundle is missing a required file') from None
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o022:
            raise ValueError('TLS files must be owned by the invoking user, not symlinks or writable by other users')
        if name=='server.key' and info.st_mode&0o077:
            raise ValueError('TLS private key must have mode 0600')
    return files


def _check_input_lifetime(cert, key):
    # Keep the existing seven-day minimum for new installations.
    try:
        subprocess.run([str(ROOT / 'scripts/remote-gateway/credentials'), 'check-tls',
                        '--cert', str(cert), '--key', str(key)], check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.SubprocessError):
        raise ValueError('TLS certificate and key must match and remain valid for at least seven days') from None


def _verify_pair(cert, key, client, hostname):
    try:
        server=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(cert, key, password='')
        client.hostname_checks_common_name=False
        # In-memory TLS handshakes validate SANs, chain, validity and server purpose
        # without opening ports or depending on platform-specific openssl CLI flags.
        for name in (hostname,'localhost','127.0.0.1'):
            incoming,outgoing=ssl.MemoryBIO(),ssl.MemoryBIO()
            peer_incoming,peer_outgoing=ssl.MemoryBIO(),ssl.MemoryBIO()
            peer=server.wrap_bio(peer_incoming,peer_outgoing,server_side=True)
            connection=client.wrap_bio(incoming,outgoing,server_hostname=name)
            complete=False
            for _ in range(16):
                try:
                    connection.do_handshake()
                    complete=True
                    break
                except ssl.SSLWantReadError:
                    pass
                peer_incoming.write(outgoing.read())
                try:
                    peer.do_handshake()
                except ssl.SSLWantReadError:
                    pass
                incoming.write(peer_outgoing.read())
            if not complete:
                raise ValueError('TLS validation handshake did not complete')
    except (OSError, ValueError):
        raise ValueError('TLS bundle must have a matching key, valid trusted server certificate and public/loopback names') from None


def validate(directory, hostname):
    files = _input_files(directory)
    cert, key = files['server.pem'], files['server.key']
    _check_input_lifetime(cert, key)
    try:
        client = ssl.create_default_context(cafile=str(files['ca.pem']))
    except OSError:
        raise ValueError('TLS bundle must have a valid CA certificate file') from None
    _verify_pair(cert, key, client, hostname)
    return files


def validate_maas_pair(cert, key, ca, hostname):
    """Verify the pair against only the supplied public certificates and return the validated CA bytes."""
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        ca_bytes = ca.read_bytes()
        pem = ca_bytes.decode('ascii')
        certificates = set()
        end = 0
        for match in CERTIFICATE_PEM.finditer(pem):
            if pem[end:match.start()].strip():
                raise ValueError
            certificates.add(base64.b64decode(''.join(match[1].split()), validate=True))
            client.load_verify_locations(cadata=match.group())
            end = match.end()
        # Ensure each decoded block is entirely an X.509 CA certificate.
        if not end or pem[end:].strip() or certificates != set(client.get_ca_certs(binary_form=True)):
            raise ValueError
    except (OSError, ValueError):
        raise ValueError('MaaS CA bundle must contain only valid PEM certificates') from None
    _verify_pair(cert, key, client, hostname)
    return ca_bytes


def validate_maas_bundle(directory, hostname):
    files = _input_files(directory)
    cert, key = files['server.pem'], files['server.key']
    _check_input_lifetime(cert, key)
    return cert, key, validate_maas_pair(cert, key, files['ca.pem'], hostname)
