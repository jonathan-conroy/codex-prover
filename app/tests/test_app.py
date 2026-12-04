import json
import io
from pathlib import Path
import shutil
import sys
import time

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from core import Controller, Store, checked, snapshot
from server import make_app, rendered, manuscript_abstract
from ui import allowance_change, session_control, work_time


@pytest.fixture
def c(tmp_path):
    # Fixtures use synthetic account records, never a real Codex login.
    store=Store(tmp_path)
    store.save_settings({'account':'a','accounts':{'a':{'label':'Test A'},'b':{'label':'Test B'}},'limits':{}})
    return Controller(store,connect=False)


def test_pause_preserves_active_work_and_late_events(c):
    p=c.create('Test','Prove a lemma')
    p.update(state='running',account='a',thread='lead',deadline=time.time()+100)
    c.store.save(p)
    c.store.execute("INSERT INTO threads(id,project,kind,active,started) VALUES (?,?,?,1,?)",('lead',p['id'],'lead',time.time()))
    calls=[]
    class Fake:
        def call(self,m,args):calls.append((m,args));return {}
    c.rpc=lambda *args:Fake()
    c.pause(p['id'])
    assert c.store.get(p['id'])['state']=='finishing'
    assert calls==[('thread/goal/set',{'threadId':'lead','status':'paused','origin':'automatic'})]
    c.event('a','thread/goal/updated',{'threadId':'lead','goal':{'status':'active'}})
    assert c.store.get(p['id'])['state']=='finishing'
    c.event('a','turn/completed',{'threadId':'lead','turn':{'status':'completed'}})
    assert c.store.get(p['id'])['state']=='paused'


def test_guidance_on_paused_project_never_starts(c):
    p=c.create('Test','Prove a lemma')
    p['state']='paused';c.store.save(p)
    c.rpc=lambda *args:pytest.fail('Must not activate paused work')
    c.guide(p['id'],'Focus on the main theorem.\nKeep the hypotheses.')
    rows=c.store.rows('SELECT * FROM guidance')
    assert rows[0]['text']=='Focus on the main theorem.\nKeep the hypotheses.'
    assert rows[0]['state']=='pending'


@pytest.mark.parametrize('active',[True,False])
def test_send_guidance_now_steers_or_injects_without_duplicate(c,active):
    p=c.create('Immediate guidance','P');gid=c.guide(p['id'],'Exact user guidance.\nSecond line.',files=['attachments/notes.md'])
    p.update(state='finishing' if active else 'paused',account='a',thread='lead',
             threads={'a':'lead'},guidance_hold=active,deadline=time.time()+100)
    c.store.save(p);calls=[]
    class Fake:
        def call(self,method,args=None):
            calls.append((method,args))
            if method=='thread/loaded/list':return {'data':['lead']}
            if method=='thread/turns/list':return {'data':[{'id':'turn','status':'inProgress' if active else 'completed'}]}
            assert method in ('turn/steer','thread/inject_items','thread/goal/set')
            return {}
    c.rpc=lambda *args:Fake()
    client=make_app(c).test_client();client.get('/projects/'+p['id'])
    with client.session_transaction() as session:csrf=session['csrf']
    url='/api/projects/'+p['id']+'/guidance_send_now'
    assert client.post(url,json={'id':gid}).status_code==403
    assert client.post(url,json={'id':gid},headers={'X-CSRF-Token':csrf}).status_code==200
    method,args=next((m,a) for m,a in calls if m in ('turn/steer','thread/inject_items'))
    if active:
        assert method=='turn/steer' and args['expectedTurnId']=='turn' and args['clientUserMessageId']==gid
        text=args['input'][0]['text']
        assert c.store.get(p['id'])['state']=='running'
    else:
        assert method=='thread/inject_items'
        text=args['items'][0]['content'][0]['text']
        assert c.store.get(p['id'])['state']=='paused'
        assert all(m!='thread/goal/set' for m,a in calls)
    assert 'Exact user guidance.\nSecond line.' in text and 'attachments/notes.md' in text
    assert c.store.rows('SELECT state FROM guidance WHERE id=?',(gid,))[0]['state']=='delivered'
    count=len(calls)
    assert client.post(url,json={'id':gid},headers={'X-CSRF-Token':csrf}).status_code==200
    assert len(calls)==count


@pytest.mark.parametrize('rejected',[True,False])
def test_send_guidance_now_handles_rejected_and_uncertain_delivery(c,rejected):
    from protocol import RPCRejected
    p=c.create('Delivery failure','P');gid=c.guide(p['id'],'Guidance')
    p.update(state='running',account='a',threads={'a':'lead'},thread='lead');c.store.save(p)
    class Fake:
        def call(self,method,args=None):
            if method=='thread/loaded/list':return {'data':['lead']}
            if method=='thread/turns/list':return {'data':[{'id':'turn','status':'inProgress'}]}
            assert method=='turn/steer'
            raise (RPCRejected('Turn changed') if rejected else RuntimeError('Disconnected'))
    c.rpc=lambda *args:Fake()
    with pytest.raises(RuntimeError):c.send_guidance_now(p['id'],gid)
    assert c.store.rows('SELECT state FROM guidance WHERE id=?',(gid,))[0]['state']==('pending' if rejected else 'uncertain')
    assert not c.store.rows('SELECT * FROM guidance_delivery')


