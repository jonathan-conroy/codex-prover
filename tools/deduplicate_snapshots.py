#!/usr/bin/env python3
"""Deduplicate existing immutable snapshots without changing their contents or paths."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from config import ROOT
from snapshot_storage import deduplicate_project


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--projects', type=Path, default=ROOT / 'projects')
    args = parser.parse_args()
    for project in sorted(args.projects.iterdir()):
        if project.is_dir() and not project.is_symlink():
            print(json.dumps(deduplicate_project(project)), flush=True)
