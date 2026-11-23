import json
import shutil
import sys
import time
from pathlib import Path
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from core import Controller,Store

@pytest.fixture
def c(tmp_path):
    shutil.copytree(Path(__file__).resolve().parents[2]/'prompts',tmp_path/'prompts')
    store=Store(tmp_path)
    store.save_settings({'account':'a','accounts':{'a':{'label':'Test A'},'b':{'label':'Test B'}},'limits':{}})
    return Controller(store,connect=False)

class Native:
    def __init__(self):self.n=0;self.calls=[];self.settings={}
    def call(self,m,a=None):
        self.calls.append((m,a))
        if m=='model/list':return {'data':[{'id':model,'supportedReasoningEfforts':[{'reasoningEffort':'max'}]} for model in ['gpt-6.2-sol','gpt-6.2-astra']]}
        if m=='thread/start':self.n+=1;return {'thread':{'id':f'lead{self.n}'}}
        if m=='thread/settings/update':self.settings[a['threadId']]=a
        if m=='thread/resume' and a['threadId'] in self.settings:
            x=self.settings[a['threadId']];return {'model':x['model'],'reasoningEffort':x['effort'],'collaborationMode':x['collaborationMode']}
        return {}

def test_context_renewal_and_count_once(c):
    r=Native();c.rpc=lambda *args:r;c.refresh_limits=lambda *a:None
    p=c.create('Test','Problem');ids=[]
    for n in range(3):
        c.start(p['id'],str(n));p=c.store.get(p['id']);ids.append(p['thread'])
        c.count_session(p);c.count_session(c.store.get(p['id']))
        p=c.store.get(p['id']);assert p['lead_context_sessions']==(1 if n!=1 else 2)
        p['state']='paused';c.store.save(p)
    assert ids[0]==ids[1] and ids[2]!=ids[1]
    assert (c.workspace(p)/'HUMAN_GUIDANCE.md').exists()

def test_queue_count_atomic_and_history_retained(c):
    p=c.create('Q','P');p.update(queue_run_id='run',session='s')
    c.store.execute('INSERT INTO queue_entries VALUES (?,0,?,2,0,1)',(p['id'],'gpt-6.2-sol'))
    c.store.execute("INSERT INTO queue_runs(id,project,account,state,created) VALUES (?,?,?,'reserved',?)",('run',p['id'],'a',time.time()))
    c.scheduler.count_run(p);c.scheduler.count_run(p)
    e=c.scheduler.entries()[0];assert e['remaining']==1 and e['next_round']==1
    c.store.execute('DELETE FROM queue_entries');assert c.scheduler.view()['history'][0]['sessions_run']==1

def test_forecast_ratio_and_external_usage(c):
    now=time.time();s=c.store.settings();s['limits']={a:{'remaining':20,'resetsAt':now+4*3600,'observed':now,'fresh':True} for a in ['a','b']};c.store.save_settings(s)
    c.scheduler.configure(multipliers={'a':2,'b':1})
    for i in range(3):
        p=c.create(str(i),'P');c.store.execute('INSERT INTO queue_entries VALUES (?,?,?,1,0,1)',(p['id'],i,'gpt-6.2-astra'))
    assert c.scheduler.forecast('a',now)['due']
    assert not c.scheduler.forecast('b',now)['due']
    for at,remaining in [(now-3600,50),(now,20)]:c.store.execute('INSERT INTO allowance_observations VALUES (?,?,?,?,0)',('a',at,remaining,now+14400))
    assert not c.scheduler.forecast('a',now)['due']

def test_model_update_before_activation(c):
    r=Native();c.rpc=lambda *a:r;c.refresh_limits=lambda *a:None
    p=c.create('M','P',model='gpt-6.2-astra');c.start(p['id'],'one')
    methods=[x[0] for x in r.calls]
    assert methods.index('thread/settings/update')<methods.index('thread/goal/set')
    session=json.loads(c.store.rows('SELECT data FROM sessions')[0]['data']);assert session['confirmed_model']=='gpt-6.2-astra'

def test_old_goal_cannot_finish_new_session(c):
    p=c.create('Old','P');p.update(thread='new',state='running');c.store.save(p)
    c.store.execute("INSERT INTO threads(id,project,kind) VALUES ('old',?,'lead')",(p['id'],))
    c.event('a','thread/goal/updated',{'threadId':'old','goal':{'status':'complete'}})
    assert c.store.get(p['id'])['state']=='running'