def test_send_guidance_now_does_not_load_an_unloaded_lead(c):
    p=c.create('Unloaded','P');gid=c.guide(p['id'],'Guidance')
    p.update(state='error',account='a',threads={'a':'lead'},thread='lead');c.store.save(p)
    class Fake:
        def call(self,method,args=None):
            assert method=='thread/loaded/list'
            return {'data':[]}
    c.rpc=lambda *args:Fake()
    with pytest.raises(ValueError,match='not loaded'):c.send_guidance_now(p['id'],gid)
    assert c.store.rows('SELECT state FROM guidance WHERE id=?',(gid,))[0]['state']=='pending'


def test_closed_rpc_socket_reports_disconnect_without_throwing():
    import queue,websocket
    from protocol import RPC
    rpc=RPC.__new__(RPC);rpc.alive=True;rpc.pending={};rpc.events=queue.Queue()
    class Closed:
        def recv(self):raise websocket.WebSocketConnectionClosedException('closed')
    rpc.ws=Closed();rpc.read()
    event=rpc.events.get_nowait()
    assert not rpc.alive and event['method']=='connection/lost'
    assert event['params']['disconnectedAt']>0


def test_recovery_preserves_guidance_hold_during_existing_session(c):
    p=c.create('Guidance recovery','P')
    p.update(state='finishing',account='a',thread='lead',threads={'a':'lead'},guidance_hold=True,deadline=time.time()+100)
    c.store.save(p)
    c.store.execute('INSERT INTO threads(id,project,kind,active) VALUES (?,?,?,1)',('lead',p['id'],'lead'))
    class Fake:
        def call(self,method,args=None):
            if method=='thread/loaded/list':return {'data':['lead']}
            if method=='thread/turns/list':return {'data':[{'id':'turn','status':'inProgress'}]}
            assert method in ('thread/resume','thread/goal/set')
            if method=='thread/goal/set':assert args['status']=='paused'
            return {}
    c.rpc=lambda *args:Fake();c.recover()
    assert c.store.get(p['id'])['guidance_hold'] is True


def test_stale_paused_notification_does_not_undo_resume(c):
    p=c.create('T','P');p.update(state='running',account='a',thread='lead');c.store.save(p)
    c.store.execute('INSERT INTO threads(id,project,kind) VALUES (?,?,?)',('lead',p['id'],'lead'))
    class Fake:
        def call(self,*args):return {'goal':{'status':'active'}}
    c.rpc=lambda *args:Fake()
    c.event('a','thread/goal/updated',{'threadId':'lead','goal':{'status':'paused'}})
    assert c.store.get(p['id'])['state']=='running'


def test_runtime_crash_closes_work_once_and_never_resumes(c):
    p=c.create('Crash','P')
    p.update(state='finishing',account='a',threads={'a':'lead'},thread='lead',
             session='session',started=1,deadline=50,
             ram={'at':100,'seconds':90,'weighted':9000,'peak':2500,'last':100})
    c.store.save(p)
    c.store.execute('INSERT INTO sessions VALUES (?,?,?)',('session',p['id'],json.dumps({'started':1})))
    for tid,kind in [('lead','lead'),('helper','helper'),('chat','discussion')]:
        c.store.execute('INSERT INTO threads(id,project,kind,active,started,turn_id) VALUES (?,?,?,1,10,?)',
            (tid,p['id'],kind,tid+'-turn'))
        c.store.record_work(tid,p['id'],kind,{'id':tid+'-turn','startedAt':10,'status':'inProgress'})
    class Fake:
        def call(self,method,args=None):
            assert method=='thread/loaded/list'  # Never start/resume a dead thread.
            return {'data':[]}
    c.rpc=lambda *args:Fake()
    c.event('a','connection/lost',{'disconnectedAt':20})
    assert c.disconnected['a']==20
    c.reconcile_connection('a',20)
    c.reconcile_connection('a',20)
    saved=c.store.get(p['id'])
    assert saved['state']=='error' and saved['interrupted'] and saved['ended']==20
    assert saved['ram']['invalid_average'] and saved['ram']['seconds']==0
    assert saved['ram']['peak']==2500
    rows=c.store.rows("SELECT * FROM threads WHERE kind!='discussion'")
    assert all(not t['active'] and t['seconds']==10 for t in rows)
    assert c.store.rows("SELECT active FROM threads WHERE id='chat'")[0]['active']==1
    session=json.loads(c.store.rows('SELECT data FROM sessions')[0]['data'])
    assert session['ended']==20 and session['events'][0]['kind']=='interrupted'
    # Reading native history after a later manual resume cannot count the
    # crashed interval as running throughout the downtime.
    c.store.record_work('lead',p['id'],'lead',{'id':'lead-turn','startedAt':10,
        'completedAt':200,'status':'interrupted'})
    assert c.store.rows("SELECT ended FROM work_intervals WHERE thread='lead'")[0]['ended']==20


