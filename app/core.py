import hashlib
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid

from protocol import RPC, RPCRejected
from activity import build_activity
from pdf_refs import references
from snapshot_storage import object_file
from ui import (ASTRA_MODEL, DEFAULT_HELPERS, MODEL_ALIASES, current_model,
                session_control, validate_helper_count, validate_model)
from config import APP_ROOT, ROOT, RUNTIME_UNIT, runtime_memory_file

ACCOUNTS = {chr(code): str(ROOT / 'accounts' / chr(code)) for code in range(ord('a'), ord('z')+1)}
DISCUSSION_FILE_POLICY_VERSION = 2
DISCUSSION_MODEL = ASTRA_MODEL
RESEARCH_SUBAGENT_MODEL = 'gpt-6.2-sol'


def runtime_ram_mib():
    path = runtime_memory_file()
    if path is None:
        return None
    try:
        return int(path.read_text()) / 1024**2
    except OSError:
        return None


def checked(base, name):
    base = Path(base).resolve()
    path = base / name
    if path.is_symlink() or not path.resolve().is_relative_to(base):
        raise ValueError('Path outside project')
    return path.resolve()


def snapshot(workspace, dest, include=()):
    """Freeze selected documents, sharing immutable bytes across project snapshots."""
    workspace, dest = Path(workspace), Path(dest)
    files = []
    for p in workspace.rglob('*'):
        rel = p.relative_to(workspace)
        if p.is_symlink() or p.name == 'AGENTS.md' or any(x.startswith('.') for x in rel.parts):
            continue
        manuscript_asset = rel.parts[0] == 'manuscript' and p.suffix.lower() in {
            '.sty', '.cls', '.png', '.jpg', '.jpeg', '.pdf', '.eps', '.svg'}
        if p.is_file() and (p.suffix in {'.md', '.tex', '.bib'} or manuscript_asset or rel.parts[0] == 'attachments'):
            checked(workspace, str(rel))
            files.append(p)
    for name in include:
        p=checked(workspace,name)
        if p.is_file() and p not in files:
            files.append(p)
    manifest = {str(p.relative_to(workspace)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    ident = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    target = dest / ident
    if target.exists():
        return target
    dest.mkdir(parents=True, exist_ok=True)
    temporary = dest / ('.' + uuid.uuid4().hex)
    temporary.mkdir()
    try:
        for p in files:
            rel = str(p.relative_to(workspace))
            data = p.read_bytes()
            if hashlib.sha256(data).hexdigest() != manifest[rel]:
                raise ValueError('Research files changed while snapshotting; try again shortly')
            out = temporary / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            obj = object_file(workspace.parent / '.snapshot-objects', manifest[rel], data)
            os.link(obj, out)
        (temporary / 'manifest.json').write_text(json.dumps({'candidate_sha256': ident,
            'created_at': time.time(), 'files': manifest}, indent=2))
        temporary.rename(target)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return target


class Store:
    def __init__(self, root=ROOT):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        (self.root / 'state').mkdir(parents=True, exist_ok=True)
        self.path = self.root / 'state/controller.sqlite3'
        self.lock = threading.RLock()
        with self.db() as db:
            db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS threads(id TEXT PRIMARY KEY, project TEXT, kind TEXT,
              active INTEGER DEFAULT 0, started REAL, seconds REAL DEFAULT 0, turns INTEGER DEFAULT 0,
              usage TEXT, turn_id TEXT, model TEXT, role TEXT);
            CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY, project TEXT, kind TEXT,
              role TEXT, text TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS guidance(id TEXT PRIMARY KEY, project TEXT, text TEXT,
              created REAL, state TEXT);
            CREATE TABLE IF NOT EXISTS message_files(id TEXT PRIMARY KEY, paths TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS guidance_delivery(id TEXT PRIMARY KEY, delivered REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, project TEXT, data TEXT);
            CREATE TABLE IF NOT EXISTS work_intervals(
              thread TEXT, turn TEXT, project TEXT, kind TEXT, started REAL, ended REAL,
              PRIMARY KEY(thread,turn));
            CREATE TABLE IF NOT EXISTS work_interruptions(
              thread TEXT, turn TEXT, ended REAL, reason TEXT,
              PRIMARY KEY(thread,turn));
            ''')
        current = self.settings()
        if current is None:
            self.save_settings({'account': None, 'limits': {}, 'accounts': {}})
        elif 'reserve' in current:
            # Drop the obsolete local allowance cap from persisted settings.
            current.pop('reserve')
            self.save_settings(current)

        self.upgrade_model_defaults()

    def upgrade_model_defaults(self):
        # Update project preferences in place, preserving display order and session history.
        with self.db() as db:
            for old, new in MODEL_ALIASES.items():
                for field in ('$.model', '$.subagent_model'):
                    db.execute("UPDATE projects SET data=json_set(data,?,?) WHERE json_extract(data,?)=?",
                               (field, new, field, old))
            db.execute("""UPDATE projects SET data=json_set(data,'$.subagent_model',?)
                          WHERE json_extract(data,'$.subagent_model') IS NULL""", (RESEARCH_SUBAGENT_MODEL,))
            db.execute("""UPDATE projects SET data=json_set(data,'$.effort','max')
                          WHERE json_extract(data,'$.effort') IS NOT 'max'""")
        for p in self.projects():
            roles=self.root/'projects'/p['id']/'workspace/.codex/agents'
            for name in ('math_helper','math_referee'):
                path=roles/(name+'.toml')
                if path.is_file() and not path.is_symlink():
                    old = path.read_text()
                    new = old.replace('GPT-6.1 Sol','GPT-6.2 Sol').replace('GPT-6.2 Astra','GPT-6.3 Astra')
                    for source, target in MODEL_ALIASES.items():
                        new = new.replace(source, target)
                    if new!=old:path.write_text(new)
        with self.db() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='queue_entries'").fetchone():
                for old,new in MODEL_ALIASES.items():db.execute('UPDATE queue_entries SET model=? WHERE model=?',(new,old))

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def rows(self, sql, args=()):
        with self.db() as db:
            return [dict(r) for r in db.execute(sql, args)]

    def execute(self, sql, args=()):
        with self.db() as db:
            db.execute(sql, args)

    def projects(self):
        return [json.loads(r['data']) for r in self.rows('SELECT data FROM projects ORDER BY rowid DESC')]

    def get(self, ident):
        r = self.rows('SELECT data FROM projects WHERE id=?', (ident,))
        if not r:
            raise ValueError('Unknown project')
        return json.loads(r[0]['data'])

    def save(self, p):
        self.execute('INSERT OR REPLACE INTO projects VALUES (?,?)', (p['id'], json.dumps(p)))

    def settings(self):
        r = self.rows('SELECT data FROM settings WHERE id=1')
        return json.loads(r[0]['data']) if r else None

    def save_settings(self, s):
        self.execute('INSERT OR REPLACE INTO settings VALUES (1,?)', (json.dumps(s),))

    def record_work(self, thread, project, kind, turn, live=True):
        if kind=='discussion' or not turn.get('id'):
            return
        prior=self.rows('SELECT started FROM work_intervals WHERE thread=? AND turn=?',(thread,turn['id']))
        started=turn.get('startedAt')
        if started is None:
            if not live and not prior:return
            started=prior[0]['started'] if prior else time.time()
        ended=turn.get('completedAt')
        if turn.get('durationMs') is not None and ended is not None:
            ended=started+turn['durationMs']/1000
        if live and ended is None and turn.get('status') not in (None,'inProgress'):
            ended=time.time()
        cutoff=self.rows('SELECT ended FROM work_interruptions WHERE thread=? AND turn=?',(thread,turn['id']))
        if cutoff:
            ended=min(ended,cutoff[0]['ended']) if ended is not None else cutoff[0]['ended']
        self.execute('''INSERT INTO work_intervals VALUES (?,?,?,?,?,?)
            ON CONFLICT(thread,turn) DO UPDATE SET started=excluded.started,
              ended=COALESCE(excluded.ended,work_intervals.ended)''',
            (thread,turn['id'],project,kind,started,ended))


class Controller:
    def __init__(self, store=None, connect=True):
        self.store = store or Store()
        self.clients = {}
        self.disconnected = {}
        self.lock = threading.RLock()
        self.preview_lock = threading.Lock()
        self.last_probe = 0
        self.login_attempts = {}
        from scheduler import Scheduler
        self.scheduler = Scheduler(self)
        if connect:
            threading.Thread(target=self.loop, daemon=True).start()

    def prompt(self, stem):
        return next((APP_ROOT / 'prompts').glob(stem + '*')).read_text()

    def rpc(self, account, discussion=False):
        key = account + ('-discussion' if discussion else '')
        if account not in ACCOUNTS:
            raise ValueError('Invalid account')
        r = self.clients.get(key)
        if not r or not r.alive:
            subprocess.run(['systemctl','--user','start',f'{RUNTIME_UNIT}{key}.service'],check=True,
                           capture_output=True,timeout=30)
            path = self.store.root / f'state/sockets/{key}.sock'
            for _ in range(50):
                if path.exists():
                    break
                time.sleep(.1)
            r = self.clients[key] = RPC(self.store.root / f'state/sockets/{key}.sock',
                lambda m, p: self.event(key, m, p), self.read_tool if discussion else None)
        return r

    def interrupt_project(self, p, ended, reason, allowance=None):
        """Close interrupted work once, without activating a native thread."""
        workers=[]
        for t in self.store.rows("SELECT * FROM threads WHERE project=? AND kind!='discussion' AND active=1",(p['id'],)):
            duration=max(0,ended-(t['started'] or ended))
            self.store.execute('UPDATE threads SET active=0,seconds=seconds+? WHERE id=?',(duration,t['id']))
            self.store.execute('UPDATE work_intervals SET ended=? WHERE thread=? AND ended IS NULL',
                               (ended,t['id']))
            self.store.execute('INSERT OR IGNORE INTO work_interruptions VALUES (?,?,?,?)',
                               (t['id'],t['turn_id'],ended,reason))
            workers.append({'thread':t['id'],'turn':t['turn_id'],'ended':ended})
        p.update(state='error',reason=reason,ended=ended,guidance_hold=False,interrupted=True)
        stats=p.get('ram',{})
        if stats.get('at',ended)>ended+10:
            # Only aggregate RAM samples are stored: a polluted average cannot
            # be reconstructed by subtracting an invented idle baseline.
            stats.update(invalid_average=True,seconds=0,weighted=0)
            stats.pop('last',None)
        self.store.save(p)
        rows=self.store.rows('SELECT data FROM sessions WHERE id=?',(p.get('session'),))
        if rows:
            data=json.loads(rows[0]['data'])
            event={'kind':'interrupted','at':ended,'reason':reason}
            if not any(e.get('kind')=='interrupted' and e.get('at')==ended for e in data.get('events',[])):
                data.setdefault('events',[]).append(event)
            data.update(ended=ended,interrupted=True,allowance_end=allowance)
            self.store.execute('UPDATE sessions SET data=? WHERE id=?',(json.dumps(data),p['session']))
        root=self.store.root/'projects'/p['id']/'records/incidents'
        root.mkdir(parents=True,exist_ok=True)
        record=root/f'{int(ended)}-runtime-interrupted.json'
        if not record.exists():
            record.write_text(json.dumps({'at':ended,'reason':reason,'session':p.get('session'),'workers':workers},indent=2)+'\n')
        logging.error('Project %s interrupted at %s: %s',p['id'],ended,reason)

    def reconcile_discussion(self, p, tid, r, loaded):
        """Restore a lost subscription or collect its saved answer without starting a turn."""
        with self.lock:
            if tid in loaded:
                r.call('thread/resume', {'threadId':tid, 'excludeTurns':True})
            turns=r.call('thread/turns/list', {'threadId':tid, 'limit':1, 'itemsView':'summary'}).get('data',[])
            if not turns:
                self.store.execute('UPDATE threads SET active=0 WHERE id=?',(tid,))
                return
            turn=turns[0]
            active=tid in loaded and turn['status']=='inProgress'
            for item in turn.get('items',[]):
                if item.get('type')=='agentMessage' and item.get('text'):
                    created=(item.get('completedAtMs') or item.get('startedAtMs') or 0)/1000 or turn.get('completedAt') or time.time()
                    self.store.execute('INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?)',
                        (item['id'],p['id'],'discussion','assistant',item['text'],created))
            rows=self.store.rows('SELECT * FROM threads WHERE id=?',(tid,))
            if rows:
                t=rows[0]
                duration=max(0,(turn.get('completedAt') or time.time())-(t['started'] or time.time())) if t['active'] and not active else 0
                self.store.execute('UPDATE threads SET active=?,seconds=seconds+?,turn_id=? WHERE id=?',
                    (int(active),duration,turn['id'],tid))
            if not active and turn['status']!='completed':
                self.store.execute('INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?)',
                    ('discussion-interrupted-'+turn['id'],p['id'],'discussion','assistant',
                     'The discussion was interrupted before completing its answer. You can send your question again.',
                     turn.get('completedAt') or time.time()))

    def recover_discussions(self):
        for t in self.store.rows("SELECT * FROM threads WHERE kind='discussion' AND active=1"):
            p=self.store.get(t['project'])
            key=next((k for k,v in p.get('threads',{}).items() if v==t['id'] and k.endswith('-discussion')),None)
            if not key:
                continue
            try:
                r=self.rpc(key.split('-')[0],True)
                loaded=r.call('thread/loaded/list').get('data',[])
                loaded={v if isinstance(v,str) else v['id'] for v in loaded}
                self.reconcile_discussion(p,t['id'],r,loaded)
            except Exception:
                self.disconnected.setdefault(key,time.time())
                logging.exception('Discussion recovery pending for %s',t['id'])

    def reconcile_connection(self, key, ended):
        """Reattach to surviving work; never resume an unloaded thread."""
        discussion=key.endswith('-discussion');account=key.split('-')[0]
        r=self.rpc(account,discussion)
        loaded=r.call('thread/loaded/list').get('data',[])
        loaded={t if isinstance(t,str) else t['id'] for t in loaded}
        for p in self.store.projects():
            tid=p.get('threads',{}).get(key)
            if not tid:continue
            if discussion:
                self.reconcile_discussion(p,tid,r,loaded)
                continue
            if p.get('account')!=account or p['state'] not in ('running','finishing','starting'):
                continue
            if p.get('started',0)>ended:
                continue  # A delayed disconnect must not end a newer session.
            if tid not in loaded:
                obs=self.store.settings()['limits'].get(account)
                if obs and obs.get('observed',0)>ended:obs=None
                self.interrupt_project(p,ended,'Research runtime disconnected; unfinished work was interrupted. Explicit start required.',obs)
                continue
            for t in self.store.rows("SELECT * FROM threads WHERE project=? AND kind!='discussion'",(p['id'],)):
                if t['id'] not in loaded:
                    if t['active']:
                        self.store.execute('UPDATE threads SET active=0,seconds=seconds+? WHERE id=?',
                            (max(0,ended-(t['started'] or ended)),t['id']))
                        self.store.execute('UPDATE work_intervals SET ended=? WHERE thread=? AND ended IS NULL',(ended,t['id']))
                        self.store.execute('INSERT OR IGNORE INTO work_interruptions VALUES (?,?,?,?)',
                            (t['id'],t['turn_id'],ended,'Worker unloaded during disconnection'))
                    continue
                r.call('thread/resume',{'threadId':t['id'],'excludeTurns':True})
                turns=r.call('thread/turns/list',{'threadId':t['id'],'limit':1}).get('data',[])
                if not turns:continue
                turn=turns[0];active=turn['status']=='inProgress'
                self.store.record_work(t['id'],p['id'],t['kind'],turn,live=False)
                if t['active'] and not active:
                    stop=turn.get('completedAt') or ended
                    self.store.execute('UPDATE threads SET active=0,seconds=seconds+? WHERE id=?',
                        (max(0,stop-(t['started'] or stop)),t['id']))
                elif active and (not t['active'] or t['turn_id']!=turn['id']):
                    self.store.execute('UPDATE threads SET active=1,started=?,turn_id=?,turns=turns+1 WHERE id=?',
                        (turn.get('startedAt') or ended,turn['id'],t['id']))
            self.settle(p['id'])

    def create(self, title, problem, model='gpt-6.2-sol', *, hours=5, helpers=DEFAULT_HELPERS, account=None,
               subagent_model=RESEARCH_SUBAGENT_MODEL):
        validate_model(model)
        validate_model(subagent_model)
        hours = float(hours)
        if not 0.01 <= hours <= 168:
            raise ValueError('Duration must be 0.01–168 hours')
        helpers = validate_helper_count(helpers)
        selected = account or self.store.settings()['account']
        if selected not in self.store.settings().get('accounts', {'a':{},'b':{}}):
            raise ValueError('Choose a signed-in account')
        ident = uuid.uuid4().hex[:12]
        w = self.store.root / 'projects' / ident / 'workspace'
        w.mkdir(parents=True)
        (w / 'problem.md').write_text(problem)
        (w / 'AGENTS.md').write_text(self.prompt('00-'))
        (w / 'STATUS.md').write_text('# Research status\n\nNot started.\n')
        (w / 'sources.md').write_text('# Sources\n\nTo be studied by the lead.\n')
        (w / 'manuscript').mkdir()
        (w / 'manuscript/manuscript.tex').write_text('\\documentclass{article}\n\\usepackage{amsmath,amssymb,amsthm}\n\\usepackage[hidelinks]{hyperref}\n\\begin{document}\nResearch has not started.\n\\end{document}\n')
        (w / 'attachments').mkdir()
        self.write_research_roles(w, subagent_model, subagent_model)
        (w / 'snapshot-candidate').write_text(SNAPSHOT_UTILITY)
        (w / 'snapshot-candidate').chmod(0o700)
        p = {'id': ident, 'title': title or 'Untitled research', 'state': 'draft',
             'model': model, 'effort': 'max', 'subagent_model': subagent_model, 'hours': hours, 'helpers': helpers,
             'threads': {}, 'created': time.time(), 'reason': '', 'preview': {}, 'snapshots': {},
             'selected_account': selected, 'research_status': 'open'}
        self.store.save(p)
        return p

    def write_research_roles(self, workspace, helper_model=RESEARCH_SUBAGENT_MODEL, referee_model=RESEARCH_SUBAGENT_MODEL):
        roles = checked(workspace, '.codex/agents')
        roles.mkdir(parents=True, exist_ok=True)
        definitions = (
            ('math_helper', '04-', 'Investigate one focused mathematical task and save a report for the lead.'),
            ('math_referee', '07-', 'Independently check a frozen candidate proof or counterexample for mathematical correctness.'),
        )
        for name, stem, description in definitions:
            model = helper_model if name == 'math_helper' else referee_model
            path = checked(roles, name + '.toml')
            contents = (
                f'name = {json.dumps(name)}\n'
                f'description = {json.dumps(description)}\n'
                f'model = {json.dumps(model)}\n'
                'model_reasoning_effort = "max"\n'
                f'developer_instructions = {json.dumps(self.prompt(stem))}\n'
            )
            if not path.exists() or path.read_text() != contents:
                path.write_text(contents)

    def workspace(self, p):
        return self.store.root / 'projects' / p['id'] / 'workspace'

    def ensure_usage_allowed(self, account):
        s = self.store.settings()
        obs = s['limits'].get(account, {})
        if obs.get('ordinaryUsageAllowed') is False:
            raise ValueError('Account usage is currently limited')

    def refresh_limits(self, account):
        result = self.rpc(account).call('account/rateLimits/read')
        buckets=result.get('rateLimitsByLimitId') or {}
        limits = buckets.get('codex') or result.get('rateLimits', {})
        windows = [limits[k] for k in ('primary', 'secondary') if limits.get(k)]
        weekly = [w for w in windows if w.get('windowDurationMins', 0) >= 10000]
        remaining = 100 - weekly[0]['usedPercent'] if weekly else None
        s = self.store.settings()
        prior = s['limits'].get(account, {})
        # Keep the last known percentage for display when a probe is incomplete.
        s['limits'][account] = {'remaining': remaining if remaining is not None else prior.get('remaining'),
            'observed': time.time(), 'ordinaryUsageAllowed': result.get('ordinaryUsageAllowed'),
            'fresh': remaining is not None,
            'resetsAt': weekly[0].get('resetsAt') if weekly else prior.get('resetsAt'),
            'windowDurationMins':weekly[0].get('windowDurationMins') if weekly else prior.get('windowDurationMins',10080)}
        self.store.save_settings(s)
        # Cache identity metadata alongside the ordinary allowance probe, not in page requests.
        try:
            identity=self.rpc(account).call('account/read',{'refreshToken':False}).get('account') or {}
            label=identity.get('email') or identity.get('workspaceName')
            if label:
                record=s.setdefault('accounts',{}).setdefault(account,{})
                record['email']=identity.get('email') or record.get('email')
                record.setdefault('label',label)
                self.store.save_settings(s)
        except Exception:
            logging.exception('Account identity unavailable; retaining cached label')
        self.scheduler.observe(account,s['limits'][account])
        return s['limits'][account]

    def sample_resources(self,p,now=None,memory=None):
        now=time.time() if now is None else now
        memory=runtime_ram_mib() if memory is None else memory
        if memory is None:
            return
        stats=p.setdefault('ram',{'weighted':0,'seconds':0,'peak':memory})
        if stats.get('at') is not None:
            duration=min(10,max(0,now-stats['at']))
            stats['weighted']+=stats['last']*duration
            stats['seconds']+=duration
        stats.update(at=now,last=memory,peak=max(stats['peak'],memory))
        self.store.save(p)

    def record_session_end(self,p):
        rows=self.store.rows('SELECT data FROM sessions WHERE id=?',(p.get('session'),))
        if not rows:
            return
        data=json.loads(rows[0]['data'])
        if data.get('ended') is not None:
            return
        try:
            observation=self.refresh_limits(p['account'])
        except Exception:
            observation=None
            logging.exception('End allowance reading unavailable')
        data.update(ended=p.get('ended',time.time()),allowance_end=observation)
        self.store.execute('UPDATE sessions SET data=? WHERE id=?',(json.dumps(data),p['session']))

    def lead_context_count(self, project):
        count = project.get('lead_context_sessions')
        if count is not None:
            return count
        # Preserve the existing estimate for projects that predate lead tracking.
        sessions = self.store.rows('SELECT count(*) AS count FROM sessions WHERE project=?',
                                   (project['id'],))
        return min(2, sessions[0]['count'])

    def lead_refresh_checked(self, project, count=None):
        if project.get('fresh_lead_next'):
            return True
        interval = project.get('lead_refresh_every', 2)
        if not interval or project.get('skip_lead_refresh_next'):
            return False
        if count is None:
            count = self.lead_context_count(project)
        return count >= interval

    def research_status(self,p):
        if p.get('research_status') in ('resolved','in_review','partial'):
            return p['research_status']
        if p['state']=='finished' or (p.get('accepted_candidate') and
            (self.workspace(p)/'finalization.md').exists()):
            return 'resolved'
        if p['state']=='needs review' or self.store.rows("SELECT id FROM threads WHERE project=? AND role='math_referee' AND active=1",(p['id'],)):
            return 'in_review'
        return 'open'

    def mark_research_partial(self, project):
        project['research_status'] = 'partial'
        acceptance = project.pop('accepted_candidate', None)
        if acceptance is not None:
            project.setdefault('previous_acceptances', []).append(acceptance)
        self.store.save(project)

    def start(self, ident, request_id, queue_run_id=None, *, helper_model=None, queue_reset=None):
        with self.lock:
            p = self.store.get(ident)
            if p.get('last_start') == request_id or p['state'] in ('running', 'finishing', 'starting'):
                return p
            if shutil.disk_usage(self.store.root).free < 512 * 1024**2:
                raise ValueError('Less than 512 MiB free disk; free space before starting')
            if self.store.rows("SELECT id FROM threads WHERE project=? AND kind!='discussion' AND active=1",(ident,)):
                raise ValueError("Wait for existing research workers to finish")
            reopening_resolved = self.research_status(p) == 'resolved'
            account = p.get('selected_account') or self.store.settings()['account']
            session_settings = dict(model=p['model'], effort='max', hours=p['hours'], helpers=p['helpers'])
            helper_override = current_model(helper_model)
            referee_model = p['subagent_model']
            helper_model = helper_override or referee_model
            if queue_run_id:
                from scheduler import QUEUE_MODEL, QUEUE_HOURS

                run = self.store.rows('SELECT account FROM queue_runs WHERE id=? AND project=?',
                                      (queue_run_id, ident))[0]
                account = run['account']
                session_settings.update(model=QUEUE_MODEL, hours=QUEUE_HOURS)
                helper_model = referee_model = QUEUE_MODEL
            observation = self.refresh_limits(account)
            self.ensure_usage_allowed(account)
            if queue_run_id:
                reset = (observation or {}).get('resetsAt')
                if (not observation or not observation.get('fresh') or not observation.get('remaining')
                        or not reset or queue_reset is None or reset <= time.time() or abs(reset-queue_reset) >= 60):
                    raise ValueError('Weekly allowance changed before queue start')
            r = self.rpc(account)
            available = r.call('model/list')['data']
            model, effort = session_settings['model'], session_settings['effort']
            supported = {m['id']: {e['reasoningEffort'] for e in m['supportedReasoningEfforts']} for m in available}
            if effort not in supported.get(model, ()):
                raise ValueError('Requested model/effort unavailable')
            if session_settings['helpers']:
                for subagent in {helper_model, referee_model}:
                    if 'max' not in supported.get(subagent, ()):
                        raise ValueError(f'{subagent} unavailable at Max effort')
            if p.get('session') and p.get('ram'):
                p.setdefault('ram_history',{})[p['session']]=dict(p['ram'])
            if p.get('thread') and p.get('goal',{}).get('tokensUsed') is not None:
                p.setdefault('goal_tokens_by_thread',{})[p['thread']]=p['goal']['tokensUsed']
            p.setdefault('lead_context_account',p.get('account',account))
            now = time.time()
            deadline = now + session_settings['hours']*3600
            if queue_run_id:
                deadline = min(deadline, reset)
                if deadline <= now:
                    raise ValueError('Queue allowance window ended')
            tid = p['threads'].get(account)
            count = self.lead_context_count(p)
            if self.lead_refresh_checked(p, count) or p.get('lead_context_account', account) != account:
                tid = None
            fresh = not tid
            if tid:
                prior = self.store.rows(
                    "SELECT data FROM sessions WHERE project=? AND json_extract(data,'$.lead_thread_id')=? ORDER BY rowid DESC LIMIT 1",
                    (ident, tid))
                previous_helpers = json.loads(prior[0]['data']).get('helpers', DEFAULT_HELPERS) if prior else DEFAULT_HELPERS
                if previous_helpers != session_settings['helpers']:
                    self.unload_idle_lead(r, tid)
            p.update(state='starting', account=account, deadline=deadline, started=now,
                     last_start=request_id, reason='', session=uuid.uuid4().hex, queue_run_id=queue_run_id)
            p.pop('ended',None)
            p.pop('interrupted',None)
            p['paused_seconds']=0
            p.pop('ram',None)
            p['helper_baseline']=sum(t['seconds'] for t in self.store.rows("SELECT seconds FROM threads WHERE project=? AND kind='helper'",(ident,)))
            p['peak_helpers']=0
            self.store.save(p)
            self.sample_resources(p)
            try:
                self.write_research_roles(self.workspace(p), helper_model, referee_model)
                config = {'agents.enabled': True, 'agents.max_concurrent_threads_per_session': max(1,session_settings['helpers']),
                          'agents.default_subagent_model':helper_model, 'agents.default_subagent_reasoning_effort':'max',
                          'model_reasoning_effort':effort, 'skills.bundled.enabled':False,
                          'skills.include_instructions':False, 'features.apps':False, 'features.plugins':False,
                          'features.memories':False}
                if not session_settings['helpers']:
                    config['agents.enabled'] = False
                params = {'cwd': str(self.workspace(p)), 'model':model, 'approvalPolicy':'never',
                          'sandbox':'workspace-write', 'config':config, 'developerInstructions':self.prompt('01-')}
                if tid:
                    r.call('thread/resume', dict(params, threadId=tid, excludeTurns=True))
                    # Explicit resume is authorized and the session deadline is already durable.
                    # Previously paused threads remain paused until activation below.
                    r.call('thread/goal/set', {'threadId':tid, 'status':'paused', 'origin':'automatic'})
                else:
                    tid = r.call('thread/start', params)['thread']['id']
                    p['threads'][account] = tid
                p.update(thread=tid, state='running',lead_context_account=account,lead_context_sessions=0 if fresh else count)
                p['pending_context_session']=p['session']
                if fresh:
                    guidance=self.store.rows("SELECT * FROM guidance WHERE project=? AND state='delivered' ORDER BY created",(ident,))
                    for g in guidance:
                        files=self.store.rows('SELECT paths FROM message_files WHERE id=?',(g['id'],))
                        if files:g['text']+='\nAttachments: '+', '.join(json.loads(files[0]['paths']))
                    (self.workspace(p)/'HUMAN_GUIDANCE.md').write_text('Delivered human guidance. Lasting instructions persist unless revoked; turn-specific requests are historical.\n\n'+'\n\n'.join(str(g['created'])+'\n'+g['text'] for g in guidance))
                    report='session-reviews/'+p['session']+'.md'
                    text=self.prompt('05-')+'\nSave your short assessment to '+report+'. Read HUMAN_GUIDANCE.md for prior instructions.'
                    r.call('thread/inject_items',{'threadId':tid,'items':[{'type':'message','role':'user','content':[{'type':'input_text','text':text}]}]})
                self.store.save(p)
                self.store.execute('INSERT OR IGNORE INTO threads(id,project,kind,model) VALUES (?,?,?,?)',
                                   (tid, ident, 'lead',model))
                # Persist a visible boundary even when the lead conversation is reused.
                # This appends context without creating a model turn; activation below
                # starts the ordinary research turn once all instructions are present.
                r.call('thread/inject_items', {'threadId':tid, 'items':[
                    {'type':'message','role':'user','content':[{'type':'input_text','text':
                        f"New timed research session: {p['session']}. All pre-existing helper conversations "
                        "belong to earlier sessions. For helper work in this session, spawn new agents with "
                        "fresh context (fork_turns=\"none\", or fork_context=false); do not resume or send "
                        "follow-ups to older helpers. Reuse useful findings through saved project files. "
                        "Helpers created in this session may be reused across turns and pauses within it. "
                        f"The limit is {session_settings['helpers']} concurrent helper threads including the referee. "
                        f"Use {helper_model} for research helpers and {referee_model} for the independent referee, "
                        "both at Max reasoning. This supersedes any "
                        "earlier instructions that specified a different helper model."}]}]})
                self.apply_lead_settings(r,tid,session_settings)
                self.deliver_guidance(p)
                self.store.execute('INSERT INTO sessions VALUES (?,?,?)', (p['session'], ident, json.dumps({
                    'started':p['started'], 'deadline':p['deadline'], 'account':account,
                    'lead_thread_id':tid,'fresh_context':fresh,'model':model,'effort':effort,
                    'confirmed_model':model,'queue_run_id':queue_run_id,
                    'referee_model':referee_model, 'helpers':session_settings['helpers'],
                    'subagent_model':helper_model, 'helper_model_override':helper_override,
                    'usage_baselines':{t['id']:json.loads(t['usage']) for t in self.store.rows('SELECT * FROM threads WHERE project=?',(ident,)) if t['usage']},
                    'allowance_start':self.store.settings()['limits'].get(account)})))
                self.activate_research_goal(r, tid)
                if reopening_resolved:
                    self.mark_research_partial(p)
            except Exception as e:
                p = self.store.get(ident)
                p.update(state='error', reason=str(e))
                self.store.save(p)
                raise
            return p

    def unload_idle_lead(self, rpc, thread_id):
        """Reload a saved conversation to apply a changed helper limit."""
        def status():
            result = rpc.call('thread/read', {'threadId':thread_id, 'includeTurns':False})
            return result['thread']['status']['type']

        current = status()
        if current == 'notLoaded':
            return
        if current != 'idle':
            raise ValueError('Wait for the lead to finish before changing the helper count')
        rpc.call('thread/unsubscribe', {'threadId':thread_id})
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if status() == 'notLoaded':
                return
            time.sleep(0.1)
        raise ValueError('Codex is still unloading the idle lead. Close any other view of this thread and retry shortly.')

    def activate_research_goal(self, rpc, thread_id):
        args = {'threadId':thread_id, 'status':'active', 'origin':'user'}
        goal = rpc.call('thread/goal/get', {'threadId':thread_id}).get('goal')
        if not goal:
            args['objective'] = self.prompt('02-')
        else:
            objective = goal.get('objective','')
            for legacy in ('Use up to three helpers when useful.',
                           'Use up to three GPT-6.1 Sol Max helpers when useful.'):
                if legacy in objective:
                    args['objective'] = objective.replace(legacy, 'Use helpers within the session limit when useful.')
                    break
        rpc.call('thread/goal/set', args)

    def apply_lead_settings(self,r,tid,p):
        mode={'mode':'default','settings':{'model':p['model'],'reasoning_effort':p['effort']}}
        r.call('thread/settings/update',{'threadId':tid,'model':p['model'],'effort':p['effort'],'collaborationMode':mode})
        effective=r.call('thread/resume',{'threadId':tid,'excludeTurns':True})
        if effective.get('model',p['model'])!=p['model'] or effective.get('reasoningEffort',p['effort'])!=p['effort'] or (effective.get('collaborationMode') or mode)['settings']['model']!=p['model']:
            raise ValueError('Native lead model does not match requested model')

    def count_session(self,p):
        if p.get('pending_context_session') and p['pending_context_session']==p.get('session'):
            p['lead_context_sessions']=p.get('lead_context_sessions',0)+1
            p['fresh_lead_next']=False
            p.pop('skip_lead_refresh_next', None)
            p.pop('pending_context_session',None)
            self.store.save(p)
        self.scheduler.count_run(p)

    def pause(self, ident, reason='Paused by user'):
        with self.lock:
            p = self.store.get(ident)
            if reason=='Paused by user':self.scheduler.hold(ident)
            if p['state'] not in ('running','starting','finishing'):
                return
            if p['state']=='finishing' and not p.get('guidance_hold'):
                self.settle(ident)
                return
            p.update(state='finishing', reason=reason, guidance_hold=False)
            self.store.save(p)  # Persist intent before external mutation.
            self.rpc(p['account']).call('thread/goal/set',
                {'threadId':p['thread'],'status':'paused','origin':'automatic'})
            self.settle(p['id'])

    def resume(self, ident, request_id):
        """Continue a paused session without extending its original deadline."""
        with self.lock:
            p=self.store.get(ident)
            if p.get('last_resume')==request_id or p['state']=='running':
                return
            if session_control(p,p.get('account'),time.time())['action']!='resume':
                raise ValueError('This session has ended; start a new session')
            self.refresh_limits(p['account']);self.ensure_usage_allowed(p['account'])
            r=self.rpc(p['account'])
            rows=self.store.rows('SELECT data FROM sessions WHERE id=?',(p['session'],))
            record=json.loads(rows[0]['data']) if rows else {}
            session_settings = dict(p, effort='max')
            referee_model = p['subagent_model']
            helper_model = current_model(record.get('helper_model_override')) or referee_model
            # Only newer queued sessions pin all models for the whole session.
            if record.get('queue_run_id') and 'helpers' in record and current_model(record.get('referee_model')) == ASTRA_MODEL:
                session_settings = dict(record, model=current_model(record['model']), effort='max')
                helper_model = current_model(record['subagent_model'])
                referee_model = current_model(record['referee_model'])
            helper_count = session_settings['helpers']
            count_changed = record.get('helpers', DEFAULT_HELPERS) != helper_count
            if count_changed:
                self.unload_idle_lead(r, p['thread'])
            self.write_research_roles(self.workspace(p), helper_model, referee_model)
            r.call('thread/resume',{'threadId':p['thread'],'model':session_settings['model'],
                'excludeTurns':True, 'developerInstructions':self.prompt('01-'),
                'config':{'model_reasoning_effort':session_settings['effort'],'agents.enabled':bool(session_settings['helpers']),
                          'agents.max_concurrent_threads_per_session':max(1,session_settings['helpers']),
                          'agents.default_subagent_model':helper_model,
                          'agents.default_subagent_reasoning_effort':'max'}})
            self.apply_lead_settings(r,p['thread'],session_settings)
            model_changed = (record.get('subagent_model', RESEARCH_SUBAGENT_MODEL) != helper_model or
                             record.get('referee_model', RESEARCH_SUBAGENT_MODEL) != referee_model)
            if count_changed or model_changed:
                notice = (f"The limit for this session is {helper_count} concurrent helper threads including the referee. "
                          f"Use {helper_model} for research helpers and {referee_model} for referees, both at Max reasoning. "
                          "These settings supersede earlier helper instructions.")
                if model_changed:
                    notice += " For new assignments, spawn fresh helpers rather than reusing helpers from before this model setting."
                r.call('thread/inject_items', {'threadId':p['thread'],'items':[
                    {'type':'message','role':'user','content':[{'type':'input_text','text':notice}]}]})
            self.deliver_guidance(p)
            now=time.time()
            if now>=p['deadline']:
                raise ValueError('This session has ended; start a new session')
            p['paused_seconds']=p.get('paused_seconds',0)+max(0,now-p.get('ended',now))
            p.pop('ended',None)
            if p.get('ram'):
                p['ram']['at']=now
            p.update(state='running',reason='',last_resume=request_id)
            self.store.save(p)
            if rows:
                record.update(helpers=helper_count, subagent_model=helper_model, referee_model=referee_model,
                              confirmed_model=session_settings['model'])
                record.pop('ended',None);record.pop('allowance_end',None)
                record.setdefault('events',[]).append({'kind':'resumed','at':now})
                self.store.execute('UPDATE sessions SET data=? WHERE id=?',(json.dumps(record),p['session']))
            try:
                self.activate_research_goal(r, p['thread'])
            except Exception as e:
                p.update(state='error',reason=str(e));self.store.save(p)
                raise

    def settle(self, ident):
        p = self.store.get(ident)
        active = self.store.rows("SELECT id FROM threads WHERE project=? AND kind!='discussion' AND active=1", (ident,))
        if p['state'] == 'finishing' and not active:
            if p.get('guidance_hold') and time.time() < p['deadline']:
                self.deliver_guidance(p)
                p.update(state='running', guidance_hold=False, reason='')
                self.store.save(p)
                self.rpc(p['account']).call('thread/goal/set', {'threadId':p['thread'],'status':'active','origin':'user'})
            else:
                p.update(state='paused', ended=time.time())
                self.sample_resources(p,now=p['ended'])
                self.store.save(p)
                rows=self.store.rows('SELECT data FROM sessions WHERE id=?',(p.get('session'),))
                if rows:
                    record=json.loads(rows[0]['data'])
                    record.setdefault('events',[]).append({'kind':'paused','at':p['ended']})
                    self.store.execute('UPDATE sessions SET data=? WHERE id=?',(json.dumps(record),p['session']))
                self.record_session_end(p)

    def guide(self, ident, text, files=()):
        with self.lock:
            p = self.store.get(ident)
            guidance_id=uuid.uuid4().hex
            self.store.execute('INSERT INTO guidance VALUES (?,?,?,?,?)',
                (guidance_id, ident, text, time.time(), 'pending'))
            self.store.execute('INSERT INTO message_files VALUES (?,?)',(guidance_id,json.dumps(list(files))))
            if p['state'] == 'running':
                p.update(state='finishing', guidance_hold=True, reason='Finishing current turn before human guidance')
                self.store.save(p)
                self.rpc(p['account']).call('thread/goal/set', {'threadId':p['thread'],'status':'paused','origin':'automatic'})
                self.settle(ident)
            return guidance_id

    def deliver_guidance(self, p):
        rows = self.store.rows("SELECT * FROM guidance WHERE project=? AND state='pending' ORDER BY created", (p['id'],))
        for row in rows:
            files=self.store.rows('SELECT paths FROM message_files WHERE id=?',(row['id'],))
            extra='\n\nAttached project files: '+', '.join(json.loads(files[0]['paths'])) if files and json.loads(files[0]['paths']) else ''
            text = self.prompt('09-').replace('{{guidance_id}}',row['id']).replace('{{submitted_at}}',str(row['created'])).replace('{{guidance_text}}',row['text']+extra)
            self.store.execute("UPDATE guidance SET state='sending' WHERE id=?", (row['id'],))
            self.rpc(p['account']).call('thread/inject_items', {'threadId':p['thread'], 'items':[
                {'type':'message','role':'user','content':[{'type':'input_text','text':text}]}]})
            self.store.execute("UPDATE guidance SET state='delivered' WHERE id=?", (row['id'],))
            self.store.execute('INSERT OR REPLACE INTO guidance_delivery VALUES (?,?)',(row['id'],time.time()))

    def send_guidance_now(self, ident, guidance_id):
        with self.lock:
            p=self.store.get(ident)
            rows=self.store.rows('SELECT * FROM guidance WHERE id=? AND project=?',(guidance_id,ident))
            if not rows:raise ValueError('Unknown guidance')
            row=rows[0]
            if row['state']=='delivered':return  # A repeated click is harmless.
            if row['state']!='pending':raise ValueError('This guidance is not queued')
            ongoing=p['state'] in ('running','starting','finishing') or (p['state']=='paused' and p.get('deadline',0)>time.time())
            account=(p.get('account') if ongoing else p.get('selected_account')) or p.get('account')
            tid=p.get('threads',{}).get(account)
            if not tid:raise ValueError('Start a lead session before sending guidance immediately')
            r=self.rpc(account)
            loaded=r.call('thread/loaded/list').get('data',[])
            if tid not in {t if isinstance(t,str) else t['id'] for t in loaded}:
                raise ValueError('The lead is not loaded. Guidance remains queued for the next session.')
            turns=r.call('thread/turns/list',{'threadId':tid,'limit':1}).get('data',[])
            active=bool(turns and turns[0]['status']=='inProgress')
            files=self.store.rows('SELECT paths FROM message_files WHERE id=?',(guidance_id,))
            extra='\n\nAttached project files: '+', '.join(json.loads(files[0]['paths'])) if files and json.loads(files[0]['paths']) else ''
            text=self.prompt('09-').replace('{{guidance_id}}',guidance_id).replace('{{submitted_at}}',str(row['created'])).replace('{{guidance_text}}',row['text']+extra)
            self.store.execute("UPDATE guidance SET state='sending' WHERE id=?",(guidance_id,))
            try:
                if active:
                    r.call('turn/steer',{'threadId':tid,'expectedTurnId':turns[0]['id'],
                        'clientUserMessageId':guidance_id,'input':[{'type':'text','text':text}]})
                else:
                    r.call('thread/inject_items',{'threadId':tid,'items':[
                        {'type':'message','role':'user','content':[{'type':'input_text','text':text}]}]})
            except RPCRejected:
                self.store.execute("UPDATE guidance SET state='pending' WHERE id=?",(guidance_id,))
                raise
            except Exception as error:
                self.store.execute("UPDATE guidance SET state='uncertain' WHERE id=?",(guidance_id,))
                raise RuntimeError('Delivery could not be confirmed; it will not be resent automatically.') from error
            self.store.execute("UPDATE guidance SET state='delivered' WHERE id=?",(guidance_id,))
            self.store.execute('INSERT OR REPLACE INTO guidance_delivery VALUES (?,?)',(guidance_id,time.time()))
            outstanding=self.store.rows("SELECT id FROM guidance WHERE project=? AND state IN ('pending','sending','uncertain')",(ident,))
            if p['state']=='finishing' and p.get('guidance_hold') and not outstanding and time.time()<p.get('deadline',0):
                # Remove only the temporary guidance hold, preserving manual
                # pauses and the original authorized session deadline.
                try:
                    r.call('thread/goal/set',{'threadId':tid,'status':'active','origin':'user'})
                except Exception:
                    logging.exception('Guidance delivered; continuation will settle at the turn boundary')
                else:
                    p.update(state='running',guidance_hold=False,reason='')
                    self.store.save(p)

    def discuss(self, ident, question, request_id, files=()):
        with self.lock:
            if self.store.rows('SELECT id FROM messages WHERE id=?',(request_id,)):
                return
            p = self.store.get(ident)
            account = (p.get('account') if p['state'] in ('running','starting','finishing') or
                       (p['state']=='paused' and p.get('deadline',0)>time.time()) else
                       p.get('selected_account')) or p.get('account') or self.store.settings()['account']
            self.refresh_limits(account)
            self.ensure_usage_allowed(account)
            if self.store.rows("SELECT id FROM threads WHERE project=? AND kind='discussion' AND active=1",(ident,)):
                raise ValueError('Wait for the current discussion reply')
            r = self.rpc(account, True)
            snap = snapshot(self.workspace(p), self.store.root / 'projects' / ident / 'discussion')
            work = self.store.root / 'projects' / ident / 'discussion-work'
            (work / 'exports').mkdir(parents=True, exist_ok=True)
            key = account + '-discussion'
            tid = p['threads'].get(key)
            existing_thread = bool(tid)
            params = {'cwd':str(work), 'sandbox':'workspace-write','approvalPolicy':'never','model':DISCUSSION_MODEL,
                      'developerInstructions':self.prompt('10-'), 'config':{'agents.enabled':False,
                      'features.goals':False, 'features.apps':False,'features.plugins':False,
                      'features.shell_tool':True,
                      'features.memories':False,'skills.bundled.enabled':False,'skills.include_instructions':False,
                      'model_reasoning_effort':'xhigh'}}
            if not tid:
                params['dynamicTools']=[{'type':'function','name':'read_snapshot_file',
                    'description':'Read selected lines from a file in the current read-only research snapshot. Start with manifest.json to discover files.',
                    'inputSchema':{'type':'object','properties':{'path':{'type':'string'},
                    'offset':{'type':'integer'},'limit':{'type':'integer'}},'required':['path'],
                    'additionalProperties':False}}]
                tid = r.call('thread/start',params)['thread']['id']
                p['threads'][key] = tid
            else:
                r.call('thread/resume',dict(params,threadId=tid))
            text = question
            if files:
                text += '\n\nAttached snapshot files: '+', '.join(files)
            if p['snapshots'].get(key) != snap.name:
                before = p['snapshots'].get(key)
                changes = 'Initial snapshot' if not before else 'Saved research files have changed'
                text = self.prompt('11-').replace('{{snapshot_manifest_path}}', str(snap / 'manifest.json')).replace('{{changed_files_summary}}', changes).rstrip() + '\n\n' + question
            if existing_thread and p.get('discussion_file_policy_versions',{}).get(tid) != DISCUSSION_FILE_POLICY_VERSION:
                text = ('Discussion file access update: Your working directory is '+str(work)+'. '
                        'The research snapshot is read-only at '+str(snap)+'. '
                        'You may use shell file operations to prepare downloads under exports/ only; '
                        'do not modify the lead research workspace. The user cannot open VPS paths. '
                        'Link downloadable files as [Download](exports/name.ext), or existing snapshot files as '
                        '[Download](snapshot/'+snap.name+'/relative/path). '
                        'For manuscript citations use [descriptive text](manuscript#label=EXACT_LATEX_LABEL). '
                        'These open the existing manuscript viewer. Do not offer manuscript downloads unless explicitly asked. '
                        'The dashboard converts file links into downloads.\n\n' + text)
            self.store.execute('INSERT INTO threads(id,project,kind,model) VALUES (?,?,?,?) '
                               'ON CONFLICT(id) DO UPDATE SET model=excluded.model',
                               (tid,ident,'discussion',DISCUSSION_MODEL))
            p.setdefault('discussion_views',{})[tid]=str(snap)
            # Persist submission before calling; an uncertain response is never auto-retried.
            self.store.execute('INSERT INTO messages VALUES (?,?,?,?,?,?)',
                               (request_id,ident,'discussion','user',question,time.time()))
            self.store.execute('INSERT OR REPLACE INTO message_files VALUES (?,?)',(request_id,json.dumps(list(files))))
            self.store.save(p)
            result = r.call('turn/start',{'threadId':tid,'input':[{'type':'text','text':text}],
                          'model':DISCUSSION_MODEL,'effort':'xhigh','collaborationMode':{'mode':'default','settings':{'model':DISCUSSION_MODEL,'reasoning_effort':'xhigh'}},'clientUserMessageId':request_id,'cwd':str(work)})
            p['snapshots'][key] = snap.name
            p.setdefault('discussion_file_policy_versions',{})[tid] = DISCUSSION_FILE_POLICY_VERSION
            self.store.save(p)
            return result

    def read_tool(self, params):
        if params['tool']!='read_snapshot_file':
            raise ValueError('Unsupported tool')
        rows=self.store.rows("SELECT * FROM threads WHERE id=? AND kind='discussion'",(params['threadId'],))
        if not rows:
            raise ValueError('Unknown discussion thread')
        p=self.store.get(rows[0]['project'])
        base=Path(p['discussion_views'][params['threadId']])
        args=params['arguments']
        name=args['path']
        if name.startswith('activity/'):
            # Build only on explicit file read; never attach task history to prompts.
            with self.lock:
                threads=self.store.rows("SELECT * FROM threads WHERE project=? AND kind!='discussion'",(p['id'],))
                for t in threads:
                    t['interruptions']={r['turn']:r['ended'] for r in self.store.rows(
                        'SELECT turn,ended FROM work_interruptions WHERE thread=?',(t['id'],))}
                activity=build_activity(self.store.root/'projects'/p['id']/'records/activity',
                    threads,
                    [ACCOUNTS[a] for a in ACCOUNTS if a in p['threads']])
            path=checked(activity,name[len('activity/'):])
        else:
            path=checked(base,name)
        start=max(0,int(args.get('offset',0)))
        limit=min(200,max(1,int(args.get('limit',120))))
        import itertools
        with path.open(errors='replace') as f:
            text=''.join(itertools.islice(f,start,start+limit))
        return {'success':True,'contentItems':[{'type':'inputText','text':text[:24000]}]}

    def event(self, key, method, params):
        with self.lock:
            tid = params.get('threadId')
            if method == 'connection/lost':
                self.disconnected.setdefault(key,params.get('disconnectedAt',time.time()))
                logging.warning('Runtime connection lost: %s; checking for surviving work',key)
                return
            if method == 'thread/started':
                t = params.get('thread',{})
                parent = t.get('parentThreadId')
                rows = self.store.rows('SELECT * FROM threads WHERE id=?',(parent,)) if parent else []
                if rows:
                    self.store.execute('INSERT OR IGNORE INTO threads(id,project,kind,model,role) VALUES (?,?,?,?,?)',
                       (t['id'],rows[0]['project'],'helper',t.get('model'),t.get('agentRole')))
                return
            item=params.get('item',{})
            if item.get('type')=='subAgentActivity' and item.get('agentThreadId'):
                parent_rows=self.store.rows('SELECT * FROM threads WHERE id=?',(tid,))
                if parent_rows:
                    child=item['agentThreadId']
                    self.store.execute('INSERT OR IGNORE INTO threads(id,project,kind,model) VALUES (?,?,?,?)',
                        (child,parent_rows[0]['project'],'helper',item.get('model')))
                    try:
                        metadata=self.rpc(key.split('-')[0]).call('thread/read',{'threadId':child,'includeTurns':False})['thread']
                        self.store.execute('UPDATE threads SET model=?,role=? WHERE id=?',
                            (metadata.get('model'),metadata.get('agentRole'),child))
                    except Exception:
                        logging.exception('Could not obtain helper metadata')
            rows = self.store.rows('SELECT * FROM threads WHERE id=?',(tid,)) if tid else []
            if not rows and method == 'turn/started':
                root_turn = params.get('turn',{}).get('rootTurnId')
                parents = self.store.rows('SELECT * FROM threads WHERE turn_id=?',(root_turn,))
                if parents:
                    self.store.execute('INSERT OR IGNORE INTO threads(id,project,kind) VALUES (?,?,?)',
                        (tid,parents[0]['project'],'helper'))
                    rows = self.store.rows('SELECT * FROM threads WHERE id=?',(tid,))
            if not rows:
                return
            t = rows[0]
            p = self.store.get(t['project'])
            if method == 'turn/started':
                if t['kind']=='lead' and tid==p.get('thread'):self.count_session(p)
                self.store.record_work(tid,p['id'],t['kind'],params['turn'])
                if not t['active']:
                    self.store.execute('UPDATE threads SET active=1,started=?,turns=turns+1,turn_id=? WHERE id=?',
                        (time.time(), params['turn']['id'],tid))
                    count=len(self.store.rows("SELECT id FROM threads WHERE project=? AND kind='helper' AND active=1",(p['id'],)))
                    if count>p.get('peak_helpers',0):
                        p['peak_helpers']=count;self.store.save(p)
            elif method == 'turn/completed':
                self.store.record_work(tid,p['id'],t['kind'],params['turn'])
                duration = max(0,time.time()-(t['started'] or time.time())) if t['active'] else 0
                self.store.execute('UPDATE threads SET active=0,seconds=seconds+? WHERE id=?',(duration,tid))
                if params['turn'].get('error') and t['kind']=='lead' and tid==p.get('thread'):
                    quota='usageLimitExceeded' in str(params['turn']['error'])
                    p.update(state='finishing' if quota else 'error',reason='Account usage exhausted' if quota else str(params['turn']['error']),guidance_hold=False)
                    if quota:
                        self.store.save(p)
                        try:self.rpc(p['account']).call('thread/goal/set',{'threadId':tid,'status':'paused','origin':'automatic'})
                        except Exception:logging.exception('Quota pause will reconcile from native state')
                    self.store.save(p)
                self.settle(p['id'])
            elif method == 'thread/tokenUsage/updated':
                if t['kind']=='lead' and tid==p.get('thread'):
                    p['last_inference_at']=time.time();self.store.save(p)
                previous=json.loads(t['usage']) if t['usage'] else {}
                if params['tokenUsage']['total']['totalTokens']>=previous.get('total',{}).get('totalTokens',0):
                    self.store.execute('UPDATE threads SET usage=? WHERE id=?',(json.dumps(params['tokenUsage']),tid))
            elif method == 'thread/goal/updated' and t['kind']=='lead' and tid==p.get('thread'):
                goal = params.get('goal') or {}
                status = goal.get('status')
                if status=='complete' or (status=='paused' and p['state']=='running'):
                    current=self.rpc(p['account']).call('thread/goal/get',{'threadId':tid}).get('goal')
                    if current and current.get('status')!=status:
                        p['goal']=current
                        self.store.save(p)
                        return
                p['goal'] = goal
                if goal.get('tokensUsed') is not None:
                    p.setdefault('goal_tokens_by_thread',{})[tid]=goal['tokensUsed']
                if status == 'complete':
                    p.update(state='finished' if (self.workspace(p)/'finalization.md').exists() and p.get('accepted_candidate') else 'needs review',
                             reason='Goal completed; see finalization and referee records',ended=time.time())
                    if p['state']=='finished':
                        p['research_status']='resolved'
                    if p.get('ram'):
                        self.sample_resources(p,now=p['ended'])
                    self.record_session_end(p)
                elif status in ('blocked','usageLimited','budgetLimited'):
                    p.update(state='finishing' if status=='usageLimited' else 'blocked',reason='Account usage exhausted' if status=='usageLimited' else f'Native goal: {status}',guidance_hold=False)
                elif status=='paused' and p['state']=='running':
                    p.update(state='finishing',reason='Native goal paused; explicit resume required')
                self.store.save(p)
            elif method == 'item/completed':
                item = params.get('item',{})
                if item.get('type')=='agentMessage' and item.get('text'):
                    self.store.execute('INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?)',
                        (item['id'],p['id'],t['kind'],'assistant',item['text'],time.time()))
                    if t.get('role')=='math_referee' and item.get('phase')=='final_answer':
                        try:
                            verdict=json.loads(item['text'])
                            digest=verdict.get('candidate_sha256','')
                            candidate=checked(self.store.root/'projects'/p['id']/'records/reviews',digest)
                            if verdict.get('verdict')=='accept' and (candidate/'manifest.json').exists():
                                p['accepted_candidate']={'hash':digest,'reviewer':tid,'verdict':verdict}
                                self.store.save(p)
                        except (ValueError,TypeError):
                            pass

    def preview(self, p):
        w = self.workspace(p)
        if not self.preview_lock.acquire(False):
            return
        try:
            # Prefer the new self-contained source directory; read the old
            # layout until existing projects have moved their manuscript.
            new_main=w/'manuscript/manuscript.tex'
            relative_main=Path('manuscript/manuscript.tex') if new_main.exists() else Path('manuscript.tex')
            if not (w/relative_main).exists():
                return
            source_dir=w/'manuscript' if new_main.exists() else w
            if new_main.exists():
                files=(x for x in source_dir.rglob('*') if x.is_file())
            else:
                files=(x for x in [w/'manuscript.tex', *w.glob('*.bib'), *w.glob('*.sty'),
                    *w.glob('*.cls'), *w.glob('proofs/**/*'), *w.glob('figures/**/*')] if x.is_file())
            signature=sorted((str(x.relative_to(w)),x.stat().st_mtime_ns,x.stat().st_size)
                             for x in files if not x.is_symlink())
            if p.get('preview_signature')==[list(x) for x in signature] and 'references' in p.get('preview',{}):
                return
            snap = snapshot(w,self.store.root/'projects'/p['id']/'records/snapshots')
            p = self.store.get(p['id'])
            if p.get('preview',{}).get('attempt') == snap.name and 'references' in p.get('preview',{}):
                return
            build = self.store.root/'projects'/p['id']/'previews'
            build.mkdir(exist_ok=True)
            # Separate cwd and output directory; shell escape disabled, bounded runtime.
            result = subprocess.run(['timeout','90','prlimit','--as=536870912','--cpu=60','--',
                'pdflatex','-no-shell-escape','-interaction=nonstopmode',
                '-halt-on-error','-output-directory='+str(build),str(snap/relative_main)],
                cwd=snap/relative_main.parent,capture_output=True,timeout=100)
            with self.lock:
                p=self.store.get(p['id'])
                p['preview_signature']=signature
                old=p.get('preview',{})
                p['preview']={'attempt':snap.name,'ok':result.returncode==0,
                    'source':snap.name if result.returncode==0 else old.get('source'),
                    'references':old.get('references',{}),
                    'error':result.stdout.decode(errors='replace')[-3000:] if result.returncode else ''}
                if result.returncode==0:
                    shutil.copy2(build/'manuscript.pdf',build/'latest.pdf')
                    aux=build/'manuscript.aux'
                    p['preview']['references']=references(aux.read_text(errors='replace')) if aux.exists() else {}
                self.store.save(p)
        finally:
            self.preview_lock.release()

    def loop(self):
        self.recover()
        self.backfill_work()
        while True:
            try:
                with self.lock:
                    for key,ended in list(self.disconnected.items()):
                        try:
                            self.reconcile_connection(key,ended)
                            self.disconnected.pop(key,None)
                        except Exception:
                            logging.exception('Runtime reconciliation pending: %s',key)
                    for p in self.store.projects():
                        for request in self.workspace(p).glob('.snapshot-request-*.json'):
                            response=request.with_name(request.name.replace('request','response'))
                            if response.exists():
                                continue
                            try:
                                inputs=json.loads(request.read_text())
                                bundle=snapshot(self.workspace(p),self.store.root/'projects'/p['id']/'records/reviews',inputs.get('include',[]))
                                result={'manifest_path':str(bundle/'manifest.json'),'candidate_sha256':bundle.name}
                            except Exception as e:
                                result={'error':str(e)}
                            temporary=response.with_suffix('.tmp')
                            temporary.write_text(json.dumps(result));temporary.replace(response)
                        if p['state'] in ('running','finishing'):
                            if p.get('account') in self.disconnected:continue
                            self.sample_resources(p)
                            if time.time() >= p.get('deadline',0) and (p['state']=='running' or p.get('guidance_hold')):
                                self.pause(p['id'],'Session deadline reached')
                            else:
                                try:
                                    self.ensure_usage_allowed(p['account'])
                                except ValueError as e:
                                    self.pause(p['id'],str(e))
                            self.settle(p['id'])
                if time.time()-self.last_probe>300:
                    for account in self.store.settings().get('accounts',{}):
                        try:
                            with self.lock:
                                self.refresh_limits(account)
                        except Exception:
                            logging.exception('Allowance probe failed; preserving last known reading')
                    self.last_probe=time.time()
                self.scheduler.tick()
                threading.Thread(target=self.previews,daemon=True).start()
            except Exception:
                logging.exception('Controller iteration failed')
            time.sleep(2)

    def backfill_work(self):
        """Read saved native turn timestamps without loading/resuming a goal."""
        for p in self.store.projects():
            accounts=[a for a in ACCOUNTS if a in p.get('threads',{})]
            for thread in self.store.rows("SELECT id,kind FROM threads WHERE project=? AND kind!='discussion'",(p['id'],)):
                for account in accounts:
                    try:
                        cursor=None
                        while True:
                            args={'threadId':thread['id'],'limit':100}
                            if cursor:args['cursor']=cursor
                            page=self.rpc(account).call('thread/turns/list',args)
                            for turn in page.get('data',[]):
                                self.store.record_work(thread['id'],p['id'],thread['kind'],turn,live=False)
                            following=page.get('nextCursor')
                            if not following or following==cursor:break
                            cursor=following
                        break
                    except Exception:
                        logging.warning('Native work history unavailable for %s on account %s',thread['id'],account)

    def previews(self):
        for p in self.store.projects():
            try:
                self.preview(p)
            except Exception:
                logging.exception('Preview failed; research is unaffected')

    def recover(self):
        """Attach only to still-loaded work. A runtime crash never auto-resumes."""
        self.recover_discussions()
        for p in self.store.projects():
            if p['state'] not in ('running','finishing','starting'):
                continue
            try:
                r=self.rpc(p['account'])
                loaded=r.call('thread/loaded/list').get('data',[])
                loaded_ids=[t if isinstance(t,str) else t.get('id') for t in loaded]
                if p.get('thread') not in loaded_ids:
                    paths=[path for t in self.store.rows("SELECT id FROM threads WHERE project=? AND kind!='discussion'",(p['id'],))
                           for path in (self.store.root/'accounts'/p['account']/'sessions').glob('**/rollout-*-'+t['id']+'.jsonl')]
                    ended=max((path.stat().st_mtime for path in paths),default=time.time())
                    self.interrupt_project(p,ended,'Runtime restarted; work interrupted. End time estimated from last saved activity. Explicit start required.')
                    continue
                if p['state']=='finishing' or time.time()>=p['deadline']:
                    r.call('thread/goal/set',{'threadId':p['thread'],'status':'paused','origin':'automatic'})
                    p.update(state='finishing',reason='Recovered pending or overdue pause',
                             guidance_hold=bool(p.get('guidance_hold') and time.time()<p['deadline']))
                    self.store.save(p)
                for t in self.store.rows('SELECT * FROM threads WHERE project=?',(p['id'],)):
                    if t['id'] not in loaded_ids:
                        continue
                    r.call('thread/resume',{'threadId':t['id']})
                    turns=r.call('thread/turns/list',{'threadId':t['id'],'limit':1}).get('data',[])
                    active=bool(turns and turns[0]['status']=='inProgress')
                    self.store.execute('UPDATE threads SET active=? WHERE id=?',(int(active),t['id']))
                self.settle(p['id'])
            except Exception as e:
                p.update(state='error',reason='Recovery needs attention: '+str(e))
                self.store.save(p)


SNAPSHOT_UTILITY='''#!/usr/bin/env python3
import json, pathlib, sys, time, uuid
root=pathlib.Path(__file__).resolve().parent
ident=uuid.uuid4().hex
request=root/('.snapshot-request-'+ident+'.json')
response=root/('.snapshot-response-'+ident+'.json')
temporary=request.with_suffix('.tmp')
temporary.write_text(json.dumps({'include':sys.argv[1:]}))
temporary.replace(request)
for _ in range(150):
    if response.exists():
        result=json.loads(response.read_text())
        print(json.dumps(result))
        request.unlink(missing_ok=True);response.unlink(missing_ok=True)
        sys.exit(1 if 'error' in result else 0)
    time.sleep(.2)
sys.exit('Snapshot supervisor did not respond in 30 seconds; retry when available.')
'''
