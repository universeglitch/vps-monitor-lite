"""Temporary, inert packages for the installer, HTTP and browser tests."""
import hashlib
import os
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from function import Discovery, ModuleInstaller, ResourceGate


@contextmanager
def staged_modules(backend, root):
    root = Path(root).resolve() / 'modules'
    root.mkdir(mode=0o755)
    directory = root / 'bin'
    directory.mkdir(mode=0o700)
    catalog = {'directory': str(root), 'releases': {}}
    for name, (_, asset, _) in ModuleInstaller.SOURCES.items():
        payload = name.encode() * 8000
        digest = hashlib.sha256(payload).hexdigest()
        package = root / (name+'.pkg')
        package.write_bytes(payload)
        package.chmod(0o444)
        # Xray's release archive and the extracted program have distinct digests.
        archive = hashlib.sha256(b'test archive').hexdigest() if name=='xray' else digest
        catalog['releases'][name] = dict(asset=asset, version='v1', size=len(payload),
                                         sha256=archive, binary_sha256=digest)
    memory = mock.Mock(sample=lambda: {'available': 1000, 'pressure': False})
    gate = ResourceGate(memory, {'login':20, 'module-metadata':30, 'install-xray':40,
                                 'install-cloudflared':50}, 10)
    discovery = Discovery(backend.c.active, program_dir=directory)
    with (mock.patch.object(ModuleInstaller, 'STORE_UID', os.geteuid()),
          mock.patch('platform.machine', return_value='x86_64'),
          mock.patch('shutil.which', return_value=None),
          mock.patch.object(backend.c, 'gate', gate),
          mock.patch.object(backend.c, 'discovery', discovery)):
        yield ModuleInstaller(backend, None, store=catalog)