def test_transient_disconnect_reattaches_to_loaded_work(c):
    p=c.create('Reconnect','P')
    p.update(state='running',account='a',threads={'a':'lead'},thread='lead',deadline=100)
    c.store.save(p)
    c.store.execute('INSERT INTO threads(id,project,kind,active,started,turn_id) VALUES (?,?,?,1,10,?)',
                    ('lead',p['id'],'lead','turn'))
    calls=[]
    class Fake:
        def call(self,method,args=None):
            calls.append(method)
            if method=='thread/loaded/list':return {'data':['lead']}
            if method=='thread/turns/list':return {'data':[{'id':'turn','startedAt':10,'status':'inProgress'}]}
            assert method=='thread/resume'
            return {}
    c.rpc=lambda *args:Fake()
    c.reconcile_connection('a',20)
    assert c.store.get(p['id'])['state']=='running'
    assert c.store.rows("SELECT active FROM threads WHERE id='lead'")[0]['active']==1
    assert 'thread/goal/set' not in calls
    p=c.store.get(p['id']);p['started']=30;c.store.save(p)
    class Empty:
        def call(self,method,args=None):
            assert method=='thread/loaded/list'
            return {'data':[]}
    c.rpc=lambda *args:Empty()
    c.reconcile_connection('a',20)
    assert c.store.get(p['id'])['state']=='running'  # Delayed old disconnect.


def test_pdf_failure_retains_last_success_without_stopping_project(c):
    p=c.create('T','P');c.preview(p)
    pdf=c.store.root/'projects'/p['id']/'previews/latest.pdf'
    previous=pdf.read_bytes()
    (c.workspace(p)/'manuscript/manuscript.tex').write_text('\\documentclass{article}\\begin{document}\\undefinedcommand\\end{document}')
    c.preview(c.store.get(p['id']))
    saved=c.store.get(p['id'])
    assert saved['state']=='draft' and not saved['preview']['ok']
    assert pdf.read_bytes()==previous


def test_manuscript_label_navigation_stays_paired_with_successful_pdf(c):
    p=c.create('Reference check','P')
    tex=c.workspace(p)/'manuscript/manuscript.tex'
    tex.write_text(r'\documentclass{article}\usepackage{hyperref}\begin{document}'
                   r'\section{A {nested} title}\label{sec:test}Text.\end{document}')
    c.preview(p)
    client=make_app(c).test_client()
    url=f'/projects/{p["id"]}/manuscript-reference?label=sec:test'
    ref=client.get(url)
    assert ref.status_code==200
    assert ref.json['destination']=='section.1' and ref.json['page']=='1'
    assert client.get(url.replace('sec:test','missing')).status_code==404
    tex.write_text(r'\documentclass{article}\begin{document}\badcommand\end{document}')
    c.preview(c.store.get(p['id']))
    assert client.get(url).json['destination']=='section.1'


def test_snapshots_reuse_exclude_instructions_and_block_escapes(c,tmp_path):
    p=c.create('Test','Exact conjecture')
    w=c.workspace(p)
    (w/'experiments').mkdir();(w/'experiments/large.json').write_text('[1,2]')
    bundle=snapshot(w,tmp_path/'snapshots')
    assert not (bundle/'AGENTS.md').exists()
    assert not (bundle/'experiments/large.json').exists()
    assert snapshot(w,tmp_path/'snapshots')==bundle
    with pytest.raises(ValueError):checked(w,'../private')
    (w/'escape').symlink_to('/etc/passwd')
    with pytest.raises(ValueError):checked(w,'escape')
    assert (snapshot(w,tmp_path/'snapshots',include=['experiments/large.json'])/'experiments/large.json').exists()


def test_browser_draft_csrf_and_math(c):
    app=make_app(c);client=app.test_client()
    assert client.post('/projects',data={'title':'T','problem':'P'}).status_code==403
    assert client.get('/').status_code==200
    with client.session_transaction() as s:token=s['csrf']
    assert client.post('/projects',data={'title':'T','problem':'P'}).status_code==403
    response=client.post('/projects',data={'csrf':token,'title':'T','problem':'P'})
    assert response.status_code==302
    assert c.store.projects()[0]['state']=='draft'
    assert client.get(response.location).status_code==200
    html=str(rendered(r'**Proof**: \(x^2\) <script>alert(1)</script>'))
    assert '<strong>Proof</strong>' in html and r'\(x^2\)' in html
    assert '<script>' not in html


def test_database_connections_do_not_accumulate(c):
    import os
    descriptors=len(os.listdir('/proc/self/fd'))
    for _ in range(150):c.store.projects()
    assert len(os.listdir('/proc/self/fd'))<=descriptors+2


def test_duplicate_start_never_reactivates(c):
    p=c.create('Test','P');p.update(state='running',last_start='same');c.store.save(p)
    c.rpc=lambda *args:pytest.fail('Duplicate start must not call runtime')
    assert c.start(p['id'],'same')['state']=='running'


