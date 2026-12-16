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
        if m=='model/list':return {'data':[{'id':model,'supportedReasoningEfforts':[{'reasoningEffort':'max'}]} for model in ['gpt-6.2-sol','gpt-6.3-astra']]}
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

def test_queue_migration_and_history_retained(c):
    queued, held, exhausted = (c.create(name, 'P') for name in ('Queued', 'Held', 'Exhausted'))
    for priority, (p, remaining, enabled) in enumerate(((queued, 2, 1), (held, 2, 0), (exhausted, 0, 1))):
        c.store.execute('INSERT INTO queue_entries VALUES (?,?,?,?,0,?)',
                        (p['id'], priority, 'gpt-6.2-sol', remaining, enabled))
    config = c.scheduler.config()
    config.pop('project_order')
    c.store.execute('UPDATE scheduler_config SET data=? WHERE id=1', (json.dumps(config),))
    queued.update(queue_run_id='run', session='s')
    c.store.execute("INSERT INTO queue_runs(id,project,account,state,created) VALUES (?,?,?,'reserved',?)",
                    ('run', queued['id'], 'a', time.time()))
    c.scheduler.count_run(queued)
    c.scheduler.count_run(queued)

    restarted = Controller(Store(c.store.root), connect=False).scheduler
    assert restarted.layout()[:2] == [queued['id'], None]
    assert len(c.store.rows('SELECT id FROM queue_runs WHERE counted=1')) == 1
    restarted.hold(queued['id'])
    assert restarted.layout()[0] is None
    assert len(c.store.rows('SELECT id FROM queue_runs WHERE counted=1')) == 1


def test_forecast_ratio_and_external_usage(c):
    now = time.time()
    limit = {'remaining':30, 'resetsAt':now+4*3600, 'observed':now, 'fresh':True}
    c.scheduler.configure(multipliers={'a':2,'b':1})
    assert c.scheduler.forecast('a', limit, [], 3, 3, now)['due']
    assert not c.scheduler.forecast('b', limit, [], 3, 3, now)['due']
    for at, remaining in [(now-3600,50),(now,30)]:
        c.store.execute('INSERT INTO allowance_observations VALUES (?,?,?,?,0)', ('a', at, remaining, limit['resetsAt']))
    assert not c.scheduler.forecast('a', limit, [], 3, 3, now)['due']
    assert c.scheduler.forecast('b', limit, [], 3, 1, now)['due']


def test_model_update_before_activation(c):
    r=Native();c.rpc=lambda *a:r;c.refresh_limits=lambda *a:None
    p=c.create('M','P',model='gpt-6.3-astra');c.start(p['id'],'one')
    methods=[x[0] for x in r.calls]
    assert methods.index('thread/settings/update')<methods.index('thread/goal/set')
    session=json.loads(c.store.rows('SELECT data FROM sessions')[0]['data']);assert session['confirmed_model']=='gpt-6.3-astra'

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

def activation_reading(c, observed, reset):
    settings = c.store.settings()
    settings['limits']['a'] = {'fresh': True, 'remaining': 100, 'observed': observed, 'resetsAt': reset}
    c.store.save_settings(settings)


@pytest.mark.parametrize('shift', [-301, 301])
def test_unexpected_reset_uses_first_post_ping_reading(c, shift):
    now = time.time()
    expected = now + 500000
    native = Native()
    c.rpc = lambda account: native
    c.scheduler.configure(activation=True)
    c.scheduler.save_activation('a', {'state':'verified', 'reset':now-104800, 'next_reset':expected})
    activation_reading(c, now, expected + 300)
    c.scheduler.activation('a', now)
    assert not native.calls
    activation_reading(c, now, expected + shift)
    c.scheduler.activation('a', now)
    assert [method for method, _ in native.calls] == ['thread/start', 'turn/start']

    # Recover the outstanding ping after a restart, while the cached reading is still old.
    other = Controller(Store(c.store.root), connect=False)
    class Completed:
        def call(self, method, args):
            assert method == 'thread/turns/list'
            return {'data':[{'status':'completed', 'completedAt':now+2}]}
    other.rpc = lambda account: Completed()
    anchor = expected + shift + 700
    other.refresh_limits = lambda account: {'fresh':True, 'observed':now+60, 'resetsAt':anchor}
    other.scheduler.activation('a', now+60)
    data = json.loads(c.store.rows('SELECT data FROM activation_checks')[0]['data'])
    assert data['next_reset'] == anchor and data['state'] == 'check_due'
    activation_reading(other, now+3700, anchor+1)
    other.scheduler.activation('a', now+3700)
    assert json.loads(c.store.rows('SELECT data FROM activation_checks')[0]['data'])['state'] == 'verified'


