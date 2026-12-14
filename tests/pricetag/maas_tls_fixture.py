"""Generate and mount a synthetic MaaS server bundle for the local container fixtures."""
import os
from pathlib import Path
import subprocess

from maas_transport import CA_DIR, MAAS_HOST, TLS_DIR


def bundle(path):
    credentials = Path(__file__).resolve().parents[2] / 'scripts/remote-gateway/credentials'
    subprocess.run([credentials, 'lab-tls', '--directory', path, '--hostname', MAAS_HOST,
                    '--alt-hostname', 'localhost', '--alt-hostname', '127.0.0.1'],
                   stdout=subprocess.DEVNULL, check=True)
    (path / 'server-key.pem').rename(path / 'server.key')
    return path


def mount_options(root, role):
    # These fixtures use rootful Podman. The MaaS and metering containers run
    # as UID/GID 1001, but Praxis runs as its image account (uid 100), so the
    # MaaS server key stays private to 1001 while the public CA certificate is
    # readable by every consumer. Only the single ca.pem file is exposed for
    # trust mounts; the directory itself is never mounted.
    folder = root / (TLS_DIR if role == 'maas' else CA_DIR)
    if role == 'maas':
        os.chown(folder, 0, 1001)
        folder.chmod(0o750)
        for path in folder.iterdir():
            os.chown(path, 0, 1001)
            path.chmod(0o640)
        return ['-v', f'{folder}:/etc/{MAAS_HOST}-tls:ro,Z']
    os.chown(folder, 0, 0)
    folder.chmod(0o755)
    for path in folder.iterdir():
        os.chown(path, 0, 0)
        path.chmod(0o644)
    return ['-v', f'{folder / "ca.pem"}:/etc/{MAAS_HOST}-ca/ca.pem:ro,z']
