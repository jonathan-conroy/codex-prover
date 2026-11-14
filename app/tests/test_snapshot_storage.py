import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import snapshot
from snapshot_storage import deduplicate_project


def test_snapshots_share_only_frozen_content_and_survive_workspace_edits(tmp_path):
    project = tmp_path / 'project'
    work = project / 'workspace'
    work.mkdir(parents=True)
    (work / 'problem.md').write_text('Exact target')
    (work / 'notes.tex').write_text('First attempt')
    first = snapshot(work, project / 'records/snapshots')
    (work / 'notes.tex').write_text('Second attempt')
    second = snapshot(work, project / 'records/snapshots')
    discussion = snapshot(work, project / 'discussion')
    assert first != second
    assert os.path.samefile(first / 'problem.md', second / 'problem.md')
    assert os.path.samefile(second / 'notes.tex', discussion / 'notes.tex')
    assert not os.path.samefile(work / 'problem.md', first / 'problem.md')
    assert (first / 'problem.md').stat().st_mode & 0o222 == 0
    (work / 'problem.md').write_text('Changed target')
    assert (first / 'problem.md').read_text() == 'Exact target'
    assert (first / 'notes.tex').read_text() == 'First attempt'
    assert (second / 'notes.tex').read_text() == 'Second attempt'
    for bundle in (first, second, discussion):
        for name, digest in json.loads((bundle / 'manifest.json').read_text())['files'].items():
            assert hashlib.sha256((bundle / name).read_bytes()).hexdigest() == digest


def test_migration_preserves_manifest_and_open_readers_and_is_repeatable(tmp_path):
    content = b'Prior mathematical result'
    digest = hashlib.sha256(content).hexdigest()
    bundles = [tmp_path / 'records/snapshots/first', tmp_path / 'discussion/second']
    manifests = []
    for bundle in bundles:
        bundle.mkdir(parents=True)
        (bundle / 'result.md').write_bytes(content)
        text = json.dumps({'files': {'result.md': digest}, 'created_at': 123})
        (bundle / 'manifest.json').write_text(text)
        manifests.append(text)
    with (bundles[0] / 'result.md').open('rb') as reader:
        report = deduplicate_project(tmp_path)
        assert reader.read() == content
    assert report['files_linked'] == 2 and report['snapshots'] == 2
    assert os.path.samefile(bundles[0] / 'result.md', bundles[1] / 'result.md')
    for bundle, text in zip(bundles, manifests):
        assert (bundle / 'manifest.json').read_text() == text
        assert (bundle / 'result.md').read_bytes() == content
    assert deduplicate_project(tmp_path)['files_linked'] == 0
    (bundles[1] / 'result.md').unlink()
    assert (bundles[0] / 'result.md').read_bytes() == content


def test_migration_keeps_mismatched_original_intact(tmp_path):
    bundle = tmp_path / 'records/reviews/candidate'
    bundle.mkdir(parents=True)
    original = bundle / 'result.md'
    original.write_text('Actual content')
    (bundle / 'manifest.json').write_text(json.dumps({'files': {'result.md': '0' * 64}}))
    with pytest.raises(ValueError, match='recorded hash'):
        deduplicate_project(tmp_path)
    assert original.read_text() == 'Actual content'