def test_activation_check_survives_restart(c):
    now=time.time();d={'state':'check_due','reset':now-3601,'completed':now-3601,'verify_due_at':now-1}
    s=c.store.settings();s['limits']['a']={'fresh':True,'observed':now,'remaining':100,'resetsAt':now-3601+604800};c.store.save_settings(s)
    c.scheduler.configure(activation=True);c.scheduler.save_activation('a',d)
    other=Controller(Store(c.store.root),connect=False);other.scheduler.activation('a',now)
    assert json.loads(c.store.rows('SELECT data FROM activation_checks')[0]['data'])['state']=='verified'

def test_rounds_across_accounts_and_quota_failure_count(c):
    now=time.time();s=c.store.settings();s['limits']={a:{'remaining':90,'resetsAt':now+3600,'observed':now,'fresh':True} for a in ['a','b']};c.store.save_settings(s)
    c.scheduler.memory_room=lambda:True
    c.scheduler.activation=lambda *a:None
    c.scheduler.reconcile=lambda:None
    projects=[c.create(str(i),'P') for i in range(3)]
    for i,p in enumerate(projects):c.store.execute('INSERT INTO queue_entries VALUES (?,?,?,2,0,1)',(p['id'],i,'gpt-6.2-sol'))
    admitted=[]
    def start(pid,rid,queue_run_id=None):
        p=c.store.get(pid);p.update(state='running',account='a' if not admitted else 'b',session=rid,queue_run_id=rid)
        c.store.save(p);c.scheduler.count_run(p);admitted.append(pid)
    c.start=start;c.scheduler.tick()
    assert admitted==[p['id'] for p in projects[:2]]
    assert c.scheduler.entries()[0]['project']==projects[2]['id']
    assert sum(r['sessions_run'] for r in c.scheduler.view()['history'])==2

def test_quota_completion_settles_and_keeps_context_count(c):
    p=c.create('Quota','P');p.update(thread='lead',account='a',state='running',session='s',pending_context_session='s',lead_context_sessions=1)
    c.store.save(p);c.store.execute("INSERT INTO threads(id,project,kind) VALUES ('lead',?,'lead')",(p['id'],))
    class R:
        def call(self,*a):return {}
    c.rpc=lambda *a:R()
    c.event('a','turn/started',{'threadId':'lead','turn':{'id':'t'}})
    c.event('a','turn/completed',{'threadId':'lead','turn':{'id':'t','status':'failed','error':{'codexErrorInfo':'usageLimitExceeded'}}})
    saved=c.store.get(p['id']);assert saved['state']=='paused' and saved['lead_context_sessions']==2

def test_single_save_reorders_and_preserves_rounds_and_history(c):
    from server import make_app
    p=c.create('First','P');q=c.create('Second','Q')
    c.store.execute('INSERT INTO queue_entries VALUES (?,0,?,3,2,0)',(p['id'],'gpt-6.2-sol'))
    baseline=c.scheduler.entries()
    client=make_app(c).test_client();client.get('/queue')
    with client.session_transaction() as session:token=session['csrf']
    body={'action':'save','expected':baseline,'entries':[{'project':q['id'],'model':'gpt-6.2-astra','remaining':2},{'project':p['id'],'model':'gpt-6.2-sol','remaining':4}],'config':{'enabled':True,'activation':False,'hours':5}}
    assert client.post('/api/queue',json=body).status_code==403
    assert client.post('/api/queue',json=body,headers={'X-CSRF-Token':token}).status_code==200
    rows=c.store.rows('SELECT * FROM queue_entries ORDER BY priority')
    assert [r['project'] for r in rows]==[q['id'],p['id']]
    assert rows[1]['next_round']==2 and rows[1]['enabled']==0
    # A stale page must not undo a session's decrement or a manual pause.
    config=c.scheduler.config()
    assert client.post('/api/queue',json=body,headers={'X-CSRF-Token':token}).status_code==400
    assert c.scheduler.config()==config
    assert c.store.rows('SELECT * FROM queue_entries ORDER BY priority')==rows

def test_model_migration_preserves_historical_records(c):
    p=c.create('Migration','P');p['model']='gpt-6-astra';c.store.save(p)
    c.store.execute('INSERT INTO queue_entries VALUES (?,0,?,2,0,1)',(p['id'],'gpt-6.1-sol'))
    historical=json.dumps({'model':'gpt-6-astra','confirmed_model':'gpt-6-astra'})
    c.store.execute('INSERT INTO sessions VALUES (?,?,?)',('old',p['id'],historical))
    role=c.workspace(p)/'.codex/agents/math_helper.toml';role.write_text('model = "gpt-6.1-sol"\n')
    c.store.upgrade_model_defaults();c.store.upgrade_model_defaults()
    assert c.store.get(p['id'])['model']=='gpt-6.2-astra'
    assert c.scheduler.entries()[0]['model']=='gpt-6.2-sol'
    assert 'gpt-6.2-sol' in role.read_text()
    assert c.store.rows("SELECT data FROM sessions WHERE id='old'")[0]['data']==historical