def test_discussion_read_tool_rejects_other_files(c,tmp_path):
    p=c.create('Test','P');view=snapshot(c.workspace(p),tmp_path/'views')
    p['discussion_views']={'chat':str(view)};c.store.save(p)
    c.store.execute('INSERT INTO threads(id,project,kind) VALUES (?,?,?)',('chat',p['id'],'discussion'))
    assert c.read_tool({'threadId':'chat','tool':'read_snapshot_file','arguments':{'path':'problem.md'}})['contentItems'][0]['text']=='P'
    with pytest.raises(ValueError):c.read_tool({'threadId':'chat','tool':'read_snapshot_file','arguments':{'path':'/etc/passwd'}})


def test_allowance_delta_handles_resets_and_missing_observations():
    start={'remaining':80,'observed':10,'resetsAt':1000}
    end={'remaining':77,'observed':20,'resetsAt':1000}
    assert allowance_change(start,end)['value']==3
    assert allowance_change(start,dict(end,resetsAt=2000))['value'] is None
    assert allowance_change(start,dict(end,remaining=90))['value'] is None
    assert allowance_change(start,None)['value'] is None


def test_api_does_not_load_lead_history_and_shows_measured_session(c):
    p=c.create('T','P');p.update(session='session',state='finished',started=10,ended=30,
                                goal={'tokensUsed':1234})
    c.store.save(p)
    c.sample_resources(p,now=0,memory=100)
    c.sample_resources(p,now=10,memory=200)
    c.sample_resources(p,now=20,memory=300)
    for n in range(101):
        c.store.execute('INSERT INTO messages VALUES (?,?,?,?,?,?)',(f'lead-{n}',p['id'],'lead','assistant','large lead update',n+1))
    c.store.execute('INSERT INTO messages VALUES (?,?,?,?,?,?)',('chat',p['id'],'discussion','assistant','Saved discussion',0))
    c.store.execute('INSERT INTO sessions VALUES (?,?,?)',('session',p['id'],json.dumps({
        'allowance_start':{'remaining':80,'observed':10,'resetsAt':1000},
        'allowance_end':{'remaining':77,'observed':30,'resetsAt':1000}})))
    app=make_app(c);client=app.test_client()
    d=client.get('/api/projects/'+p['id']).json
    assert [m['id'] for m in d['messages']]==['chat']
    assert 'usage_change' not in d['metrics']
    assert d['metrics']['goal_tokens']==1234
    assert 'average_ram_mib' not in d['metrics']
    assert 'peak_ram_mib' not in d['metrics']
    assert 'threads' not in d


def test_dropdowns_and_account_labels(c):
    settings=c.store.settings();settings['accounts']={'a':{'label':'math@example.com'},'b':{'label':'other@example.com'}}
    c.store.save_settings(settings)
    client=make_app(c).test_client()
    html=client.get('/').text
    assert 'math@example.com' in html and 'other@example.com' in html
    assert '<select name="model">' in client.get('/new').text
    assert 'Research notebook' not in html and 'native Codex goals' not in html
    with pytest.raises(ValueError):c.create('T','P',model='unsupported')


def test_session_control_and_resume_keep_original_deadline(c):
    p=c.create('T','P');deadline=time.time()+300
    p.update(state='paused',account='a',session='session',thread='lead',deadline=deadline,ended=time.time()-10)
    c.store.save(p)
    assert session_control(p,'a',time.time())['label']=='Resume'
    assert session_control(p,'a',deadline+1)['label']=='Start session'
    assert session_control(p,'b',time.time())['label']=='Start session'
    assert session_control(dict(p,state='running'),'a',time.time())['label']=='Pause'
    assert session_control(dict(p,state='finishing'),'a',time.time())['disabled']
    calls=[]
    class Fake:
        def call(self,method,args):
            calls.append((method,args))
            return {'goal':{'objective':'Test goal'}} if method == 'thread/goal/get' else {}
    c.rpc=lambda *args:Fake()
    c.refresh_limits=lambda *args:None
    c.resume(p['id'],'resume-once')
    saved=c.store.get(p['id'])
    assert saved['deadline']==deadline and saved['session']=='session'
    assert saved['state']=='running' and saved['paused_seconds']>=10
    assert calls[-1]==('thread/goal/set',{'threadId':'lead','status':'active','origin':'user'})
    assert all(method!='thread/inject_items' for method,args in calls)
    count=len(calls);c.resume(p['id'],'resume-once');assert len(calls)==count


def test_work_time_counts_overlap_and_excludes_pauses_discussion():
    spans=[{'thread':'helper-a','kind':'helper','started':0,'ended':3600},
           {'thread':'helper-b','kind':'helper','started':0,'ended':3600},
           {'thread':'chat','kind':'discussion','started':0,'ended':7200}]
    assert work_time(spans,set(),7200)=={'research_seconds':3600,'agent_seconds':7200}
    spans.append({'thread':'lead','kind':'lead','started':7200,'ended':None})
    assert work_time(spans,{'lead'},9000)=={'research_seconds':5400,'agent_seconds':9000}
    assert work_time(spans,set(),9000)=={'research_seconds':3600,'agent_seconds':7200}


