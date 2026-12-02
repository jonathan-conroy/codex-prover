"""Launch one isolated Codex app-server, owned by a systemd user service."""
import json
import os
import re
import sys
from config import ROOT, codex_binary
from ui import DEFAULT_HELPERS

def runtime_command(key):
    if not re.fullmatch(r'[a-z](?:-discussion)?', key):
        raise ValueError('Invalid runtime key')
    home = ROOT / 'accounts' / key[0]
    if not home.is_dir():
        raise ValueError('Account home does not exist; sign in first')
    sockets = ROOT / 'state/sockets'
    sockets.mkdir(parents=True, exist_ok=True, mode=0o700)
    address = str(sockets / f'{key}.sock')
    if len(os.fsencode(address)) > 103:
        raise ValueError('Data directory path is too long for Unix sockets; choose a shorter data_dir')
    discussion = key.endswith('-discussion')
    overrides = {
        'agents.enabled': not discussion, 'features.goals': not discussion,
        f'projects.{json.dumps(str(ROOT))}.trust_level': 'trusted',
        'cli_auth_credentials_store': 'file', 'features.shell_tool': True,
        'features.apps': False, 'features.plugins': False, 'features.memories': False,
        'features.request_permissions_tool': False, 'skills.bundled.enabled': False,
        'skills.include_instructions': False, 'agents.max_concurrent_threads_per_session': DEFAULT_HELPERS,
        'agents.default_subagent_reasoning_effort': 'max',
    }
    # Release idle research threads promptly when applying a new helper count.
    if not discussion:
        overrides['thread_unload_delay_secs'] = 1
    command = [codex_binary(), 'app-server', '--listen', 'unix://' + address]
    for name, value in overrides.items():
        command.extend(['-c', name + '=' + json.dumps(value)])
    return command, dict(os.environ, CODEX_HOME=str(home))


if __name__ == '__main__':
    os.umask(0o077)
    command, environment = runtime_command(sys.argv[1])
    os.execve(command[0], command, environment)