def test_delayed_completion_cannot_close_reactivated_session(c):
    p=c.create('Reactivated','P');p.update(state='running',account='a',thread='lead',session='new')
    c.store.save(p);c.store.execute("INSERT INTO threads(id,project,kind) VALUES ('lead',?,'lead')",(p['id'],))
    c.store.execute('INSERT INTO sessions VALUES (?,?,?)',('new',p['id'],json.dumps({'started':100})))
    class Native:
        def call(self,method,args):
            assert method=='thread/goal/get'
            return {'goal':{'status':'active','tokensUsed':123}}
    c.rpc=lambda *args:Native()
    c.event('a','thread/goal/updated',{'threadId':'lead','goal':{'status':'complete','tokensUsed':100}})
    saved=c.store.get(p['id'])
    assert saved['state']=='running' and 'ended' not in saved
    assert saved['goal']['status']=='active'
    assert 'ended' not in json.loads(c.store.rows("SELECT data FROM sessions WHERE id='new'")[0]['data'])


def test_due_refresh_can_be_unchecked_for_one_session(c):
    from server import make_app

    native = Native()
    c.rpc = lambda *args: native
    c.refresh_limits = lambda *args: None
    p = c.create('Keep the lead', 'P')
    p.update(state='paused', account='a', thread='original', threads={'a':'original'},
             lead_context_sessions=2)
    c.store.save(p)

    client = make_app(c).test_client()
    url = '/projects/'+p['id']
    assert b'id="fresh_lead_next" type="checkbox" checked' in client.get(url).data
    with client.session_transaction() as session:
        csrf = {'X-CSRF-Token':session['csrf']}
    status = '/api'+url
    assert client.get(status).json['lead_refresh_checked']
    settings = {key:p[key] for key in ('model','effort','hours','helpers')}
    settings['fresh_lead_next'] = False
    assert client.post(status+'/settings', json=settings, headers=csrf).status_code == 200
    assert not client.get(status).json['lead_refresh_checked']

    assert client.post(status+'/start', json={'request_id':'skip'}, headers=csrf).status_code == 200
    saved = c.store.get(p['id'])
    assert saved['thread'] == 'original'
    c.count_session(saved)
    assert client.get(status).json['lead_refresh_checked']
    c.pause(p['id'])
    assert client.post(status+'/start', json={'request_id':'refresh'}, headers=csrf).status_code == 200
    assert c.store.get(p['id'])['thread'] != 'original'
    assert not client.get(status).json['lead_refresh_checked']


def test_subagents_use_sol_on_astra_start_and_resume(c):
    import tomllib

    native = Native()
    c.rpc = lambda *args: native
    c.refresh_limits = lambda *args: None
    project = c.create('Astra lead', 'P', model='gpt-6.2-astra')
    ident = project['id']
    roles = c.workspace(project)/'.codex/agents'

    def check_roles():
        for name in ('math_helper', 'math_referee'):
            config = tomllib.loads((roles/(name+'.toml')).read_text())
            assert config['model'] == 'gpt-6.2-sol'
            assert config['model_reasoning_effort'] == 'max'

    check_roles()
    c.start(ident, 'astra-start')
    start = next(params for method, params in native.calls if method == 'thread/start')
    assert start['model'] == 'gpt-6.2-astra'
    assert start['config']['agents.default_subagent_model'] == 'gpt-6.2-sol'
    check_roles()

    c.pause(ident)
    project = c.store.get(ident)
    # Recreate the saved configuration from a session that inherited the lead model.
    session_id = project['session']
    record = json.loads(c.store.rows('SELECT data FROM sessions WHERE id=?',(session_id,))[0]['data'])
    record['subagent_model'] = 'gpt-6.2-astra'
    c.store.execute('UPDATE sessions SET data=? WHERE id=?',(json.dumps(record), session_id))
    for role in roles.glob('*.toml'):
        role.write_text(role.read_text().replace('gpt-6.2-sol', 'gpt-6.2-astra'))

    native.calls.clear()
    c.resume(ident, 'astra-resume')
    check_roles()
    method, params = native.calls[0]
    assert method == 'thread/resume'
    assert params['model'] == 'gpt-6.2-astra'
    assert params['config']['agents.default_subagent_model'] == 'gpt-6.2-sol'
    assert any(method == 'thread/inject_items' and 'spawn fresh helpers' in str(params)
               for method, params in native.calls)
    assert c.store.get(ident)['thread'] == project['thread']