def test_reset_sliding_during_cooldown_is_rechecked(c):
    now = time.time()
    native = Native()
    c.rpc = lambda account: native
    c.scheduler.configure(activation=True)
    c.scheduler.save_activation('a', {'state':'check_due', 'reset':now-60, 'next_reset':now+604800,
                                      'submitted':now, 'completed':now+2, 'verify_due_at':now+3602})
    activation_reading(c, now+3500, now+604800+3500)
    c.scheduler.activation('a', now+3500)
    assert not native.calls
    activation_reading(c, now+3700, now+604800+3700)
    c.scheduler.activation('a', now+3700)
    assert [method for method, _ in native.calls] == ['thread/start', 'turn/start']


def test_normal_activation_grace_and_cooldown_after_uncertain_submission(c):
    now = time.time()
    native = Native()
    c.rpc = lambda account: native
    c.scheduler.configure(activation=True)
    c.scheduler.save_activation('a', {'state':'waiting', 'reset':now})
    activation_reading(c, now, now+604800)
    c.scheduler.activation('a', now+30)
    assert not native.calls
    c.scheduler.activation('a', now+61)
    activation_reading(c, now+700, now+604800+700)
    c.scheduler.activation('a', now+700)
    activation_reading(c, now+1800, now+604800+1800)
    c.scheduler.activation('a', now+1800)
    assert sum(method == 'turn/start' for method, _ in native.calls) == 1


def test_shared_rotation_and_global_three_project_cap(c):
    now = time.time()
    settings = c.store.settings()
    settings['limits'] = {account: {'remaining':18, 'resetsAt':now+duration*3600, 'observed':now, 'fresh':True}
                          for account,duration in [('a',1),('b',1.2)]}
    c.store.save_settings(settings)
    c.scheduler.memory_room = lambda: True
    manual = c.create('Manual', 'P')
    manual.update(state='running', account='b')
    c.store.save(manual)
    projects = [c.create(str(i), 'P')['id'] for i in range(4)]
    c.scheduler.configure(project_order=[*projects, None])
    admitted = []

    def start(ident, request_id, queue_run_id, queue_reset):
        p = c.store.get(ident)
        run = c.store.rows('SELECT * FROM queue_runs WHERE id=?', (queue_run_id,))[0]
        p.update(state='running', account=run['account'], session=request_id, queue_run_id=queue_run_id)
        c.store.save(p)
        c.scheduler.count_run(p)
        admitted.append((ident, run['account']))

    c.start = start
    c.scheduler.dispatch(now)
    assert admitted == [(projects[0], 'a'), (projects[1], 'a')]
    c.scheduler.dispatch(now)
    assert len(admitted) == 2
    # The first project becomes ready again, but the rotation moves on to the third.
    first = c.store.get(projects[0])
    first.update(state='paused', deadline=now-1)
    c.store.save(first)
    settings['limits']['a']['remaining'] = 0
    c.store.save_settings(settings)
    other = Controller(Store(c.store.root), connect=False)
    other.start = start
    other.scheduler.memory_room = lambda: True
    other.scheduler.dispatch(now)
    assert admitted[-1] == (projects[2], 'b')
    assert len(other.store.rows('SELECT id FROM queue_runs WHERE counted=1')) == 3


