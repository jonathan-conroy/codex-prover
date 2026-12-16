"""Dashboard choices and measurement presentation; no model calls."""
DEFAULT_HELPERS = 3
MAX_HELPERS = 20

ASTRA_MODEL = 'gpt-6.3-astra'
MODEL_LABELS = {'gpt-6.2-sol': 'Sol 6.2', ASTRA_MODEL: 'Astra 6.3'}
MODEL_ALIASES = {'gpt-6.1-sol': 'gpt-6.2-sol', 'gpt-6-astra': ASTRA_MODEL,
                 'gpt-6.2-astra': ASTRA_MODEL}


def current_model(model):
    return MODEL_ALIASES.get(model, model)


def work_time(intervals,active_threads,now):
    spans=[]
    for row in intervals:
        if row['kind']=='discussion':continue
        end=row['ended']
        if end is None:
            if row['thread'] not in active_threads:continue
            end=now
        start=row['started']
        end=min(now,end)
        if end>start:spans.append((start,end))
    agent_seconds=sum(end-start for start,end in spans)
    wall_seconds=0
    left=right=None
    for start,end in sorted(spans):
        if right is not None and start<=right:
            right=max(right,end)
        else:
            if right is not None:wall_seconds+=right-left
            left,right=start,end
    if right is not None:wall_seconds+=right-left
    return {'research_seconds':wall_seconds,'agent_seconds':agent_seconds}


def session_control(project, account, now):
    state=project['state']
    if state in ('running','starting'):
        return {'action':'pause','label':'Pause','disabled':state=='starting'}
    if state=='finishing':
        return {'action':'pause','label':'Pausing…','disabled':True}
    if (state=='paused' and project.get('session') and project.get('deadline',0)>now
            and project.get('account')==account):
        return {'action':'resume','label':'Resume','disabled':False}
    return {'action':'start','label':'Start session','disabled':False}


def validate_helper_count(value):
    try:
        count = int(str(value))
    except ValueError:
        raise ValueError(f'Choose a whole number of helpers from 0 to {MAX_HELPERS}') from None
    if not 0 <= count <= MAX_HELPERS:
        raise ValueError(f'Choose a whole number of helpers from 0 to {MAX_HELPERS}')
    return count


def validate_model(model):
    if not isinstance(model, str) or model not in MODEL_LABELS:
        raise ValueError('Choose Sol or Astra')


def allowance_change(start, end):
    """Return percentage points consumed, never consumption across a reset."""
    if not start or not end or start.get('remaining') is None or end.get('remaining') is None:
        return {'value': None, 'note': 'Not recorded'}
    if start.get('fresh') is False or end.get('fresh') is False:
        return {'value': None, 'note': 'Fresh allowance reading unavailable'}
    if not start.get('observed') or not end.get('observed') or end['observed'] < start['observed']:
        return {'value': None, 'note': 'Not recorded'}
    if start.get('resetsAt') != end.get('resetsAt') or end['remaining'] > start['remaining']:
        return {'value': None, 'note': 'Allowance reset during session'}
    return {'value': round(start['remaining'] - end['remaining'], 2), 'note': 'Account-wide percentage points'}


def project_totals(project, sessions, limits):
    """Sum observed session allowance deltas and time-weight recorded RAM."""
    ongoing = project['state'] in ('running', 'starting', 'finishing')
    values = []
    for session in sessions:
        live = ongoing and session['id'] == project.get('session')
        end = limits.get(session.get('account')) if live else session.get('allowance_end')
        change = allowance_change(session.get('allowance_start'), end)
        if change['value'] is not None:
            values.append(change['value'])
    missing = len(sessions) - len(values)
    note = (f'{missing} session(s) unavailable or crossed an allowance reset' if missing
            else 'Account-wide percentage points across all sessions')
    change = {'value': round(sum(values), 2) if values else None,
              'note': note if sessions else 'Not recorded',
              'ongoing': ongoing, 'partial': bool(missing),
              'recorded_sessions': len(values), 'total_sessions': len(sessions)}
    history = dict(project.get('ram_history', {}))
    if project.get('ram'):
        # Current measurement replaces any archive for the same session.
        history[project.get('session') or 'current'] = project['ram']
    samples = list(history.values())
    averages = [s for s in samples if not s.get('invalid_average')]
    seconds = sum(s.get('seconds', 0) for s in averages)
    weighted = sum(s.get('weighted', 0) for s in averages)
    lasts = [s['last'] for s in averages if s.get('last') is not None]
    peaks = [s['peak'] for s in samples if s.get('peak') is not None]
    average = weighted / seconds if seconds else (sum(lasts) / len(lasts) if lasts else None)
    return {'usage_change': change,
            'average_ram_mib': round(average) if average is not None else None,
            'peak_ram_mib': round(max(peaks)) if peaks else None,
            'ram_average_partial': len(averages)<len(samples),
            'ram_recorded_sessions': len(samples), 'ram_total_sessions': len(sessions)}
