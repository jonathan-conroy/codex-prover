#!/usr/bin/env python3
"""Install Linux user services; never download binaries or start model work."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from config import APP_ROOT, CONFIG_FILE, LOCAL, ROOT, PORT, codex_binary


def unit_quote(value):
    # systemd command lines are not shell commands; escape both expansion syntaxes.
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'


def service_files(root, python, memory_mib):
    # WorkingDirectory is a single path, not an ExecStart-style quoted argument.
    working = str(root).replace('%', '%%')
    if any(c in working for c in ('\n', '\r', '\\')):
        raise ValueError('The installation path cannot contain newlines or backslashes')
    common = f'WorkingDirectory={working}\nRestart=on-failure\nRestartSec=3\nUMask=0077\n'
    return {
        'codex-prover.service': '[Unit]\nDescription=Codex Prover dashboard and session supervisor\n'
            '[Service]\nExecStart=' + unit_quote(python) + ' ' + unit_quote(root / 'app/server.py') + '\n'
            + common + 'MemoryMax=700M\n[Install]\nWantedBy=default.target\n',
        'codex-prover-runtime@.service': '[Unit]\nDescription=Codex Prover native runtime %i\n'
            '[Service]\nExecStart=' + unit_quote(python) + ' ' + unit_quote(root / 'app/runtime.py') + ' %i\n'
            + common + 'Slice=codex-prover.slice\nKillMode=control-group\n'
            'StandardOutput=journal\nStandardError=journal\n',
        'codex-prover.slice': '[Unit]\nDescription=Codex Prover shared runtime memory budget\n'
            f'[Slice]\nMemoryMax={memory_mib}M\nMemoryAccounting=yes\nCPUWeight=100\n',
    }


def check_codex(binary):
    with tempfile.TemporaryDirectory(prefix='codex-prover-check-') as directory:
        env = dict(os.environ, CODEX_HOME=directory)
        version = subprocess.check_output([binary, '--version'], text=True, env=env, timeout=20).strip()
        result = subprocess.run([binary, 'app-server', 'generate-json-schema', '--experimental', '--out', directory + '/schema'],
                                env=env, capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise RuntimeError('Cannot generate the experimental Codex app-server schema: ' + result.stderr[-1000:])
        schema = '\n'.join(p.read_text() for p in Path(directory, 'schema').rglob('*.json'))
        missing = [method for method in ('thread/goal/set', 'thread/goal/get', 'thread/inject_items', 'turn/steer')
                   if json.dumps(method) not in schema]
        if missing:
            raise RuntimeError('Codex lacks required methods: ' + ', '.join(missing))
    print('Codex protocol check passed:', version)
    if '0.167.0' not in version:
        print('Note: the research lifecycle was tested with Codex 0.167.0; test a short project with this version.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--codex', help='Path to the native Codex binary (otherwise use config or PATH)')
    parser.add_argument('--port', type=int, default=PORT)
    parser.add_argument('--data-dir', type=Path, default=ROOT)
    parser.add_argument('--memory-mib', type=int, default=LOCAL.get('memory_mib', 2560))
    parser.add_argument('--check', action='store_true', help='Check prerequisites without installing anything')
    parser.add_argument('--start', action='store_true', help='Enable and start the dashboard after installation')
    args = parser.parse_args()
    if sys.platform != 'linux' or sys.version_info < (3, 11):
        parser.error('Linux with systemd and Python 3.11 or newer is required')
    if not 1 <= args.port <= 65535 or args.memory_mib < 512:
        parser.error('Choose a port in 1–65535 and a runtime memory budget of at least 512 MiB')
    data = args.data_dir.expanduser().resolve()
    if len(os.fsencode(str(data / 'state/sockets/a-discussion.sock'))) > 103:
        parser.error('Choose a shorter --data-dir path (Unix socket path limit)')
    for dependency in ('systemctl', 'timeout', 'prlimit', 'pdflatex'):
        if not shutil.which(dependency):
            parser.error(f'Missing {dependency}; see README.md for system packages')
    for module in ('flask', 'websocket', 'markdown', 'bleach', 'waitress'):
        __import__(module)
    binary = shutil.which(args.codex) if args.codex else codex_binary()
    if not binary:
        parser.error('The specified Codex binary does not exist or is not executable')
    binary = str(Path(binary).resolve())
    check_codex(binary)
    if args.check:
        print('Prerequisites passed. No services, accounts, or projects were changed.')
        return
    subprocess.run(['systemctl', '--user', 'show-environment'], check=True, stdout=subprocess.DEVNULL)
    active = subprocess.check_output(['systemctl', '--user', 'list-units', '--state=active', '--no-legend',
                                     'codex-prover.service', 'codex-prover-runtime@*.service'], text=True)
    if active.strip():
        parser.error('Codex Prover is running. Pause research, let it finish, then stop its services before reinstalling.')
    os.umask(0o077)
    data.mkdir(parents=True, exist_ok=True, mode=0o700)
    data.chmod(0o700)
    config = dict(LOCAL, codex_bin=binary, data_dir=str(data), port=args.port, memory_mib=args.memory_mib)
    CONFIG_FILE.write_text(json.dumps(config, indent=2) + '\n')
    CONFIG_FILE.chmod(0o600)
    units = Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config'))) / 'systemd/user'
    units.mkdir(parents=True, exist_ok=True)
    for name, text in service_files(APP_ROOT, Path(sys.executable).absolute(), args.memory_mib).items():
        (units / name).write_text(text)
    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)
    if args.start:
        subprocess.run(['systemctl', '--user', 'enable', '--now', 'codex-prover.service'], check=True)
    print(f'Installed. Dashboard: http://localhost:{args.port}; private data: {data}')
    if not args.start:
        print('Start with: systemctl --user enable --now codex-prover.service')


if __name__ == '__main__':
    main()