def test_quota_completion_settles_and_keeps_context_count(c):
    p=c.create('Quota','P');p.update(thread='lead',account='a',state='running',session='s',pending_context_session='s',lead_context_sessions=1)
    c.store.save(p);c.store.execute("INSERT INTO threads(id,project,kind) VALUES ('lead',?,'lead')",(p['id'],))
    class R:
        def call(self,*a):return {}
    c.rpc=lambda *a:R()
    c.event('a','turn/started',{'threadId':'lead','turn':{'id':'t'}})
    c.event('a','turn/completed',{'threadId':'lead','turn':{'id':'t','status':'failed','error':{'codexErrorInfo':'usageLimitExceeded'}}})
    saved=c.store.get(p['id']);assert saved['state']=='paused' and saved['lead_context_sessions']==2

def test_home_queue_saves_layout_with_csrf_and_checks_stale_edits(c):
    from server import make_app

    first = c.create('First','P')['id']
    second = c.create('Second','P')['id']
    client = make_app(c).test_client()
    assert client.get('/queue').location == '/'
    assert b'Enable queue' in client.get('/').data
    with client.session_transaction() as session:
        headers = {'X-CSRF-Token': session['csrf']}
    path = '/api/queue'
    expected = [None, first, second]
    body = {'order': [second, None, first], 'expected': expected}
    assert client.post(path,json=body).status_code == 403
    assert client.post(path,json=body,headers=headers).json['order'] == body['order']
    assert client.post(path,json=body,headers=headers).status_code == 409
    assert client.post(path,json={'enabled':False},headers=headers).json['order'] == body['order']
    assert client.get(path).json['enabled'] is False
    assert client.post('/api/projects/'+second+'/hide',json={'hidden':True},headers=headers).status_code == 200
    assert client.post('/api/projects/'+second+'/hide',json={'hidden':False},headers=headers).status_code == 200
    assert client.get(path).json['order'] == expected


def test_queued_astra_settings_are_scoped_to_the_session(c):
    import tomllib

    native = Native()
    c.rpc = lambda *args: native
    reset = time.time()+7200
    c.refresh_limits = lambda account: {'resetsAt':reset, 'fresh':True, 'remaining':12}
    p = c.create('Project', 'P', hours=1, helpers=8, account='a')
    ident = p['id']
    c.store.execute("INSERT INTO queue_runs(id,project,account,request_id,state,created) VALUES (?,?,?,?,'reserved',?)",
                    ('queue',ident,'b','queue',time.time()))
    with pytest.raises(ValueError, match='allowance changed'):
        c.start(ident, 'queue', queue_run_id='queue', queue_reset=reset-3600)
    queued = c.start(ident, 'queue', queue_run_id='queue', queue_reset=reset)
    assert queued['account'] == 'b' and queued['selected_account'] == 'a'
    assert queued['deadline'] == reset and queued['hours'] == 1 and queued['helpers'] == 8
    assert queued['model'] == 'gpt-6.2-sol'
    params = next(params for method, params in native.calls if method == 'thread/start')
    assert params['model'] == 'gpt-6.3-astra'
    assert params['config']['agents.max_concurrent_threads_per_session'] == 8

    def check_roles(expected):
        folder = c.workspace(p)/'.codex/agents'
        for filename in ('math_helper.toml','math_referee.toml'):
            assert tomllib.loads((folder/filename).read_text())['model'] == expected

    check_roles('gpt-6.3-astra')
    c.pause(ident)
    # Simulate resuming a queued session originally started before the upgrade.
    c.store.execute("UPDATE sessions SET data=replace(data,'gpt-6.3-astra','gpt-6.2-astra') WHERE id=?",
                    (queued['session'],))
    c.resume(ident, 'queued-resume')
    assert [args['model'] for method, args in native.calls if method == 'thread/settings/update'][-1] == 'gpt-6.3-astra'
    check_roles('gpt-6.3-astra')
    c.pause(ident)
    manual = c.start(ident, 'manual')
    assert manual['account'] == 'a' and manual['deadline']-manual['started'] == 3600
    check_roles('gpt-6.2-sol')


