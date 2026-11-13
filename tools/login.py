#!/usr/bin/env python3
"""Add an account using Codex browser login, or optional device-code login."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from config import ROOT, codex_binary
from core import Store


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--name', required=True, help='Account label in the dashboard')
    parser.add_argument('--device-code', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    # Avoid racing dashboard registration; this script never stops research.
    active = subprocess.check_output(['systemctl', '--user', 'list-units', '--state=active', '--no-legend',
                                     'codex-prover.service', 'codex-prover-runtime@*.service'], text=True)
    if active.strip():
        parser.error('Stop Codex Prover after research has finished before terminal sign-in. '
                     'Alternatively use Accounts → Add account in the running dashboard.')
    store = Store()
    settings = store.settings()
    name = args.name.strip()
    if not name or any(v.get('label', '').casefold() == name.casefold() for v in settings['accounts'].values()):
        parser.error('Choose a nonempty, unused account name')
    key = next((chr(n) for n in range(ord('a'), ord('z') + 1) if chr(n) not in settings['accounts']), None)
    if key is None:
        parser.error('Account capacity reached')
    home = ROOT / 'accounts' / key
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    home.chmod(0o700)
    command = [codex_binary(), '-c', 'cli_auth_credentials_store="file"', 'login']
    if args.device_code:
        command.append('--device-auth')
    subprocess.run(command, env=dict(os.environ, CODEX_HOME=str(home)), check=True)
    if not (home / 'auth.json').is_file():
        parser.error('Login did not save auth.json in the isolated account home')
    (home / 'auth.json').chmod(0o600)
    settings['accounts'][key] = {'label': name}
    if settings.get('account') not in settings['accounts']:
        settings['account'] = key
    store.save_settings(settings)
    print(f'Added {name}. Start the dashboard with systemctl --user start codex-prover.service')


if __name__ == '__main__':
    main()
