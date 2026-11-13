import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from ui import project_totals


def reading(remaining,reset=1000):
    return {'remaining':remaining,'observed':10,'resetsAt':reset}


def test_usage_totals_include_past_and_current_accounts_and_flag_missing():
    sessions=[{'id':'old','account':'a','allowance_start':reading(80),'allowance_end':reading(77)},
              {'id':'live','account':'b','allowance_start':reading(60)},
              {'id':'reset','allowance_start':reading(20),'allowance_end':reading(100,2000)}]
    metrics=project_totals({'state':'running','session':'live'},sessions,{'b':reading(55)})
    usage=metrics['usage_change']
    assert usage['value']==8 and usage['ongoing'] and usage['partial']
    assert usage['recorded_sessions']==2 and usage['total_sessions']==3
    sessions.pop()
    usage=project_totals({'state':'paused','session':'live'},sessions,{'b':reading(50)})['usage_change']
    assert usage['value']==3 and usage['partial'] # paused must not use live allowance


def test_ram_totals_weight_by_time_and_do_not_duplicate_current_session():
    p={'state':'paused','session':'current',
       'ram_history':{'old':{'weighted':1000,'seconds':10,'peak':900},
                      'current':{'weighted':1,'seconds':1,'peak':1}},
       'ram':{'weighted':9000,'seconds':30,'peak':400}}
    metrics=project_totals(p,[{'id':'old'},{'id':'current'}],{})
    assert metrics['average_ram_mib']==250
    assert metrics['peak_ram_mib']==900
    assert metrics['ram_recorded_sessions']==2
    missing=project_totals({'state':'paused'},[],{})
    assert missing['average_ram_mib'] is None and missing['usage_change']['value'] is None


def test_new_session_archives_ram_before_reset(tmp_path):
    import shutil
    from core import Store,Controller
    # Fixtures use synthetic account records, never a real Codex login.
    c=Controller(Store(tmp_path),connect=False)
    c.store.save_settings({'account':'a','accounts':{'a':{'label':'Test A'}},'limits':{}})
    p=c.create('Test','P');p.update(session='old',ram={'weighted':1000,'seconds':10,'peak':500})
    c.store.save(p)
    c.refresh_limits=lambda *args:None
    c.available=lambda *args:None
    c.sample_resources=lambda p:None
    class Fake:
        def call(self,method,args=None):
            if method=='model/list':return {'data':[{'id':p['model'],'supportedReasoningEfforts':[{'reasoningEffort':p['effort']}]}]}
            if method=='thread/start':return {'thread':{'id':'lead'}}
            return {}
    c.rpc=lambda *args:Fake()
    c.start(p['id'],'test-start')
    saved=c.store.get(p['id'])
    assert saved['session']!='old' and 'ram' not in saved
    assert saved['ram_history']['old']['peak']==500