def test_model_migration_preserves_historical_records(c):
    astra = c.create('Existing Astra project', 'P')
    astra.update(model='gpt-6.2-astra', subagent_model='gpt-6.2-astra')
    c.store.save(astra)
    c.write_research_roles(c.workspace(astra), astra['subagent_model'], astra['subagent_model'])
    p=c.create('Migration','P');p.update(model='gpt-6-astra', effort='high')
    del p['subagent_model']
    c.store.save(p)
    c.store.execute('INSERT INTO queue_entries VALUES (?,0,?,2,0,1)',(p['id'],'gpt-6.1-sol'))
    historical=json.dumps({'model':'gpt-6-astra','confirmed_model':'gpt-6-astra'})
    c.store.execute('INSERT INTO sessions VALUES (?,?,?)',('old',p['id'],historical))
    role=c.workspace(p)/'.codex/agents/math_helper.toml';role.write_text('model = "gpt-6.1-sol"\n')
    c.store.upgrade_model_defaults();c.store.upgrade_model_defaults()
    upgraded = c.store.get(astra['id'])
    assert upgraded['model'] == upgraded['subagent_model'] == 'gpt-6.3-astra'
    for name in ('math_helper.toml', 'math_referee.toml'):
        assert 'gpt-6.3-astra' in (c.workspace(astra)/'.codex/agents'/name).read_text()
    saved = c.store.get(p['id'])
    assert (saved['model'], saved['effort'], saved['subagent_model']) == ('gpt-6.3-astra', 'max', 'gpt-6.2-sol')
    assert c.store.rows('SELECT model FROM queue_entries')[0]['model']=='gpt-6.2-sol'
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
    project = c.create('Astra lead', 'P', model='gpt-6.3-astra')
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
    assert start['model'] == 'gpt-6.3-astra'
    assert start['config']['agents.default_subagent_model'] == 'gpt-6.2-sol'
    check_roles()

    c.pause(ident)
    project = c.store.get(ident)
    # Recreate the saved configuration from a session that inherited the lead model.
    session_id = project['session']
    record = json.loads(c.store.rows('SELECT data FROM sessions WHERE id=?',(session_id,))[0]['data'])
    record['subagent_model'] = 'gpt-6.3-astra'
    c.store.execute('UPDATE sessions SET data=? WHERE id=?',(json.dumps(record), session_id))
    for role in roles.glob('*.toml'):
        role.write_text(role.read_text().replace('gpt-6.2-sol', 'gpt-6.3-astra'))

    native.calls.clear()
    c.resume(ident, 'astra-resume')
    check_roles()
    method, params = native.calls[0]
    assert method == 'thread/resume'
    assert params['model'] == 'gpt-6.3-astra'
    assert params['config']['agents.default_subagent_model'] == 'gpt-6.2-sol'
    assert any(method == 'thread/inject_items' and 'spawn fresh helpers' in str(params)
               for method, params in native.calls)
    assert c.store.get(ident)['thread'] == project['thread']


def test_project_subagent_choice_on_create_and_paused_settings(c):
    import tomllib
    from server import make_app

    native = Native()
    c.rpc = lambda *args: native
    c.refresh_limits = lambda *args: None
    client = make_app(c).test_client()
    form = client.get('/new').text
    assert 'name="subagent_model"' in form and 'name="effort"' not in form
    with client.session_transaction() as session:
        csrf = {'X-CSRF-Token': session['csrf']}
    sol, astra = 'gpt-6.2-sol', 'gpt-6.3-astra'
    form = {'title':'Independent choices', 'model':sol, 'subagent_model':astra, 'effort':'low'}
    assert client.post('/projects', data=form, headers=csrf).status_code == 302
    p = c.store.projects()[0]
    url = '/projects/'+p['id']
    page = client.get(url).text
    assert 'id="subagent_model"' in page and 'id="effort"' not in page
    assert p['effort'] == 'max' and p['subagent_model'] == astra

    def check_models(lead, subagent):
        runtime = next(args for method,args in native.calls if 'config' in (args or {}))
        assert runtime['model'] == lead and runtime['config']['model_reasoning_effort'] == 'max'
        assert runtime['config']['agents.default_subagent_model'] == subagent
        for role in ('math_helper', 'math_referee'):
            config = tomllib.loads((c.workspace(p)/'.codex/agents'/(role+'.toml')).read_text())
            assert config['model'] == subagent and config['model_reasoning_effort'] == 'max'

    c.start(p['id'], 'start')
    check_models(sol, astra)
    c.pause(p['id'])
    settings = {'model':astra, 'subagent_model':sol, 'hours':5, 'helpers':3}
    assert client.post('/api'+url+'/settings', json=dict(settings,subagent_model='unknown'), headers=csrf).status_code == 400
    assert client.post('/api'+url+'/settings', json=settings, headers=csrf).status_code == 200
    native.calls.clear()
    c.resume(p['id'], 'resume')
    check_models(astra, sol)
    assert any(method == 'thread/inject_items' and 'spawn fresh helpers' in str(args)
               for method,args in native.calls)


