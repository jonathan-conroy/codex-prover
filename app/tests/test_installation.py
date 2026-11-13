"""Fresh-install boundaries; these tests never start a model or real service."""
import io
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tools'))
from core import Controller, Store
from server import make_app
from install import service_files
import runtime


def test_empty_install_and_first_account(tmp_path):
    c = Controller(Store(tmp_path), connect=False)
    assert c.store.settings()['accounts'] == {}
    client = make_app(c).test_client()
    assert b'Codex Prover' in client.get('/').data
    assert b'Sign in first' in client.get('/new').data
    with client.session_transaction() as session:
        headers = {'X-CSRF-Token': session['csrf']}
    class Fake:
        def call(self, method, args):
            if method == 'account/login/start':
                return {'loginId': 'test', 'verificationUrl': 'https://example.com', 'userCode': 'TEST'}
            if method == 'account/read':
                return {'account': {'email': 'test@example.com'}}
            return {}
    c.rpc = lambda *args: Fake()
    assert client.post('/api/accounts/login/start', json={'name': 'Test'}, headers=headers).json['key'] == 'a'
    assert client.get('/api/accounts/login/status/a').json['complete']
    assert client.post('/api/accounts/login/finish/a', json={}, headers=headers).status_code == 200
    assert c.store.settings()['account'] == 'a'
    assert c.create('Example', 'Prove a lemma')['selected_account'] == 'a'


def test_attachment_request_id_cannot_choose_a_path(tmp_path):
    c = Controller(Store(tmp_path / 'data'), connect=False)
    c.store.save_settings({'account': 'a', 'accounts': {'a': {'label': 'Test'}}, 'limits': {}})
    p = c.create('Example', 'A statement')
    client = make_app(c).test_client()
    client.get('/')
    with client.session_transaction() as session:
        csrf = session['csrf']
    escape = tmp_path / 'escaped'
    response = client.post('/api/projects/' + p['id'] + '/guidance', data={
        'text': 'Read this note', 'request_id': str(escape),
        'files': (io.BytesIO(b'note'), 'note.md'),
    }, headers={'X-CSRF-Token': csrf})
    assert response.status_code == 200
    assert not escape.exists()
    assert len(list((c.workspace(p) / 'attachments/messages').glob('*/note.md'))) == 1


def test_runtime_uses_isolated_home_and_configured_binary(tmp_path, monkeypatch):
    (tmp_path / 'accounts/a').mkdir(parents=True)
    monkeypatch.setattr(runtime, 'ROOT', tmp_path)
    monkeypatch.setattr(runtime, 'codex_binary', lambda: '/opt/codex/bin/codex')
    command, env = runtime.runtime_command('a-discussion')
    assert command[0] == '/opt/codex/bin/codex'
    assert env['CODEX_HOME'] == str(tmp_path / 'accounts/a')
    assert 'features.goals=false' in command and 'agents.enabled=false' in command
    assert 'cli_auth_credentials_store="file"' in command
    assert (tmp_path / 'state/sockets').is_dir()
    with pytest.raises(ValueError):
        runtime.runtime_command('../a')


def test_service_files_use_checkout_and_keep_runtimes_separate():
    root = Path('/opt/research tools/codex-prover')
    units = service_files(root, root / '.venv/bin/python', 3072)
    assert '"/opt/research tools/codex-prover/app/server.py"' in units['codex-prover.service']
    assert 'Slice=codex-prover.slice' in units['codex-prover-runtime@.service']
    assert 'MemoryMax=3072M' in units['codex-prover.slice']
    assert 'PartOf=codex-prover.service' not in units['codex-prover-runtime@.service']