def test_work_intervals_survive_replayed_events(c):
    p=c.create('T','P')
    turn={'id':'turn','status':'completed','startedAt':10,'completedAt':20,'durationMs':10000}
    for _ in range(2):c.store.record_work('lead',p['id'],'lead',turn)
    c.store.record_work('chat',p['id'],'discussion',turn)
    rows=c.store.rows('SELECT * FROM work_intervals')
    assert len(rows)==1
    assert work_time(rows,set(),30)=={'research_seconds':10,'agent_seconds':10}


def test_dashboard_status_uses_manuscript_abstract(c):
    p=c.create('Abstract check','P')
    manuscript=c.workspace(p)/'manuscript/manuscript.tex'
    manuscript.write_text(r"\begin{abstract}A proved result with $x^2$.\end{abstract}")
    (c.workspace(p)/'STATUS.md').write_text('Old machine status should not appear')
    client=make_app(c).test_client()
    data=client.get('/api/projects/'+p['id']).json
    assert 'A proved result' in data['status_html']
    assert r'\(x^2\)' in data['status_html']
    assert 'Old machine status' not in data['status_html']
    assert 'Abstract</h2>' in client.get('/projects/'+p['id']).text
    manuscript.write_text(r"\begin{document}No abstract\end{document}")
    assert 'No progress update was found.' in client.get('/api/projects/'+p['id']).json['status_html']
    assert manuscript_abstract(r'\begin{abstract}\end{abstract}')=='No progress update was found.'


def test_redesign_project_account_guidance_files_and_hide(c):
    client=make_app(c).test_client()
    client.get('/new')
    with client.session_transaction() as state:csrf=state['csrf']
    p=c.create('New research','A problem',account='b')
    assert p['selected_account']=='b'
    reply=client.post('/api/projects/'+p['id']+'/guidance',data={'text':'Try a direct proof',
        'files':(io.BytesIO(b'notes'),'notes.md')},headers={'X-CSRF-Token':csrf})
    assert reply.status_code==200
    guidance=client.get('/api/projects/'+p['id']).json['guidance'][0]
    assert guidance['files'] and (c.workspace(p)/guidance['files'][0]).read_bytes()==b'notes'
    assert client.post('/api/projects/'+p['id']+'/guidance_edit',json={'id':guidance['id'],'text':'Try induction'},headers={'X-CSRF-Token':csrf}).status_code==200
    assert client.post('/api/projects/'+p['id']+'/guidance_withdraw',json={'id':guidance['id']},headers={'X-CSRF-Token':csrf}).status_code==200
    assert client.post('/api/projects/'+p['id']+'/hide',json={'hidden':True},headers={'X-CSRF-Token':csrf}).status_code==200
    assert 'Hidden <span class="count">1</span>' in client.get('/').text


def test_device_signin_and_account_name(c):
    class Fake:
        def call(self,method,args=None):
            if method=='account/login/start':return {'loginId':'attempt','verificationUrl':'https://auth.openai.com/codex/device','userCode':'ABCD-1234'}
            if method=='account/read':return {'account':{'email':'new@example.com'}}
            if method=='account/rateLimits/read':return {'rateLimits':{}}
            raise AssertionError(method)
    c.rpc=lambda *args:Fake()
    client=make_app(c).test_client();client.get('/')
    with client.session_transaction() as state:csrf=state['csrf']
    headers={'X-CSRF-Token':csrf}
    start=client.post('/api/accounts/login/start',json={'name':'New account'},headers=headers).json
    assert start['key']=='c' and start['userCode']=='ABCD-1234'
    assert client.get('/api/accounts/login/status/c').json['email']=='new@example.com'
    assert client.post('/api/accounts/login/finish/c',json={},headers=headers).status_code==200
    assert c.store.settings()['accounts']['c']=={'label':'New account','email':'new@example.com'}
    assert client.post('/api/accounts/c/rename',json={'name':'Other name'},headers=headers).status_code==200
    assert c.store.settings()['accounts']['c']['label']=='Other name'


def test_no_local_allowance_threshold_and_legacy_reserve_removed(c):
    settings=c.store.settings()
    settings['reserve']={'a':10,'b':10}
    settings['limits']={'a':{'remaining':0,'ordinaryUsageAllowed':True}}
    c.store.save_settings(settings)
    Store(c.store.root)  # Existing databases discard the old reserve field.
    assert 'reserve' not in c.store.settings()
    c.ensure_usage_allowed('a')
    settings=c.store.settings()
    settings['limits']['a']['ordinaryUsageAllowed']=False
    c.store.save_settings(settings)
    with pytest.raises(ValueError,match='usage is currently limited'):
        c.ensure_usage_allowed('a')
    client=make_app(c).test_client()
    assert 'reserve' not in client.get('/').text.lower()
    with client.session_transaction() as state:csrf=state['csrf']
    response=client.post('/settings',data={'account':'b','csrf':csrf})
    assert response.status_code==302
    assert c.store.settings()['account']=='b'