def test_helper_limit_takes_effect_on_start_and_resume(c):
    from server import make_app

    class ReloadableNative(Native):
        status = 'idle'

        def call(self, method, params=None):
            result = super().call(method, params)
            if method == 'thread/read':
                return {'thread': {'status': {'type': self.status}}}
            if method == 'thread/unsubscribe':
                self.status = 'notLoaded'
            if method == 'thread/goal/get':
                return {'goal': {'objective': 'Keep the original target. Use up to three helpers when useful.'}}
            return result

    native = ReloadableNative()
    c.rpc = lambda *args: native
    c.refresh_limits = lambda *args: None
    client = make_app(c).test_client()
    assert 'name="helpers" type="number" value="3" min="0" max="20"' in client.get('/new').text
    with client.session_transaction() as session:
        csrf = {'X-CSRF-Token': session['csrf']}
    for helpers in ('21', '-1', '2.5'):
        assert client.post('/projects', data={'helpers':helpers}, headers=csrf).status_code == 400
    assert client.post('/projects', data={'helpers':'7'}, headers=csrf).status_code == 302
    project = c.store.projects()[0]
    c.start(project['id'], 'start')
    start = next(args for method,args in native.calls if method == 'thread/start')
    assert start['config']['agents.max_concurrent_threads_per_session'] == 7
    c.pause(project['id'])
    settings = {'model':project['model'], 'hours':5, 'helpers':'20'}
    url = '/api/projects/'+project['id']+'/settings'
    assert client.post(url, json=dict(settings,helpers='21'), headers=csrf).status_code == 400
    assert client.post(url, json=settings, headers=csrf).status_code == 200
    native.calls.clear()
    c.resume(project['id'], 'resume')
    methods = [method for method,args in native.calls]
    assert methods.index('thread/unsubscribe') < methods.index('thread/resume')
    resume = next(args for method,args in native.calls if method == 'thread/resume')
    assert resume['config']['agents.max_concurrent_threads_per_session'] == 20
    assert any(method == 'thread/inject_items' and '20 concurrent helper threads' in str(args)
               for method,args in native.calls)
    assert native.calls[-1][1]['objective'] == 'Keep the original target. Use helpers within the session limit when useful.'


def test_batch_followups_wait_for_workers_skip_resolved_and_override_one_session(c):
    import tomllib

    native = Native()
    c.rpc = lambda *args: native
    c.refresh_limits = lambda *args: None
    projects = [c.create(name, 'P', model='gpt-6.3-astra') for name in ('Open', 'Resolved')]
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

    assert roles() == ['gpt-6.3-astra', 'gpt-6.2-sol']
    start = next(params for method, params in native.calls if method == 'thread/start')
    assert start['config']['agents.default_subagent_model'] == 'gpt-6.3-astra'
    assert start['config']['agents.max_concurrent_threads_per_session'] == 3
    assert any('gpt-6.3-astra for research helpers' in str(params) for method, params in native.calls if method == 'thread/inject_items')
    # Reconcile a lost acknowledgement, then resume the successor and start a later ordinary session.
    c.store.execute("UPDATE session_followups SET status='waiting' WHERE project=?", (first['id'],))
    c.scheduler.start_followups()
    assert c.store.get(first['id'])['session'] == launched['session']
    c.pause(first['id'])
    c.resume(first['id'],'resume-override')
    assert roles() == ['gpt-6.3-astra','gpt-6.2-sol']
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
