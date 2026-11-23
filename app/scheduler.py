"""Durable shared queue and account window maintenance; no scheduling model calls."""
import json
import time
import uuid
from pathlib import Path

# Initial 6.2 forecasts inherit prior-generation measurements until calibrated.
RATES={'gpt-6.2-sol':1.5747,'gpt-6.2-astra':3.8300}
BUSY=('running','starting','finishing')

class Scheduler:
    def __init__(self,c):
        self.c=c;self.store=c.store;self.last_tick=0;self.shortfalls={}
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
            db.execute("INSERT OR IGNORE INTO scheduler_config VALUES (1,?)",(json.dumps({'enabled':True,'hours':5,'multipliers':{},'activation':False}),))

    def config(self):return json.loads(self.store.rows('SELECT data FROM scheduler_config WHERE id=1')[0]['data'])
    def configure(self,**changes):
        v=self.config();v.update(changes);self.store.execute('UPDATE scheduler_config SET data=? WHERE id=1',(json.dumps(v),))
    def multiplier(self,a):return max(.1,float(self.config().get('multipliers',{}).get(a,1)))
    def hold(self,p):self.store.execute('UPDATE queue_entries SET enabled=0 WHERE project=?',(p,))
    def entries(self):return self.store.rows('SELECT * FROM queue_entries ORDER BY next_round,priority')
    def count_run(self,p):
        rid=p.get('queue_run_id')
        if not rid:return
        with self.store.db() as db:
            row=db.execute('SELECT counted FROM queue_runs WHERE id=?',(rid,)).fetchone()
            if row and not row['counted']:
                db.execute("UPDATE queue_runs SET counted=1,state='running',session=? WHERE id=?",(p['session'],rid))
                db.execute('UPDATE queue_entries SET remaining=MAX(0,remaining-1),next_round=next_round+1 WHERE project=?',(p['id'],))
    def observe(self,a,o):
        if not o.get('fresh') or o.get('remaining') is None:return
        workload=sum(RATES.get(p['model'],RATES['gpt-6.2-sol'])/self.multiplier(a) for p in self.store.projects() if p.get('account')==a and p['state'] in BUSY)
        self.store.execute('INSERT INTO allowance_observations VALUES (?,?,?,?,?)',(a,o['observed'],o['remaining'],o.get('resetsAt'),workload))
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
    def forecast(self,a,now):
        o=self.store.settings()['limits'].get(a,{})
        r=o.get('remaining');reset=o.get('resetsAt');t=max(0,(reset-now)/3600) if reset else 0
        active=[p for p in self.store.projects() if p.get('account')==a and p['state'] in BUSY]
        rate=sum(RATES.get(p['model'],1.5747)/self.multiplier(a) for p in active)
        obs=self.store.rows('SELECT * FROM allowance_observations WHERE account=? AND at>? ORDER BY at',(a,now-5400))
        measured=None;outside=0
        if len(obs)>1 and obs[-1]['at']-obs[0]['at']>=1800 and abs(obs[-1]['reset']-obs[0]['reset'])<60:
            hours=(obs[-1]['at']-obs[0]['at'])/3600
            measured=max(0,(obs[0]['remaining']-obs[-1]['remaining'])/hours)
            work=sum(x['workload'] for x in obs)/len(obs)
            outside=max(0,measured-work)
            # Don't project a historical outside burst indefinitely.
            outside*=min(1,1/max(1,t))
            if work>0 and measured<work:rate*=max(.25,measured/work)
        reserved={r['after_session'] for r in self.store.rows("SELECT after_session FROM session_followups WHERE status='waiting'")}
        eligible=[]
        for e in self.entries():
            p=self.store.get(e['project'])
            if p.get('session') in reserved:continue
            if e['enabled'] and e['remaining']>0 and p['state'] in ('draft','paused') and not self.store.rows("SELECT id FROM threads WHERE project=? AND kind!='discussion' AND active=1",(p['id'],)) and not (p['state']=='paused' and p.get('deadline',0)>now):eligible.append(e)
        add=sum(RATES[e['model']]/self.multiplier(a) for e in eligible[:max(0,2-len(active))])
        projected=(rate+outside)*t
        due=r is not None and t>0 and projected<r and (rate+outside+add)*t<=r
        shortfall=r is not None and measured is not None and measured*t<r-max(2,.1*r)
        recent=self.store.rows('SELECT created FROM queue_runs WHERE account=? ORDER BY created DESC LIMIT 1',(a,))
        ready=not recent or now-recent[0]['created']>900
        demand=sum(e['remaining']*min(self.config()['hours'],t)*RATES[e['model']]/self.multiplier(a) for e in eligible)
        # Display the same two-project forecast used for admission; no new scheduling rule.
        forecast_rate=rate+outside+add
        estimated_start=(max(now,reset-(r/forecast_rate)*3600) if reset and r is not None and forecast_rate>0 and eligible else None)
        return dict(estimated_duration_hours=round(r/forecast_rate,1) if r is not None and forecast_rate>0 and eligible else None,estimated_start=estimated_start,account=a,demand=round(demand,2),predicted_remainder=round(max(0,(r or 0)-projected-demand),2),remaining=r,hours_left=round(t,2),rate=round(rate+outside,2),measured=measured,reset=reset,active=len(active),due=due or (bool(active) and shortfall and ready),eligible=eligible,stale=now-o.get('observed',0)>600 or not o.get('fresh'),allowed=o.get('ordinaryUsageAllowed') is not False)
    def view(self):
        now=time.time();titles={p['id']:p['title'] for p in self.store.projects()}
        return dict(config=self.config(),entries=[dict(e,title=titles.get(e['project'],e['project'])) for e in self.entries()],history=[dict(r,title=titles.get(r['project'],r['project'])) for r in self.store.rows('SELECT project,COUNT(*) AS sessions_run,MAX(created) AS last FROM queue_runs WHERE counted=1 GROUP BY project')],runs=self.store.rows('SELECT * FROM queue_runs ORDER BY created DESC LIMIT 50'),accounts=[dict(self.forecast(a,now),activation=json.loads(rows[0]['data']) if (rows:=self.store.rows('SELECT data FROM activation_checks WHERE account=?',(a,))) else {}) for a in self.store.settings()['accounts']])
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
            for a in self.store.settings()['accounts']:
                try:self.activation(a,now)
                except Exception:
                    import logging
                    logging.exception('Account activation pending: %s',a)
            self.start_followups()
            if not self.config()['enabled']:return
            for a in sorted(self.store.settings()['accounts'],key=lambda a:self.store.settings()['limits'].get(a,{}).get('resetsAt') or 1e20):
                f=self.forecast(a,now)
                if f['stale'] or not f['allowed'] or not f['remaining'] or not f['due'] or not f['eligible']:
                    self.shortfalls.pop(a,None);continue
                if f['active']>=2:
                    hits,at=self.shortfalls.get(a,(0,0))
                    if now-at>=300:self.shortfalls[a]=(hits+1,now)
                    if self.shortfalls.get(a,(0,0))[0]<2:continue
                if not self.memory_room():continue
                self.shortfalls.pop(a,None)
                e=f['eligible'][0];p=self.store.get(e['project']);rid=uuid.uuid4().hex
                self.store.execute('INSERT INTO queue_runs(id,project,account,request_id,state,created) VALUES (?,?,?,?,?,?)',(rid,p['id'],a,rid,'reserved',now))
                p.update(selected_account=a,model=e['model'],effort='max',hours=self.config()['hours'],queue_run_id=rid);self.store.save(p)
                try:self.c.start(p['id'],rid,queue_run_id=rid)
                except Exception as error:
                    self.store.execute("UPDATE queue_runs SET state='attention',reason=? WHERE id=?",(str(error),rid))
                    self.hold(p['id'])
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