def test_project_account_switch_records_a_single_timeline_event(c):
    p=c.create('Switch check','P',account='a')
    client=make_app(c).test_client()
    client.get('/projects/'+p['id'])
    with client.session_transaction() as state:csrf=state['csrf']
    data={'account':'b','model':p['model'],'effort':p['effort'],
          'hours':p['hours'],'helpers':p['helpers']}
    url='/api/projects/'+p['id']+'/settings'
    headers={'X-CSRF-Token':csrf}
    assert client.post(url,json=data,headers=headers).status_code==200
    assert client.post(url,json=data,headers=headers).status_code==200
    changes=client.get('/api/projects/'+p['id']).json['project']['account_switches']
    assert len(changes)==1
    assert changes[0]['from']=='a' and changes[0]['to']=='b'


def test_discussion_uses_astra_extra_high_on_new_and_resumed_threads(c):
    p=c.create('Discussion effort','P')
    calls=[]
    class Fake:
        def call(self,method,args=None):
            calls.append((method,args))
            if method=='thread/start':return {'thread':{'id':'discussion-thread'}}
            if method=='turn/start':return {'turn':{'id':'turn'}}
            return {}
    c.refresh_limits=lambda account:None
    c.rpc=lambda account,discussion=False:Fake()
    c.discuss(p['id'],'First question','first-request')
    c.store.execute("UPDATE threads SET model='gpt-6.2-sol' WHERE id='discussion-thread'")
    c.discuss(p['id'],'Second question','second-request')
    assert c.store.rows("SELECT model FROM threads WHERE id='discussion-thread'")[0]['model']=='gpt-6.2-astra'
    for method,args in calls:
        if method in ('thread/start','thread/resume'):
            assert args['model']=='gpt-6.2-astra'
            assert args['config']['model_reasoning_effort']=='xhigh'
            assert args['config']['features.shell_tool'] is True
            assert args['sandbox']=='workspace-write'
            assert args['cwd'].endswith('/discussion-work')
        if method=='turn/start':
            assert args['threadId']=='discussion-thread'
            assert args['model']=='gpt-6.2-astra'
            assert args['collaborationMode']['settings']=={'model':'gpt-6.2-astra','reasoning_effort':'xhigh'}
            assert args['effort']=='xhigh'
            assert args['cwd'].endswith('/discussion-work')
    assert sum(method=='thread/start' for method,_ in calls)==1
    assert sum(method=='thread/resume' for method,_ in calls)==1
    assert 'Discussion file access update' not in calls[1][1]['input'][0]['text']


def test_existing_discussion_thread_receives_file_workspace_notice_once(c):
    p=c.create('Existing discussion','P')
    p['threads']['a-discussion']='legacy-chat';c.store.save(p)
    c.store.execute('INSERT INTO threads(id,project,kind) VALUES (?,?,?)',('legacy-chat',p['id'],'discussion'))
    calls=[]
    class Fake:
        def call(self,method,args=None):
            calls.append((method,args))
            return {'turn':{'id':'turn'}} if method=='turn/start' else {}
    c.refresh_limits=lambda account:None
    c.rpc=lambda account,discussion=False:Fake()
    c.discuss(p['id'],'First question','first-request')
    c.discuss(p['id'],'Second question','second-request')
    turns=[args for method,args in calls if method=='turn/start']
    assert 'Discussion file access update' in turns[0]['input'][0]['text']
    assert 'Discussion file access update' not in turns[1]['input'][0]['text']
    assert c.store.get(p['id'])['threads']['a-discussion']=='legacy-chat'


def test_discussion_exports_and_frozen_snapshot_download(c):
    import zipfile
    p=c.create('Files','Original problem')
    project_root=c.store.root/'projects'/p['id']
    snap=snapshot(c.workspace(p),project_root/'discussion')
    (c.workspace(p)/'problem.md').write_text('Changed problem')
    exports=project_root/'discussion-work/exports';exports.mkdir(parents=True)
    (exports/'notes.md').write_text('Discussion notes')
    with zipfile.ZipFile(exports/'proof.zip','w') as archive:
        archive.write(snap/'problem.md','problem.md')
    (exports/'outside').symlink_to(c.workspace(p)/'problem.md')
    c.store.execute('INSERT INTO messages VALUES (?,?,?,?,?,?)',
        ('m',p['id'],'discussion','assistant',
         f'[Notes](exports/notes.md) [Source](snapshot/{snap.name}/problem.md)',time.time()))
    client=make_app(c).test_client()
    status=client.get('/api/projects/'+p['id']).json
    html=status['messages'][0]['html']
    assert f'/projects/{p["id"]}/discussion/export/notes.md' in html
    assert f'/projects/{p["id"]}/discussion/snapshot/{snap.name}/problem.md' in html
    assert client.get(f'/projects/{p["id"]}/discussion/export/notes.md').data==b'Discussion notes'
    with zipfile.ZipFile(io.BytesIO(client.get(f'/projects/{p["id"]}/discussion/export/proof.zip').data)) as archive:
        assert archive.read('problem.md')==b'Original problem'
    assert client.get(f'/projects/{p["id"]}/discussion/snapshot/{snap.name}/problem.md').data==b'Original problem'
    assert client.get(f'/projects/{p["id"]}/discussion/export/outside').status_code==404
    assert client.get(f'/projects/{p["id"]}/discussion/snapshot/not-a-hash/problem.md').status_code==404


