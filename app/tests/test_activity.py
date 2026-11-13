import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from activity import build_activity


def test_reused_helper_encryption_and_readable_assignment(tmp_path):
    home=tmp_path/'home';sessions=home/'sessions';sessions.mkdir(parents=True)
    lead='a'*36;helper='b'*36
    def write(tid, rows):
        (sessions/f'rollout-{tid}.jsonl').write_text(''.join(json.dumps({'timestamp':f'2026-11-07T00:{minute:02d}:00Z','type':kind,'payload':payload})+'\n' for minute,kind,payload in rows))
    write(lead,[(0,'response_item',{'type':'function_call','name':'spawn_agent','arguments':json.dumps({'task_name':'helper','message':'gAAAAAencrypted'})}),
                (10,'response_item',{'type':'function_call','name':'followup_task','arguments':json.dumps({'target':'helper','message':'Prove the OTHER lemma.\n\nDetails here.'})})])
    write(helper,[(0,'session_meta',{'agent_path':'/root/helper'}),
                  (1,'event_msg',{'type':'task_started','turn_id':'first'}),
                  (2,'response_item',{'type':'message','role':'assistant','phase':'commentary','content':[{'text':'Investigating the first lemma.'}]}),
                  (5,'event_msg',{'type':'task_complete'}),
                  (11,'event_msg',{'type':'task_started','turn_id':'second'}),
                  (12,'response_item',{'type':'reasoning','text':'PRIVATE MUST NOT APPEAR'}),
                  (15,'event_msg',{'type':'task_complete'})])
    threads=[{'id':lead,'kind':'lead'},{'id':helper,'kind':'helper'}]
    root=build_activity(tmp_path/'out',threads,[home]);index=(root/'index.md').read_text()
    assert '001 |' in index and '002 |' in index
    assert 'helper update] Investigating the first lemma.' in index
    assert 'Prove the OTHER lemma.' in index
    assert 'first' in (root/'details/001.md').read_text()
    assert 'second' in (root/'details/002.md').read_text()
    assert all('PRIVATE MUST NOT APPEAR' not in p.read_text() and 'gAAAAAencrypted' not in p.read_text() for p in root.rglob('*.md'))
    before=(root/'index.md').stat().st_mtime_ns
    build_activity(root,threads,[home])
    assert (root/'index.md').stat().st_mtime_ns==before
    from datetime import datetime,timezone
    threads[1]['interruptions']={'second':datetime(2026,11,7,0,13,tzinfo=timezone.utc).timestamp()}
    build_activity(root,threads,[home])
    assert '120 (interrupted)' in (root/'details/002.md').read_text()


def test_discussion_activity_access_is_bounded_and_project_scoped(tmp_path, monkeypatch):
    import pytest
    import core
    store=core.Store(tmp_path/'app')
    c=core.Controller(store,connect=False)
    store.save({'id':'project','threads':{},'discussion_views':{'chat':str(tmp_path/'snapshot')}})
    store.execute('INSERT INTO threads(id,project,kind) VALUES (?,?,?)',('chat','project','discussion'))
    activity=tmp_path/'activity';activity.mkdir()
    (activity/'index.md').write_text('index\n'*300)
    received=[]
    def build(root,threads,homes):
        received.append((root,threads,homes))
        return activity
    monkeypatch.setattr(core,'build_activity',build)
    def read(path):
        return c.read_tool({'threadId':'chat','tool':'read_snapshot_file','arguments':{'path':path}})
    assert read('activity/index.md')['contentItems'][0]['text']=='index\n'*120
    assert received[0][0]==store.root/'projects/project/records/activity'
    with pytest.raises(ValueError):read('activity/../outside')
