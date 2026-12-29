"""Install the Qinglong notification hooks without changing task schedules."""
import argparse
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
HOOKS = ('task_before.sh', 'task_before.py', 'task_after.sh')
FILES = ('ql_notify_digest.py', 'slots.cjs', 'test_digest.py', 'settings.json')
BEGIN = '# BEGIN QINGLONG PUSHPLUS DIGEST'
END = '# END QINGLONG PUSHPLUS DIGEST'


def put(path, data, default_mode=0o644):
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else default_mode
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(data)
        temp = Path(handle.name)
    temp.chmod(mode)
    temp.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config-dir', type=Path, default=Path('/ql/data/config'))
    config = parser.parse_args().config_dir.resolve(strict=True)
    if not config.is_dir():
        parser.error('config directory not found')
    destination = config / 'ql-notify-digest'
    hooks = {}
    for name in HOOKS:
        path = config / name
        original = path.read_text() if path.exists() else ''
        hook = (SOURCE / (name + '.hook')).read_text().strip('\n')
        if hook in original:  # already installed (including pre-marker versions)
            continue
        if BEGIN in original or END in original:
            raise SystemExit(f'Existing digest block differs in {name}; inspect before upgrading.')
        merged = original.rstrip('\n') + f'\n\n{BEGIN}\n{hook}\n{END}\n'
        if name.endswith('.py'):
            compile(merged, name, 'exec')
        else:
            subprocess.run(['bash', '-n'], input=merged, text=True, check=True)
        hooks[path] = merged.encode()
    targets = {destination / name: (SOURCE / name).read_bytes() for name in FILES
               if name != 'settings.json' or not (destination / name).exists()}
    changes = {**targets, **hooks}
    changes = {path: data for path, data in changes.items()
               if not path.exists() or path.read_bytes() != data}
    if not changes:
        print('Already installed; no files changed.')
        return
    backup = config / 'ql-notify-digest-backups' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    backup.mkdir(mode=0o700, parents=True)
    backup.chmod(0o700)
    for path in changes:
        if path.exists():
            dest = backup / path.relative_to(config)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
    destination.mkdir(exist_ok=True)
    state = destination / 'state'
    state.mkdir(mode=0o700, exist_ok=True)
    state.chmod(0o700)
    for path, data in changes.items():
        if path not in hooks:
            put(path, data)
    subprocess.run([sys.executable, '-IB', str(destination / 'ql_notify_digest.py'), 'init'], check=True)
    (state / 'outbox.sqlite').chmod(0o600)
    for path, data in hooks.items():
        put(path, data)
    print(f'Installed; existing files backed up at {backup}. Default mode is instant.')


if __name__ == '__main__':
    main()
