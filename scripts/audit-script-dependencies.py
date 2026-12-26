"""Resolve and audit each distinct embedded Cargo graph without executing scripts."""
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def audit(directory):
    manifests = {}
    for script in sorted(directory.glob('*.rs')):
        text = script.read_text()
        if '//! ```cargo' not in text:
            continue
        block = re.search(r'^//! ```cargo\n(.*?)^//! ```$', text, re.M | re.S)
        if not block:
            raise ValueError(f'Invalid Cargo block in {script}')
        manifest = re.sub(r'^//! ?', '', block[1], flags=re.M)
        manifests.setdefault(manifest, []).append(script.name)
    if not manifests:
        raise ValueError('No embedded Cargo manifests found')
    failed = False
    for manifest, names in manifests.items():
        print('Auditing', ', '.join(names), flush=True)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'lib.rs').touch()
            (root / 'Cargo.toml').write_text(
                '[package]\nname="script-audit"\nversion="0.0.0"\nedition="2024"\n'
                '[lib]\npath="lib.rs"\n' + manifest)
            subprocess.run(['cargo', 'generate-lockfile'], cwd=root, check=True)
            result = subprocess.run(['cargo', 'audit', '--deny', 'warnings'], cwd=root)
            failed |= result.returncode != 0
    return int(failed)


if __name__ == '__main__':
    sys.exit(audit(Path(sys.argv[1])))