def test_manuscript_zip_contains_only_compilable_source_and_preview_tracks_inputs(c):
    import io,zipfile
    p=c.create('T','User problem')
    w=c.workspace(p)
    proofs=w/'manuscript/proofs';proofs.mkdir()
    (w/'manuscript/manuscript.tex').write_text(
        r'\documentclass{article}\begin{document}\input{proofs/lemma.tex}\end{document}')
    (proofs/'lemma.tex').write_text('A useful lemma.')
    c.preview(p)
    preview=c.store.root/'projects'/p['id']/'previews/latest.pdf'
    assert preview.exists()
    response=make_app(c).test_client().get('/projects/'+p['id']+'/manuscript.zip')
    assert response.status_code==200
    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        assert sorted(archive.namelist())==['manuscript/manuscript.tex','manuscript/proofs/lemma.tex']
        assert b'A useful lemma.' in archive.read('manuscript/proofs/lemma.tex')
    old_pdf=preview.read_bytes()
    (proofs/'lemma.tex').write_text(r'\undefinedcommand')
    c.preview(c.store.get(p['id']))
    assert c.store.get(p['id'])['preview']['ok'] is False
    assert preview.read_bytes()==old_pdf


def test_legacy_manuscript_zip_preserves_input_paths(c):
    import io,zipfile
    p=c.create('Old','P')
    w=c.workspace(p)
    (w/'manuscript/manuscript.tex').rename(w/'manuscript.tex')
    (w/'proofs').mkdir()
    (w/'proofs/part.tex').write_text('Legacy input')
    response=make_app(c).test_client().get('/projects/'+p['id']+'/manuscript.zip')
    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        assert sorted(archive.namelist())==['manuscript/manuscript.tex','manuscript/proofs/part.tex']


def test_new_sessions_require_fresh_helpers_but_keep_lead(c):
    p=c.create('Session helpers','P')
    p.update(state='paused',account='a',threads={'a':'lead'},thread='lead',session='old')
    c.store.save(p)
    c.refresh_limits=lambda *args:None
    c.sample_resources=lambda *args:None
    calls=[]
    class Fake:
        def call(self,method,args=None):
            calls.append((method,args))
            if method=='model/list':
                return {'data':[{'id':p['model'],'supportedReasoningEfforts':[{'reasoningEffort':p['effort']}]}]}
            if method=='thread/goal/get':return {'goal':{'status':'paused'}}
            assert method in ('thread/resume','thread/goal/set','thread/inject_items','thread/settings/update')
            return {}
    c.rpc=lambda *args:Fake()
    sessions=[]
    for request_id in ('new-session-1','new-session-2'):
        calls.clear()
        c.start(p['id'],request_id)
        saved=c.store.get(p['id']);sessions.append(saved['session'])
        notices=[args for method,args in calls if method=='thread/inject_items']
        assert len(notices)==1 and notices[0]['threadId']=='lead'
        text=notices[0]['items'][0]['content'][0]['text']
        assert saved['session'] in text and 'do not resume' in text and 'fork_turns="none"' in text
        activated=next(i for i,(m,a) in enumerate(calls) if m=='thread/goal/set' and a['status']=='active')
        assert next(i for i,(m,a) in enumerate(calls) if m=='thread/inject_items')<activated
        assert saved['thread']=='lead'
        saved['state']='paused';c.store.save(saved)
    assert len(set(sessions))==2 and 'old' not in sessions