def test_batch_followups_wait_for_workers_skip_resolved_and_override_one_session(c):
    import tomllib

    native = Native()
    c.rpc = lambda *args: native
    c.refresh_limits = lambda *args: None
    projects = [c.create(name, 'P', model='gpt-6.2-astra') for name in ('Open', 'Resolved')]
    for p in projects:
        p.update(state='running', account='a', session='old-'+p['id'])
        c.store.save(p)
        c.store.execute(
            'INSERT INTO session_followups(after_session,batch,project,account,helper_model,request_id) VALUES (?,?,?,?,?,?)',
            (p['session'], 'group', p['id'], 'a', 'gpt-6.2-astra', 'next-'+p['id']))
    first, second = projects
    first.update(state='paused', reason='Session deadline reached')
    c.store.save(first)
    c.scheduler.start_followups()
    assert not native.calls
    second.update(state='finished', research_status='resolved')
    c.store.save(second)
    c.store.execute("INSERT INTO threads(id,project,kind,active) VALUES ('last-worker',?,'helper',1)", (second['id'],))
    c.scheduler.start_followups()
    assert not native.calls
    c.store.execute("UPDATE threads SET active=0 WHERE id='last-worker'")
    c.scheduler.start_followups()
    launched = c.store.get(first['id'])
    assert launched['state'] == 'running'
    assert c.store.get(second['id'])['session'] == second['session']
    assert {r['status'] for r in c.store.rows('SELECT status FROM session_followups')} == {'started','skipped'}

    def roles():
        folder = c.workspace(first)/'.codex/agents'
        return [tomllib.loads((folder/(r+'.toml')).read_text())['model'] for r in ('math_helper','math_referee')]

    assert roles() == ['gpt-6.2-astra', 'gpt-6.2-sol']
    start = next(params for method, params in native.calls if method == 'thread/start')
    assert start['config']['agents.default_subagent_model'] == 'gpt-6.2-astra'
    assert start['config']['agents.max_concurrent_threads_per_session'] == 3
    assert any('gpt-6.2-astra for research helpers' in str(params) for method, params in native.calls if method == 'thread/inject_items')
    # Reconcile a lost acknowledgement, then resume the successor and start a later ordinary session.
    c.store.execute("UPDATE session_followups SET status='waiting' WHERE project=?", (first['id'],))
    c.scheduler.start_followups()
    assert c.store.get(first['id'])['session'] == launched['session']
    c.pause(first['id'])
    c.resume(first['id'],'resume-override')
    assert roles() == ['gpt-6.2-astra','gpt-6.2-sol']
    c.pause(first['id'])
    c.start(first['id'],'ordinary')
    assert roles() == ['gpt-6.2-sol','gpt-6.2-sol']


def test_restarting_resolved_project_shows_partial_until_resolved_again(c):
    from server import make_app

    class GoalRuntime(Native):
        def call(self, method, args=None):
            if method == 'thread/goal/get':
                return {'goal':{'status':'complete'}}
            return super().call(method, args)

    native = GoalRuntime()
    c.rpc = lambda *args: native
    c.refresh_limits = lambda *args: None
    project = c.create('Refine proof', 'P')
    ident = project['id']
    first_acceptance = {'hash':'original', 'reviewer':'first-referee'}
    project.update(state='finished', accepted_candidate=first_acceptance)
    (c.workspace(project)/'finalization.md').write_text('original')
    c.store.save(project)
    client = make_app(c).test_client()
    assert client.get('/api/projects/'+ident).json['research_status'] == 'resolved'
    c.start(ident, 'reopen')

    saved = c.store.get(ident)
    assert saved['state'] == 'running'
    assert saved['previous_acceptances'] == [first_acceptance]
    assert 'accepted_candidate' not in saved
    assert client.get('/api/projects/'+ident).json['research_status'] == 'partial'
    assert 'class="pflag partial"' in client.get('/').data.decode()
    page = client.get('/projects/'+ident).data.decode()
    assert 'id="verdict-text">Partial</span>' in page
    assert '>◐</span>' in page

    # The previous proof record cannot complete the reopened research.
    c.event('a','thread/goal/updated',{'threadId':saved['thread'], 'goal':{'status':'complete'}})
    assert client.get('/api/projects/'+ident).json['research_status'] == 'partial'
    saved = c.store.get(ident)
    saved['accepted_candidate'] = {'hash':'revised','reviewer':'new-referee'}
    c.store.save(saved)
    (c.workspace(project)/'finalization.md').write_text('revised')
    c.event('a','thread/goal/updated',{'threadId':saved['thread'], 'goal':{'status':'complete'}})
    assert client.get('/api/projects/'+ident).json['research_status'] == 'resolved'
