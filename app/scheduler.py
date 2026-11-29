"""Durable shared queue and account window maintenance; no scheduling model calls."""
import json
import logging
import time
import uuid
from pathlib import Path

# Weekly percentage points per project-hour, normalized to Gmail's allowance.
# All-Astra seed: 48 + 12 + 55 points over 24.7 project-hours (Nov 19-23).
MANUAL_RATES = {'gpt-6.2-sol': 1.5747, 'gpt-6.2-astra': 3.8300}
QUEUE_RATE = 4.7
QUEUE_MODEL = 'gpt-6.2-astra'
QUEUE_HOURS = 5
QUEUE_PARALLELISM = 3
BUSY=('running','starting','finishing')

class Scheduler:
    def __init__(self,c):
        self.c=c;self.store=c.store;self.last_tick=0
        with self.store.db() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS queue_entries(project TEXT PRIMARY KEY,priority INTEGER,model TEXT,remaining INTEGER,next_round INTEGER DEFAULT 0,enabled INTEGER DEFAULT 1);
            CREATE TABLE IF NOT EXISTS queue_runs(id TEXT PRIMARY KEY,project TEXT,account TEXT,request_id TEXT UNIQUE,session TEXT,state TEXT,counted INTEGER DEFAULT 0,created REAL,ended REAL,reason TEXT);
            CREATE TABLE IF NOT EXISTS scheduler_config(id INTEGER PRIMARY KEY,data TEXT);
            CREATE TABLE IF NOT EXISTS allowance_observations(account TEXT,at REAL,remaining REAL,reset REAL,workload REAL);
            CREATE TABLE IF NOT EXISTS activation_checks(account TEXT PRIMARY KEY,data TEXT);
            CREATE TABLE IF NOT EXISTS session_followups(
                after_session TEXT PRIMARY KEY, batch TEXT NOT NULL, project TEXT NOT NULL,
                account TEXT NOT NULL, helper_model TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'waiting', detail TEXT);
            ''')
            db.execute("INSERT OR IGNORE INTO scheduler_config VALUES (1,?)",(json.dumps({'enabled':True,'multipliers':{},'activation':False}),))
        self.migrate_layout()

    def config(self):return json.loads(self.store.rows('SELECT data FROM scheduler_config WHERE id=1')[0]['data'])
    def configure(self,**changes):
        v=self.config();v.update(changes);self.store.execute('UPDATE scheduler_config SET data=? WHERE id=1',(json.dumps(v),))
    def multiplier(self,a):return max(.1,float(self.config().get('multipliers',{}).get(a,1)))
    def migrate_layout(self):
        if 'project_order' in self.config():
            return
        visible = [p for p in self.store.projects() if not p.get('hidden')]
        rank = {'running': 0, 'starting': 0, 'finishing': 0, 'paused': 1, 'draft': 2}
        visible.sort(key=lambda p: (rank.get(p['state'], 3), -p.get('created', 0)))
        projects = {p['id']: p for p in visible}
        queued = [r['project'] for r in self.store.rows(
            "SELECT project FROM queue_entries WHERE enabled=1 AND remaining>0 ORDER BY priority")
            if r['project'] in projects and self.c.research_status(projects[r['project']]) != 'resolved']
        # Preserve history while starting the new rotation at the visible top.
        previous_run = self.store.rows('SELECT COALESCE(MAX(rowid),0) AS row FROM queue_runs')[0]['row']
        self.configure(project_order=[*queued, None, *(ident for ident in projects if ident not in queued)],
                       rotation_after=previous_run)

    def layout(self, projects=None):
        if projects is None:
            projects = self.store.projects()
        visible = {p['id'] for p in projects if not p.get('hidden')}
        order = [key for key in self.config()['project_order'] if key is None or key in visible]
        # Newly created and restored items appear below the divider.
        order.extend(p['id'] for p in sorted(projects, key=lambda p: p['created'])
                     if p['id'] in visible and p['id'] not in order)
        return order

    def hold(self, ident):
        order = self.layout()
        if ident in order[:order.index(None)]:
            order.remove(ident)
            order.insert(order.index(None) + 1, ident)
            self.configure(project_order=order)

    def count_run(self, p):
        if p.get('queue_run_id'):
            self.store.execute(
                "UPDATE queue_runs SET counted=1,state='running',session=? WHERE id=? AND counted=0",
                (p['session'], p['queue_run_id']))

    def project_rate(self, project):
        # Older queue sessions did not override the project model or referee.
        if project.get('queue_run_id'):
            rows = self.store.rows('SELECT data FROM sessions WHERE id=?', (project.get('session'),))
            if rows and json.loads(rows[0]['data']).get('referee_model') == QUEUE_MODEL:
                return QUEUE_RATE
        return MANUAL_RATES.get(project['model'], MANUAL_RATES['gpt-6.2-sol'])

    def observe(self, account, observation):
        if not observation.get('fresh') or observation.get('remaining') is None:
            return
        workload = sum(self.project_rate(p) / self.multiplier(account)
                       for p in self.store.projects() if p.get('account') == account and p['state'] in BUSY)
        self.store.execute('INSERT INTO allowance_observations VALUES (?,?,?,?,?)',
                           (account, observation['observed'], observation['remaining'], observation.get('resetsAt'), workload))

    def memory_room(self):
        try:
            mem={l.split(':')[0]:int(l.split()[1])*1024 for l in Path('/proc/meminfo').read_text().splitlines()}
            if mem['MemAvailable']<850*1024**2:return False
            from core import runtime_ram_mib
            used=runtime_ram_mib()
            if used is None:return False
            # Discover ceiling without assuming the live/portable slice name.
            groups=list(Path('/sys/fs/cgroup/user.slice').glob('user-*.slice/user@*.service/codex.slice/*/memory.max'))
            limits=[int(p.read_text())/1024**2 for p in groups if p.read_text().strip().isdigit()]
            return bool(limits) and min(limits)-used>850
        except (OSError,ValueError):return False
    def active_projects(self, projects):
        active = {p['id'] for p in projects if p['state'] in BUSY}
        active.update(r['project'] for r in self.store.rows(
            "SELECT DISTINCT project FROM threads WHERE kind!='discussion' AND active=1"))
        return active

    def eligible_projects(self, projects, queued, active, now):
        if not queued:
            return []
        by_id = {p['id']: p for p in projects}
        reserved = {r['after_session'] for r in self.store.rows(
            "SELECT after_session FROM session_followups WHERE status='waiting'")}
        previous = self.store.rows(
            'SELECT project FROM queue_runs WHERE counted=1 AND rowid>? ORDER BY rowid DESC LIMIT 1',
            (self.config().get('rotation_after', 0),))
        if previous and previous[0]['project'] in queued:
            pivot = queued.index(previous[0]['project']) + 1
            queued = queued[pivot:] + queued[:pivot]
        return [by_id[ident] for ident in queued if ident not in active
                and by_id[ident].get('session') not in reserved
                and by_id[ident]['state'] in ('draft', 'paused')
                and (by_id[ident]['state'] != 'paused' or by_id[ident].get('deadline', 0) <= now)
                and self.c.research_status(by_id[ident]) not in ('resolved', 'in_review')]

    def forecast(self, account, observation, projects, free_slots, candidates, now):
        remaining, reset = observation.get('remaining'), observation.get('resetsAt')
        if (not observation.get('fresh') or now-observation.get('observed', 0) > 600
                or observation.get('ordinaryUsageAllowed') is False
                or not remaining or not reset or reset <= now or not candidates or free_slots <= 0):
            return None

        scale = self.multiplier(account)
        hours = (reset-now) / 3600
        current_rate = sum(self.project_rate(p) / scale for p in projects
                           if p['state'] in BUSY and p.get('account') == account)
        samples = self.store.rows(
            'SELECT * FROM allowance_observations WHERE account=? AND at>? AND ABS(reset-?)<60 ORDER BY at',
            (account, now-5400, reset))
        if len(samples) > 1 and samples[-1]['at']-samples[0]['at'] >= 1800:
            measured = (samples[0]['remaining']-samples[-1]['remaining']) * 3600 / (samples[-1]['at']-samples[0]['at'])
            local = sum(s['workload'] for s in samples) / len(samples)
            # A recent outside burst informs the estimate for at most an hour.
            current_rate += max(0, measured-local) / max(1, hours)

        if current_rate*hours >= remaining:
            return None
        added_rate = min(free_slots, candidates)*QUEUE_RATE/scale
        estimate = reset - remaining/(current_rate+added_rate)*3600
        return {'account': account, 'estimated_start': max(now, estimate), 'due': estimate <= now, 'reset': reset}

    def view(self, projects=None):
        if projects is None:
            projects = self.store.projects()
        order = self.layout(projects)
        queued = order[:order.index(None)]
        enabled = self.config()['enabled']
        active = self.active_projects(projects)
        settings = self.store.settings()
        now = time.time()
        eligible = self.eligible_projects(projects, queued, active, now) if enabled else []
        estimates = [forecast for a in settings['accounts']
                     if (forecast := self.forecast(a, settings['limits'].get(a, {}), projects,
                                                   QUEUE_PARALLELISM-len(active), len(eligible), now))]
        next_start = min(estimates, key=lambda f: (f['estimated_start'], f['reset']), default=None)
        if next_start:
            key = next_start['account']
            next_start['label'] = settings['accounts'][key].get('label', key.upper())
        return {'order': order, 'enabled': enabled, 'next_start': next_start}

    def history(self):
        return self.store.rows('''SELECT p.id AS project, json_extract(p.data,'$.title') AS title,
            COUNT(*) AS sessions_run FROM queue_runs r JOIN projects p ON r.project=p.id
            WHERE r.counted=1 GROUP BY p.id ORDER BY MAX(r.created) DESC''')

    def tick(self):
        now=time.time()
        if now-self.last_tick<60:return
        self.last_tick=now
        with self.c.lock:
            self.reconcile()
            for p in self.store.projects():
                if p.get('pending_context_session') and p.get('thread'):
                    try:
                        turns=self.c.rpc(p['account']).call('thread/turns/list',{'threadId':p['thread'],'limit':1,'itemsView':'summary'}).get('data',[])
                        if turns and (turns[0].get('startedAt') or 0)>=p.get('started',0)-2:self.c.count_session(p)
                    except Exception:pass
            for account in self.store.settings()['accounts']:
                try:
                    self.activation(account,now)
                except Exception:
                    logging.exception('Account activation pending: %s',account)
            self.start_followups()
            if self.config()['enabled']:
                self.dispatch(now)

    def dispatch(self, now):
        projects = self.store.projects()
        active = self.active_projects(projects)
        free_slots = QUEUE_PARALLELISM-len(active)
        if free_slots <= 0:
            return
        order = self.layout(projects)
        queued = order[:order.index(None)]
        eligible = self.eligible_projects(projects, queued, active, now)
        if not eligible or not self.memory_room():
            return
        settings = self.store.settings()
        recent_failures = {(r['project'], r['account']) for r in self.store.rows(
            "SELECT project,account FROM queue_runs WHERE state='attention' AND created>?", (now-900,))}
        accounts = sorted(settings['accounts'], key=lambda a: settings['limits'].get(a, {}).get('resetsAt') or float('inf'))
        for account in accounts:
            candidates = [p for p in eligible if (p['id'], account) not in recent_failures]
            forecast = self.forecast(account, settings['limits'].get(account, {}), projects,
                                     free_slots, len(candidates), now)
            if not forecast or not forecast['due']:
                continue
            for p in candidates:
                if not free_slots or not self.memory_room():
                    return
                ident = p['id']
                request_id = uuid.uuid4().hex
                self.store.execute(
                    "INSERT INTO queue_runs(id,project,account,request_id,state,created) VALUES (?,?,?,?,'reserved',?)",
                    (request_id, ident, account, request_id, time.time()))
                # Retry an interrupted admission on a later tick. Other candidates can still run.
                try:
                    self.c.start(ident, request_id, queue_run_id=request_id, queue_reset=forecast['reset'])
                except Exception as error:
                    self.store.execute("UPDATE queue_runs SET state='attention',reason=? WHERE id=?",
                                       (str(error), request_id))
                    if self.store.get(ident).get('last_start') == request_id:
                        # A native start may have happened before an RPC failed.
                        free_slots -= 1
                        eligible.remove(p)
                    continue
                free_slots -= 1
                eligible.remove(p)

    def start_followups(self):
        """Dispatch each authorized successor once, after every predecessor in its batch settles."""
        rows = self.store.rows("SELECT * FROM session_followups WHERE status='waiting'")
        waiting_batches = set()
        for row in rows:
            p = self.store.get(row['project'])
            if p.get('session') != row['after_session']:
                continue
            if p['state'] in BUSY or self.store.rows(
                    "SELECT 1 FROM threads WHERE project=? AND kind!='discussion' AND active=1 LIMIT 1", (p['id'],)):
                waiting_batches.add(row['batch'])

        for row in rows:
            if row['batch'] in waiting_batches:
                continue
            p = self.store.get(row['project'])
            status, detail = 'skipped', ''
            if p.get('last_start') == row['request_id']:
                status = 'attention' if p['state'] == 'error' else 'started'
                detail = p.get('reason') if status == 'attention' else p.get('session')
            elif p.get('session') != row['after_session']:
                detail = 'Another session already started'
            elif p['state'] == 'finished' or self.c.research_status(p) == 'resolved':
                detail = 'Resolved'
            elif p.get('hidden') or p.get('selected_account') != row['account'] or p.get('reason') == 'Paused by user':
                detail = 'Project hidden, account changed, or paused by user'
            else:
                limits = self.store.settings()['limits'].get(row['account'], {})
                if limits.get('remaining') == 0 or limits.get('ordinaryUsageAllowed') is False:
                    continue
                try:
                    successor = self.c.start(p['id'], row['request_id'], helper_model=row['helper_model'])
                    status, detail = 'started', successor['session']
                except Exception as error:
                    # Preflight failures can be retried. Once start has claimed a session,
                    # a lost acknowledgement must never create another one.
                    failed = self.store.get(p['id'])
                    status = 'attention' if failed.get('last_start') == row['request_id'] else 'waiting'
                    detail = str(error)
            if (row['status'], row['detail']) != (status, detail):
                self.store.execute('UPDATE session_followups SET status=?,detail=? WHERE after_session=?',
                                   (status, detail, row['after_session']))

    def reconcile(self):
        for run in self.store.rows("SELECT * FROM queue_runs WHERE state IN ('reserved','running','attention')"):
            p=self.store.get(run['project'])
            if p.get('queue_run_id')!=run['id']:continue
            if not run['counted'] and p.get('thread'):
                try:
                    turns=self.c.rpc(run['account']).call('thread/turns/list',{'threadId':p['thread'],'limit':1,'itemsView':'summary'}).get('data',[])
                    if turns and (turns[0].get('startedAt') or 0)>=p.get('started',0)-2:self.c.count_session(p)
                except Exception:continue
            if p['state'] not in BUSY:
                self.store.execute('UPDATE queue_runs SET state=?,ended=?,reason=? WHERE id=?',('ended' if p['state'] in ('paused','finished') else 'attention',p.get('ended',time.time()),p.get('reason'),run['id']))
    def save_activation(self,a,d):self.store.execute('INSERT OR REPLACE INTO activation_checks VALUES (?,?)',(a,json.dumps(d)))
    def activation(self,a,now):
        if not self.config().get('activation'):return
        o=self.store.settings()['limits'].get(a,{})
        if not o.get('fresh') or now-o.get('observed',0)>600:return
        rows=self.store.rows('SELECT data FROM activation_checks WHERE account=?',(a,));d=json.loads(rows[0]['data']) if rows else {'reset':o.get('resetsAt'),'state':'waiting'}
        if not d.get('reset'):return
        if d['state']=='waiting' and now<d['reset'] and abs((o.get('resetsAt') or d['reset'])-d['reset'])>60:
            d['reset']=o['resetsAt'];self.save_activation(a,d)
        if d['state']=='waiting' and now>=d['reset']+60:
            ordinary=max((p.get('last_inference_at',0) for p in self.store.projects() if p.get('account')==a),default=0)
            if ordinary>d['reset']:
                d.update(state='check_due',completed=ordinary,verify_due_at=ordinary+3600,after=o,skipped='Ordinary inference already activated this window');self.save_activation(a,d);return
            r=self.c.rpc(a);work=self.store.root/'state/activation';work.mkdir(exist_ok=True)
            # Persist the thread before submitting a single inference.
            t=r.call('thread/start',{'model':'gpt-6.2-sol','cwd':str(work),'approvalPolicy':'never','sandbox':'read-only','config':{'agents.enabled':False,'features.goals':False,'features.shell_tool':False,'model_reasoning_effort':'low','features.apps':False,'features.plugins':False,'skills.bundled.enabled':False,'skills.include_instructions':False}})['thread']['id']
            d.update(state='submitting',thread=t,submitted=now);self.save_activation(a,d)
            try:r.call('turn/start',{'threadId':t,'model':'gpt-6.2-sol','effort':'low','input':[{'type':'text','text':'Reply with exactly OK. Do not use tools.'}]})
            except Exception as e:d['error']=str(e)
            d['state']='pending';self.save_activation(a,d)
        elif d['state'] in ('pending','submitting'):
            turns=self.c.rpc(a).call('thread/turns/list',{'threadId':d['thread'],'limit':1,'itemsView':'summary'}).get('data',[])
            if turns and turns[0]['status']=='completed':d.update(state='check_due',completed=turns[0].get('completedAt') or now,verify_due_at=(turns[0].get('completedAt') or now)+3600,after=o);self.save_activation(a,d)
            elif now-d['submitted']>600:d.update(state='unconfirmed',reason='Activation outcome requires inspection',next_reset=o.get('resetsAt'));self.save_activation(a,d)
        elif d['state']=='check_due' and now>=d['verify_due_at']:
            current=o.get('resetsAt',0);expected=d['completed']+o.get('windowDurationMins',10080)*60
            d.update(state='verified' if abs(current-expected)<300 else 'unconfirmed',checked=now,check=o,reason='Reset remains anchored to activation' if abs(current-expected)<300 else 'Reset anchor was not confirmed; inspect for manual reset or a sliding clock',next_reset=current);self.save_activation(a,d)
        elif d['state'] in ('verified','unconfirmed') and now>=d.get('next_reset',1e20)+60:
            d={'reset':d['next_reset'],'state':'waiting'};self.save_activation(a,d)
        else:self.save_activation(a,d)
