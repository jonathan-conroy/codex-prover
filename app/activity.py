"""On-demand, read-only projection of public task records. No model calls."""
import hashlib
import json
from pathlib import Path
from datetime import datetime, timezone


def excerpt(text, limit=300):
    paragraph = text.strip().split('\n\n', 1)[0]
    paragraph = ' '.join(paragraph.split())
    return paragraph[:limit] + ('… [truncated]' if len(paragraph) > limit else '')


def readable(text):
    # Codex may persist delegated messages as encrypted envelopes, not prose.
    return text if isinstance(text, str) and not text.startswith('gAAAAA') else None


def stamp(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime('%m-%d %H:%M:%S') if value else '?'


def records(path):
    with path.open(errors='replace') as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                continue  # A currently written final line may be incomplete.


def build_activity(root, threads, homes):
    """Allowlisted project threads only. Cache by rollout size/mtime; invoked on read."""
    paths = {}
    wanted = {t['id'] for t in threads if t['kind'] != 'discussion'}
    for home in homes:
        sessions = Path(home) / 'sessions'
        for path in sessions.glob('**/rollout-*.jsonl'):
            tid = path.stem[-36:]
            if tid in wanted and not path.is_symlink():
                paths[tid] = path
    signature = [(tid, str(p), p.stat().st_size, p.stat().st_mtime_ns) for tid, p in sorted(paths.items())]
    digest = hashlib.sha256(json.dumps([signature,[(t['id'],t.get('interruptions',{})) for t in threads]]).encode()).hexdigest()
    root = Path(root)
    if (root / 'source.json').exists() and json.loads((root / 'source.json').read_text()).get('digest') == digest:
        return root
    helpers, updates, calls, lead_updates = {}, {}, [], []
    for t in threads:
        path = paths.get(t['id'])
        if not path:
            continue
        current = None
        turns = []
        public = []
        for d in records(path):
            p = d.get('payload', {})
            typ = p.get('type')
            at = stamp(d['timestamp'])
            if d['type'] == 'session_meta':
                name = p.get('agent_path', '').rsplit('/', 1)[-1] or t['id']
                if t['kind'] == 'helper':
                    helpers[name] = {'id': t['id'], 'turns': turns, 'public': public}
            elif d['type'] == 'event_msg' and typ == 'task_started':
                current = {'id': p.get('turn_id'), 'start': p.get('started_at', at), 'end': None}
                turns.append(current)
            elif d['type'] == 'event_msg' and typ == 'task_complete' and current:
                current['end'] = p.get('completed_at', at)
            elif d['type'] == 'response_item' and typ == 'message' and p.get('role') == 'assistant':
                text = ''.join(x.get('text', '') for x in p.get('content', []) if isinstance(x, dict))
                entry = {'at': at, 'text': text, 'phase': p.get('phase'), 'turn': current['id'] if current else None}
                public.append(entry)
                if t['kind'] == 'lead':
                    lead_updates.append(entry)
            elif d['type'] == 'response_item' and typ == 'function_call':
                if p.get('name') not in ('spawn_agent', 'followup_task', 'send_message'):
                    continue
                try:
                    args = json.loads(p['arguments'])
                except (ValueError, KeyError):
                    continue
                calls.append({'at': at, 'tool': p['name'], 'target': args.get('task_name', args.get('target', '')),
                              'text': readable(args.get('message', '')), 'sender': t['id']})
        for turn in turns:
            cutoff=t.get('interruptions',{}).get(turn['id'])
            if cutoff is not None:
                turn['end']=min(turn['end'],cutoff) if turn['end'] is not None else cutoff
                turn['interrupted']=True
    calls.sort(key=lambda x: x['at'])
    assignments = [c for c in calls if c['tool'] != 'send_message']
    root.mkdir(parents=True, exist_ok=True)
    details_dir = root / 'details'
    details_dir.mkdir(exist_ok=True)
    header = ('# Helper assignment index\n\nTimes UTC; one row per initial/follow-up assignment, not per helper thread. '
              'Previews are mechanical, not semantic summaries. Read details before attributing effort. '
              'Encrypted assignment wording cannot be recovered here; these rows use a labeled visible-update preview. '
              'A queued assignment is matched to the next recorded helper turn. Several assignments may share a turn; '
              'do not sum their durations. Turn time includes tools and waits, not CPU or thinking time. '
              'Unmatched assignments have unknown timing. Read lead-updates.md separately if needed.\n\n'
              'ID | assigned UTC | helper | matched turn UTC / seconds | preview\n')
    rows, detail_bytes, unavailable = [], 0, 0
    for i, call in enumerate(assignments, 1):
        name = call['target'].rsplit('/', 1)[-1]
        helper = helpers.get(name) or next((h for h in helpers.values() if h['id'] == call['target']), {})
        turn = next((t for t in helper.get('turns', []) if t['start'] >= call['at'] - 2), None)
        # Stop association if an assignment was never started before a later one.
        following = next((c for c in assignments if c['at'] > call['at'] and c['target'] == call['target']), None)
        public = [u for u in helper.get('public', []) if turn and u['turn'] == turn['id']]
        preview = excerpt(call['text']) if call['text'] is not None else ('[assignment encrypted; helper update] ' + excerpt(public[0]['text']) if public else '[assignment encrypted; no visible update]')
        unavailable += call['text'] is None
        key = f'{i:03d}'
        duration = str(round(turn['end'] - turn['start'])) if turn and turn['end'] else '?'
        if turn and turn.get('interrupted'):duration+=' (interrupted)'
        rows.append(f'{key} | {iso(call["at"])} | {name} | {iso(turn["start"]) if turn else "?"} / {duration} | {preview.replace("|", "/")}\n')
        detail = f'# Assignment {key}\n\nAssigned UTC: {iso(call["at"])}\nHelper: {name}\nThread: {helper.get("id", "unknown")}\nTool: {call["tool"]}\n\n## Full assignment\n\n' + (call['text'] if call['text'] is not None else '[Assignment text encrypted in native history; unavailable.]') + '\n'
        if turn:
            detail += f'\nMatched helper turn: {turn["id"]}\nStart UTC: {iso(turn["start"])}\nEnd UTC: {iso(turn["end"])}\nElapsed seconds: {duration}\n'
        boundary = following['at'] if following else float('inf')
        for message in calls:
            if message['tool'] == 'send_message' and message['target'] == call['target'] and call['at'] <= message['at'] < boundary:
                detail += f'\n## Message received {iso(message["at"])} UTC\n\n' + (message['text'] if message['text'] is not None else '[Message encrypted in native history; unavailable.]') + '\n'
        for u in public:
            detail += f'\n## Helper {u["phase"]} {iso(u["at"])} UTC\n\n{u["text"]}\n'
        dest = details_dir / f'{key}.md'
        dest.write_text(detail)
        detail_bytes += len(detail.encode())
    index = header + ''.join(rows) + '\nFull records: activity/details/NNN.md.\n'
    (root / 'index.md').write_text(index)
    (root / 'lead-updates.md').write_text('# Visible lead updates\n\n' + '\n\n'.join(f'## {iso(u["at"])} UTC\n\n{u["text"]}' for u in lead_updates))
    metrics = {'assignments': len(assignments), 'unavailable_assignment_texts': unavailable,
               'index_bytes': len(index.encode()), 'detail_bytes': detail_bytes,
               'lead_update_bytes': (root / 'lead-updates.md').stat().st_size,
               'source_log_bytes': sum(p.stat().st_size for p in paths.values())}
    # Written last so incomplete builds will be retried.
    (root / 'source.json').write_text(json.dumps({'digest': digest, 'metrics': metrics}, indent=2))
    return root