@pytest.mark.parametrize('separate_accounts',[False,True])
def test_parallel_projects_start_pause_and_resume_independently(c,separate_accounts):
    c.refresh_limits=lambda *args:None
    c.sample_resources=lambda *args,**kwargs:None
    calls=[];counter=[0]
    class Fake:
        def call(self,method,args=None):
            calls.append((method,args))
            if method=='model/list':return {'data':[{'id':'gpt-6.2-sol','supportedReasoningEfforts':[{'reasoningEffort':'max'}]}]}
            if method=='thread/start':
                counter[0]+=1
                return {'thread':{'id':f'lead-{counter[0]}'}}
            return {}
    c.rpc=lambda *args:Fake()
    projects=[c.create(str(i),'A mathematical problem',account='b' if separate_accounts and i%2 else 'a') for i in range(4)]
    c.start(projects[0]['id'],'start-0')
    first=c.store.get(projects[0]['id'])
    c.event(first['account'],'thread/started',{'thread':{'id':'helper-first','parentThreadId':first['thread']}})
    c.event(first['account'],'turn/started',{'threadId':'helper-first','turn':{'id':'helper-turn'}})
    c.pause(first['id'])
    assert c.store.get(first['id'])['state']=='finishing'
    # A finishing project with active helpers must not block other projects.
    for i in range(1,4):c.start(projects[i]['id'],f'start-{i}')
    leads=[c.store.get(p['id'])['thread'] for p in projects]
    assert len(set(leads))==4
    second=c.store.get(projects[1]['id']);deadline=second['deadline']
    c.pause(second['id'])
    assert c.store.get(second['id'])['state']=='paused'
    c.resume(second['id'],'resume-second')
    assert c.store.get(second['id'])['deadline']==deadline
    assert all(c.store.get(p['id'])['state']=='running' for p in projects[1:])
    third=c.store.get(projects[2]['id'])
    c.event(third['account'],'thread/started',{'thread':{'id':'helper-third','parentThreadId':third['thread']}})
    assert c.store.rows("SELECT project FROM threads WHERE id='helper-third'")[0]['project']==third['id']
    c.event(first['account'],'turn/completed',{'threadId':'helper-first','turn':{'id':'helper-turn','status':'completed'}})
    assert c.store.get(first['id'])['state']=='paused'
    assert all(c.store.get(p['id'])['state']=='running' for p in projects[1:])
    client=make_app(c).test_client()
    html=client.get('/projects/'+third['id']).data.decode()
    assert 'meter-account' in html and 'meter-value' in html
    data=client.get('/api/projects/'+third['id']).json
    assert data['metrics']['active_helpers']==0
    assert 'usage_change' not in data['metrics'] and 'average_ram_mib' not in data['metrics']


def test_old_projects_catalog_and_private_pdf(c):
    base=c.store.root/'archives';base.mkdir()
    pdf=base/'saved/answer.pdf';pdf.parent.mkdir();pdf.write_bytes(b'%PDF-1.4\narchive fixture')
    (base/'old-projects.json').write_text(json.dumps({'projects':[
        {'id':'paper','title':'Old <theorem>','system':'ProofCouncil','pdf':'saved/answer.pdf',
         'output_label':'Final PDF','agent_seconds':7200,'partial':True,'time_note':'Missing one worker end.'},
        {'id':'chat','title':'Prior project','system':'Auto-prompter','chat_url':'https://chatgpt.com/c/example',
         'output_label':'Summary #4','agent_seconds':None},
        {'id':'bad','title':'Bad reference','pdf':'../state/web-secret','chat_url':'javascript:alert(1)'}]}))
    c.rpc=lambda *a,**k:pytest.fail('Archive browsing must not contact a model')
    client=make_app(c).test_client()
    page=client.get('/old-projects')
    assert page.status_code==200
    assert b'Old &lt;theorem&gt;' in page.data and b'2.0 h' in page.data
    assert b'https://chatgpt.com/c/example' in page.data and b'Partial records' in page.data
    assert b'javascript:' not in page.data and b'Not recorded' in page.data
    response=client.get('/old-projects/paper/pdf')
    assert response.status_code==200 and response.mimetype=='application/pdf'
    assert response.data==pdf.read_bytes()
    assert client.get('/old-projects/bad/pdf').status_code==404
    assert client.get('/old-projects/unknown/pdf').status_code==404
    pdf.unlink();pdf.symlink_to(c.store.root/'state/web-secret')
    assert client.get('/old-projects/paper/pdf').status_code==404


def test_old_projects_without_imported_catalog(c):
    client=make_app(c).test_client()
    assert b'No old projects have been added.' in client.get('/old-projects').data
    assert b'href="/old-projects"' in client.get('/').data


@pytest.mark.parametrize('loaded,ongoing',[(False,False),(True,False),(True,True)])
def test_discussion_recovery_restores_answer_or_subscription_on_paused_project(c,loaded,ongoing):
    p=c.create('Discussion recovery','P')
    p.update(state='paused',threads={'a-discussion':'chat'})
    c.store.save(p)
    c.store.execute("INSERT INTO threads(id,project,kind,active,started,turn_id) VALUES (?,?,?,1,10,?)",('chat',p['id'],'discussion','turn'))
    calls=[]
    class Fake:
        def call(self,method,args=None):
            calls.append((method,args))
            if method=='thread/loaded/list':return {'data':['chat'] if loaded else []}
            if method=='thread/resume':return {}
            assert method=='thread/turns/list'
            return {'data':[{'id':'turn','status':'inProgress' if ongoing else 'completed','completedAt':None if ongoing else 30,
                'items':[] if ongoing else [{'id':'answer','type':'agentMessage','text':'Saved answer','completedAtMs':30000}]}]}
    c.rpc=lambda *args:Fake()
    c.recover();c.recover_discussions()
    t=c.store.rows('SELECT * FROM threads WHERE id=?',('chat',))[0]
    assert bool(t['active'])==ongoing
    assert t['seconds']==(0 if ongoing else 20)
    messages=c.store.rows("SELECT * FROM messages WHERE project=? AND role='assistant'",(p['id'],))
    assert len(messages)==(0 if ongoing else 1)
    if messages:assert messages[0]['text']=='Saved answer' and messages[0]['created']==30
    assert any(m=='thread/resume' for m,a in calls)==loaded
    assert c.store.get(p['id'])['state']=='paused'
