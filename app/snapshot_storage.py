"""Share immutable snapshot bytes. Never link mutable research workspace files."""
import hashlib
import os
from pathlib import Path
import uuid


def object_file(pool, digest, data):
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError('Snapshot file does not match its recorded hash')
    pool = Path(pool)
    bucket = pool / digest[:2]
    bucket.mkdir(parents=True, exist_ok=True, mode=0o700)
    if pool.is_symlink() or bucket.is_symlink():
        raise ValueError('Snapshot object directories must not be symlinks')
    target = bucket / digest[2:]
    if not target.exists():
        temporary = bucket / ('.' + uuid.uuid4().hex)
        try:
            temporary.write_bytes(data)
            temporary.chmod(0o444)
            try:
                os.link(temporary, target)
            except FileExistsError:
                pass  # Another snapshot published the same object first.
        finally:
            temporary.unlink(missing_ok=True)
    if target.is_symlink() or not target.is_file() or target.read_bytes() != data:
        raise ValueError('Snapshot object is corrupt; leaving existing files intact')
    return target


def deduplicate_project(project):
    """Verify and atomically replace old snapshot files with immutable hardlinks."""
    project = Path(project)
    pool = project / '.snapshot-objects'
    count = bundles = reclaimed = 0
    for folder in ('records/snapshots', 'records/reviews', 'discussion'):
        base = project / folder
        if base.is_symlink():
            raise ValueError('Snapshot directory must not be a symlink')
        for manifest in sorted(base.glob('*/manifest.json')):
            bundle = manifest.parent
            if bundle.is_symlink() or manifest.is_symlink():
                raise ValueError('Snapshot manifest must not be a symlink')
            metadata = json_manifest(manifest)
            bundles += 1
            for name, digest in metadata['files'].items():
                path = bundle / name
                if path.is_symlink() or not path.resolve().is_relative_to(bundle.resolve()):
                    raise ValueError('Path outside snapshot')
                data = path.read_bytes()
                obj = object_file(pool, digest, data)
                previous = path.stat()
                if os.path.samefile(path, obj):
                    continue
                temporary = path.with_name('.dedup-' + uuid.uuid4().hex)
                try:
                    os.link(obj, temporary)
                    # File contents were verified above; replacement preserves open readers.
                    os.replace(temporary, path)
                finally:
                    temporary.unlink(missing_ok=True)
                count += 1
                if previous.st_nlink == 1:
                    reclaimed += previous.st_blocks * 512
    return {'project': project.name, 'snapshots': bundles, 'files_linked': count,
            'replaced_file_bytes': reclaimed}


def json_manifest(path):
    import json
    metadata = json.loads(path.read_text())
    files = metadata['files']
    if not isinstance(files, dict) or any(not isinstance(k, str) or not isinstance(v, str) or
        len(v) != 64 or any(c not in '0123456789abcdef' for c in v) for k, v in files.items()):
        raise ValueError('Invalid snapshot manifest')
    return metadata
