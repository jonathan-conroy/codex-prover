"""Machine-local settings. Source, credentials, and research data stay separate."""
import json
import os
from pathlib import Path
import shutil

APP_ROOT = Path(__file__).resolve().parents[1]
CONFIG_FILE = APP_ROOT / 'config.local.json'
LOCAL = json.loads(CONFIG_FILE.read_text()) if CONFIG_FILE.exists() else {}
ROOT = Path(os.environ.get('CODEX_PROVER_HOME', LOCAL.get('data_dir', APP_ROOT / 'data'))).expanduser().resolve()
PORT = int(os.environ.get('CODEX_PROVER_PORT', LOCAL.get('port', 8082)))
if not 1 <= PORT <= 65535:
    raise ValueError('The dashboard port must be between 1 and 65535')
RUNTIME_UNIT = 'codex-prover-runtime@'


def codex_binary():
    configured = os.environ.get('CODEX_PROVER_CODEX', LOCAL.get('codex_bin', 'codex'))
    binary = shutil.which(str(Path(configured).expanduser()))
    if not binary:
        raise RuntimeError('Codex CLI not found. Install it and run tools/install.py --codex /path/to/codex.')
    return str(Path(binary).resolve())


def runtime_memory_file():
    """Find the sibling runtime slice under this user manager's cgroup v2 tree."""
    try:
        relative = next(line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines()
                        if line.startswith('0::'))
        path = Path('/sys/fs/cgroup') / relative.lstrip('/')
        manager = next(p for p in (path, *path.parents) if p.name == f'user@{os.getuid()}.service')
        return manager / 'codex.slice/codex-prover.slice/memory.current'
    except (OSError, StopIteration):
        return None
