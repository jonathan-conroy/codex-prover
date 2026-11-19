import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
import time
import tempfile
import zipfile
from urllib.parse import quote, urlsplit

import bleach
from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, session
import markdown
from markupsafe import Markup, escape
from werkzeug.utils import secure_filename

from core import Controller, ROOT, checked, snapshot
from config import PORT, RUNTIME_UNIT
from ui import MODEL_LABELS, EFFORT_LABELS, validate_model, session_control, work_time


def rendered(text):
    # Python Markdown consumes backslashes in LaTeX delimiters; protect math first.
    math = []
    def save(match):
        math.append(str(escape(match.group())))
        return f'MATHPLACEHOLDER{len(math)-1}END'
    text = re.sub(r'\\\[.*?\\\]|\\\(.*?\\\)|\$\$.*?\$\$', save, text, flags=re.S)
    html = markdown.markdown(text, extensions=['fenced_code','tables'])
    html = bleach.clean(html, tags=set(bleach.sanitizer.ALLOWED_TAGS) | {
        'p','pre','h1','h2','h3','h4','table','thead','tbody','tr','td','th','hr','br'}, strip=True)
    for n, content in enumerate(math):
        html = html.replace(f'MATHPLACEHOLDER{n}END',content)
    return Markup(html)


def manuscript_abstract(source):
    """Extract LaTeX abstract prose for the human-facing project status."""
    match=re.search(r'\\begin\s*\{abstract\}(.*?)\\end\s*\{abstract\}',source,flags=re.S)
    if not match or not match.group(1).strip():
        return 'No progress update was found.'
    lines=[re.split(r'(?<!\\)%',line,maxsplit=1)[0].strip() for line in match.group(1).splitlines()]
    prose='\n'.join(lines).strip()
    prose=re.sub(r'(?<!\n)\n(?!\n)',' ',prose)
    prose=re.sub(r'(?<!\$)\$([^$\n]+)\$(?!\$)',lambda m:r'\('+m.group(1)+r'\)',prose)
    return prose or 'No progress update was found.'


def make_app(controller=None):
    c = controller or Controller()
    app = Flask(__name__)
    secret = c.store.root/'state/web-secret'
    if not secret.exists():
        secret.write_text(secrets.token_hex(32))
        secret.chmod(0o600)
    app.secret_key = secret.read_text()
    app.config.update(MAX_CONTENT_LENGTH=64*1024**2, SESSION_COOKIE_SAMESITE='Strict',
                      SESSION_COOKIE_HTTPONLY=True, TRUSTED_HOSTS=['localhost','127.0.0.1'])
    app.jinja_env.filters['md'] = rendered
    def icon(name):
        if name not in {'accounts','attach','back','file','hide','pause','play-start','plus','remove','rename',
                        'status-in-review','status-open','status-resolved'}:
            raise ValueError('Unknown icon')
        return Markup((Path(__file__).parent/'static/icons'/f'{name}.svg').read_text())
    app.jinja_env.globals.update(model_labels=MODEL_LABELS,effort_labels=EFFORT_LABELS,icon=icon)

    @app.before_request
    def protect():
        if request.method == 'POST':
            expected=session.get('csrf')
            if not expected or request.headers.get('X-CSRF-Token',request.form.get('csrf')) != expected:
                abort(403)
        session.setdefault('csrf',secrets.token_hex(24))

    @app.errorhandler(ValueError)
    @app.errorhandler(RuntimeError)
    def error(exc):
        return jsonify(error=str(exc)),400

    @app.get('/')
    def index():
        projects=c.store.projects()
        for p in projects:
            p['research_status']=research_status(p)
            p['session_count']=len(c.store.rows('SELECT id FROM sessions WHERE project=?',(p['id'],)))
        rank={'running':0,'starting':0,'finishing':0,'paused':1,'draft':2}
        projects.sort(key=lambda p:(rank.get(p['state'],3),-p.get('created',0)))
        return render_template('index.html',projects=projects,settings=c.store.settings(),now=time.time())

    def research_status(p):
        if p.get('research_status') in ('resolved','in_review'):
            return p['research_status']
        if p['state']=='finished' or (p.get('accepted_candidate') and
            (c.workspace(p)/'finalization.md').exists()):
            return 'resolved'
        if p['state']=='needs review' or c.store.rows("SELECT id FROM threads WHERE project=? AND role='math_referee' AND active=1",(p['id'],)):
            return 'in_review'
        return 'open'

    def old_project_rows():
        path=c.store.root/'archives/old-projects.json'
        if not path.exists():
            return []
        rows=json.loads(path.read_text()).get('projects',[])
        for row in rows:
            row.setdefault('agent_seconds',None)
            if row.get('chat_url'):
                parsed=urlsplit(row['chat_url'])
                if parsed.scheme!='https' or parsed.netloc!='chatgpt.com':
                    row.pop('chat_url')
        return rows

    @app.get('/queue')
    def queue_page():
        return render_template('queue.html',data=c.scheduler.view(),projects=c.store.projects(),settings=c.store.settings())

    @app.get('/api/queue')
    def queue_status():return jsonify(c.scheduler.view())

    @app.post('/api/queue')
    def queue_edit():
        b=request.get_json() or {}
        with c.lock:
            if b.get('action')=='save':
                entries=b.get('entries',[])
                expected=b.get('expected',[])
                if not isinstance(entries,list) or not isinstance(expected,list):raise ValueError('Invalid queue')
                hours=float(b['config']['hours'])
                if not .01<=hours<=168:raise ValueError('Invalid duration')
                seen=set()
                for entry in entries:
                    ident=entry['project'];c.store.get(ident)
                    if ident in seen:raise ValueError('Duplicate queue project')
                    seen.add(ident);validate_model(entry['model'],'max')
                    if not 0<=int(entry['remaining'])<=1000:raise ValueError('Invalid session count')
                with c.store.db() as db:
                    db.execute('BEGIN IMMEDIATE')
                    current=[dict(r) for r in db.execute('SELECT * FROM queue_entries')]
                    fields=('project','priority','model','remaining','next_round','enabled')
                    signature=lambda items:sorted(tuple(e[k] for k in fields) for e in items)
                    if signature(current)!=signature(expected):
                        raise ValueError('The queue changed while you were editing. Reload before saving.')
                    old={e['project']:e for e in current}
                    frontier=min((e['next_round'] for e in current if e['remaining']>0),default=0)
                    db.execute('DELETE FROM queue_entries')
                    for priority,entry in enumerate(entries):
                        previous=old.get(entry['project'],{})
                        db.execute('INSERT INTO queue_entries VALUES (?,?,?,?,?,?)',
                            (entry['project'],priority,entry['model'],int(entry['remaining']),previous.get('next_round',frontier),previous.get('enabled',1)))
                    config=json.loads(db.execute('SELECT data FROM scheduler_config WHERE id=1').fetchone()['data'])
                    config.update(hours=hours,enabled=bool(b['config'].get('enabled')),activation=bool(b['config'].get('activation')))
                    db.execute('UPDATE scheduler_config SET data=? WHERE id=1',(json.dumps(config),))
            elif b.get('action')=='config':
                hours=float(b.get('hours',5))
                if not .01<=hours<=168:raise ValueError('Invalid duration')
                c.scheduler.configure(enabled=bool(b.get('enabled')),activation=bool(b.get('activation')),hours=hours)
            else:
                ident=b['project'];c.store.get(ident)
                if b.get('action')=='remove':c.store.execute('DELETE FROM queue_entries WHERE project=?',(ident,))
                else:
                    model=b.get('model','gpt-6.2-sol');validate_model(model,'max')
                    remaining=int(b.get('remaining',1));priority=int(b.get('priority',0))
                    if not 0<=remaining<=1000:raise ValueError('Invalid session count')
                    old=c.store.rows('SELECT next_round FROM queue_entries WHERE project=?',(ident,))
                    frontier=min((e['next_round'] for e in c.scheduler.entries() if e['remaining']>0),default=0)
                    c.store.execute('INSERT OR REPLACE INTO queue_entries VALUES (?,?,?,?,?,?)',
                        (ident,priority,model,remaining,old[0]['next_round'] if old else frontier,int(bool(b.get('enabled',True)))))
        return jsonify(ok=True)

    @app.get('/old-projects')
    def old_projects():
        return render_template('old_projects.html',projects=old_project_rows())

    @app.get('/old-projects/<ident>/pdf')
    def old_project_pdf(ident):
        row=next((p for p in old_project_rows() if p['id']==ident),None)
        if not row or not row.get('pdf'):
            abort(404)
        try:
            path=checked(c.store.root/'archives',row['pdf'])
        except ValueError:
            abort(404)
        if not path.is_file() or path.suffix.lower()!='.pdf':
            abort(404)
        return send_file(path,mimetype='application/pdf',download_name=path.name)

    @app.get('/new')
    def new_project():
        return render_template('new_project.html',settings=c.store.settings())

    @app.post('/projects')
    def create():
        p=c.create(request.form.get('title'),request.form.get('problem',''),
            request.form.get('model','gpt-6.2-sol'),request.form.get('effort','max'),
            request.form.get('hours',5),request.form.get('helpers',3),request.form.get('account'))
        for f in request.files.getlist('attachments'):
            name=secure_filename(f.filename or '')
            if name:
                f.save(checked(c.workspace(p)/'attachments',name))
        return redirect('/projects/'+p['id'])

    @app.get('/projects/<ident>')
    def project(ident):
        p=c.store.get(ident)
        w=c.workspace(p)
        prompt_path=w/'problem.md'
        initial_prompt=prompt_path.read_text(errors='replace') if prompt_path.is_file() and not prompt_path.is_symlink() else ''
        attachments=w/'attachments'
        initial_documents=sorted(f.name for f in attachments.iterdir() if f.is_file() and not f.is_symlink()) if attachments.is_dir() and not attachments.is_symlink() else []
        return render_template('project.html',p=p,settings=c.store.settings(),
            lead_refresh_checked=c.lead_refresh_checked(p),
            control=session_control(p,p.get('account'),time.time()),
            initial_prompt=initial_prompt,initial_documents=initial_documents)

    @app.get('/api/projects/<ident>')
    def status(ident):
        p=c.store.get(ident)
        threads=c.store.rows('SELECT id,kind,active,started,seconds FROM threads WHERE project=?',(ident,))
        helper_seconds=sum(t['seconds']+(max(0,time.time()-t['started']) if t['active'] and t['started'] else 0)
                           for t in threads if t['kind']=='helper')-p.get('helper_baseline',0)
        elapsed=max(1,p.get('ended',time.time())-p.get('started',time.time())-p.get('paused_seconds',0))
        settings=c.store.settings()
        sessions=[dict(json.loads(row['data']),id=row['id']) for row in
                  c.store.rows('SELECT id,data FROM sessions WHERE project=?',(ident,))]
        goal_tokens=p.get('goal_tokens_by_thread',{})
        metrics={'active_helpers':sum(t['kind']=='helper' and bool(t['active']) for t in threads),
                 'average_helpers':round(max(0,helper_seconds)/elapsed,2),
                 'goal_tokens':sum(goal_tokens.values()) if goal_tokens else p.get('goal',{}).get('tokensUsed')}
        intervals=c.store.rows('SELECT thread,kind,started,ended FROM work_intervals WHERE project=?',(ident,))
        active={t['id'] for t in threads if t['active'] and t['kind']!='discussion'}
        metrics.update(work_time(intervals,active,time.time()))
        messages=c.store.rows("SELECT * FROM (SELECT * FROM messages WHERE project=? AND kind='discussion' ORDER BY created DESC LIMIT 100) ORDER BY created",(ident,))
        for m in messages:
            html=str(rendered(m.pop('text')))
            def local_link(match):
                value=match.group(1)
                export_base=c.store.root/'projects'/ident/'discussion-work/exports'
                snapshot_base=c.store.root/'projects'/ident/'discussion'
                if value.startswith(str(export_base)+'/'):
                    value='exports/'+value[len(str(export_base))+1:]
                elif value.startswith(str(snapshot_base)+'/'):
                    value='snapshot/'+value[len(str(snapshot_base))+1:]
                if value.startswith('exports/'):
                    name=value[len('exports/'):]
                    try:
                        path=checked(export_base,name)
                        if path.is_file():
                            return 'href="/projects/'+ident+'/discussion/export/'+quote(name)+'"'
                    except ValueError:
                        pass
                    return ''
                if value.startswith('snapshot/'):
                    parts=value.split('/',2)
                    if len(parts)==3 and re.fullmatch(r'[0-9a-f]{64}',parts[1]):
                        try:
                            path=checked(snapshot_base/parts[1],parts[2])
                            if path.is_file():
                                return 'href="/projects/'+ident+'/discussion/snapshot/'+parts[1]+'/'+quote(parts[2])+'"'
                        except ValueError:
                            pass
                    return ''
                base=c.workspace(p)
                if value.startswith(str(base)+'/'):
                    value=value[len(str(base))+1:]
                elif value.startswith(('/','#','http:','https:','mailto:')):
                    return match.group()
                try:
                    target=checked(base,value)
                    if target.is_file():
                        return 'href="/projects/'+ident+'/file/'+quote(value)+'"'
                except ValueError:
                    pass
                return match.group()
            m['html']=re.sub(r'href="([^"]+)"',local_link,html)
        file_ids=[m['id'] for m in messages]
        guidance=c.store.rows('SELECT * FROM guidance WHERE project=? ORDER BY created',(ident,))
        file_ids.extend(g['id'] for g in guidance)
        file_map={row['id']:json.loads(row['paths']) for row in
                  c.store.rows('SELECT id,paths FROM message_files WHERE id IN ('+','.join('?'*len(file_ids))+')',file_ids)} if file_ids else {}
        for row in messages+guidance:
            row['files']=file_map.get(row['id'],[])
        delivered={row['id']:row['delivered'] for row in c.store.rows('SELECT id,delivered FROM guidance_delivery')}
        for row in guidance:
            row['delivered']=delivered.get(row['id'])
        w=c.workspace(p)
        manuscript=w/'manuscript/manuscript.tex'
        if not manuscript.exists():
            manuscript=w/'manuscript.tex'
        abstract=manuscript_abstract(manuscript.read_text(errors='replace')) if manuscript.exists() else 'No progress update was found.'
        status_html=str(rendered(abstract))
        preview_path=c.store.root/'projects'/ident/'previews/latest.pdf'
        source=manuscript.read_text(errors='replace') if manuscript.exists() else ''
        title_match=re.search(r'\\title\s*\{([^{}]+)\}',source)
        preview_info={'available':preview_path.exists(),'modified':preview_path.stat().st_mtime if preview_path.exists() else None,
            'title':title_match.group(1).strip() if title_match else 'Manuscript'}
        return jsonify(project=p,discussion_busy=any(t['kind']=='discussion' and t['active'] for t in threads),
            lead_refresh_checked=c.lead_refresh_checked(p),
            session_control=session_control(p,p.get('account'),time.time()),
            messages=messages,metrics=metrics,status_html=status_html,
            guidance=guidance,
            settings=settings,now=time.time(),research_status=research_status(p),preview_info=preview_info,
            sessions=[{'id':s['id'],'started':s.get('started'),'ended':s.get('ended'),'deadline':s.get('deadline'),
                       'events':s.get('events',[])}
                      for s in sorted(sessions,key=lambda s:s.get('started',0))])

    @app.post('/api/projects/<ident>/<action>')
    def action(ident,action):
        body=request.get_json(silent=True) or request.form.to_dict()
        files=[]
        if action in ('guidance','discussion'):
            p=c.store.get(ident)
            supplied=[f for f in request.files.getlist('files') if f.filename]
            if supplied:
                # A request id is an idempotency key, never a filesystem path.
                folder=c.workspace(p)/'attachments'/'messages'/secrets.token_hex(16)
                folder.mkdir(parents=True,exist_ok=True)
                for f in supplied:
                    name=secure_filename(f.filename)
                    if not name:continue
                    target=folder/name
                    if target.exists():target=folder/(secrets.token_hex(4)+'-'+name)
                    f.save(target)
                    files.append(str(target.relative_to(c.workspace(p))))
        if action=='start':
            c.start(ident,body.get('request_id') or secrets.token_hex(16))
        elif action=='resume':
            c.resume(ident,body.get('request_id') or secrets.token_hex(16))
        elif action=='pause':
            c.pause(ident)
        elif action=='end_session':
            with c.lock:
                p=c.store.get(ident)
                if p['state']!='paused' or c.store.rows("SELECT id FROM threads WHERE project=? AND kind!='discussion' AND active=1",(ident,)):
                    raise ValueError('Pause and finish the current turn before ending the session')
                p['deadline']=time.time()
                c.store.save(p)
                rows=c.store.rows('SELECT data FROM sessions WHERE id=?',(p.get('session'),))
                if rows:
                    record=json.loads(rows[0]['data'])
                    record.setdefault('events',[]).append({'kind':'ended','at':time.time()})
                    c.store.execute('UPDATE sessions SET data=? WHERE id=?',(json.dumps(record),p['session']))
        elif action=='guidance':
            if not body.get('text','').strip():
                raise ValueError('Guidance is empty')
            c.guide(ident,body['text'],files)
        elif action=='guidance_send_now':
            c.send_guidance_now(ident,body.get('id'))
        elif action in ('guidance_edit','guidance_withdraw'):
            with c.lock:
                row=c.store.rows('SELECT * FROM guidance WHERE id=? AND project=?',(body.get('id'),ident))
                if not row or row[0]['state']!='pending':
                    raise ValueError('Guidance has already been delivered or withdrawn')
                if action=='guidance_edit':
                    value=body.get('text','').strip()
                    if not value:raise ValueError('Guidance is empty')
                    c.store.execute('UPDATE guidance SET text=? WHERE id=?',(value,body['id']))
                else:
                    c.store.execute("UPDATE guidance SET state='withdrawn' WHERE id=?",(body['id'],))
        elif action=='discussion':
            if not body.get('text','').strip():
                raise ValueError('Question is empty')
            c.discuss(ident,body['text'],body['request_id'],files)
        elif action=='settings':
            with c.lock:
                p=c.store.get(ident)
                if p['state'] in ('running','finishing','starting'):
                    raise ValueError('Change model/session settings while paused')
                hours=float(body['hours']);helpers=int(body['helpers'])
                if not 0.01<=hours<=168 or not 0<=helpers<=3:
                    raise ValueError('Invalid duration/helper count')
                validate_model(body['model'],body['effort'])
                selected=body.get('account') or p.get('selected_account') or p.get('account') or c.store.settings()['account']
                if selected not in c.store.settings().get('accounts',{}):
                    raise ValueError('Choose a signed-in account')
                if p['state']=='paused' and p.get('deadline',0)>time.time() and selected!=p.get('account'):
                    raise ValueError('Finish this session before switching its account')
                previous=p.get('selected_account') or p.get('account') or c.store.settings()['account']
                if selected!=previous:
                    p.setdefault('account_switches',[]).append({'at':time.time(),'from':previous,'to':selected})
                interval=int(body.get('lead_refresh_every',p.get('lead_refresh_every',2)))
                if not 0<=interval<=100:raise ValueError('Invalid context interval')
                p['lead_refresh_every'] = interval
                if 'fresh_lead_next' in body:
                    p['fresh_lead_next'] = bool(body['fresh_lead_next'])
                    p.pop('skip_lead_refresh_next', None)
                    # An explicit uncheck postpones a due refresh by one session.
                    if not p['fresh_lead_next'] and c.lead_refresh_checked(p):
                        p['skip_lead_refresh_next'] = True
                p.update(hours=hours,helpers=helpers,model=body['model'],effort=body['effort'],selected_account=selected)
                c.store.save(p)
        elif action=='hide':
            with c.lock:
                p=c.store.get(ident)
                if p['state'] in ('running','starting','finishing') or (p['state']=='paused' and p.get('deadline',0)>time.time()):
                    raise ValueError('Pause or end the active session before hiding this project')
                p['hidden']=bool(body.get('hidden'))
                c.store.save(p)
        else:
            abort(404)
        return jsonify(ok=True)

    @app.post('/settings')
    def settings():
        with c.lock:
            s=c.store.settings()
            account=request.form['account']
            if account not in s.get('accounts',{}):
                raise ValueError('Invalid account')
            s['account']=account
            c.store.save_settings(s)
        return redirect('/')

    @app.post('/api/accounts/login/start')
    def account_login_start():
        body=request.get_json() or {}
        name=str(body.get('name','')).strip()
        if not name:raise ValueError('Give the account a name')
        with c.lock:
            s=c.store.settings()
            if any(a.get('label','').casefold()==name.casefold() for a in s.get('accounts',{}).values()):
                raise ValueError('You already have an account with that name')
            if any(a['name'].casefold()==name.casefold() for a in c.login_attempts.values()):
                raise ValueError('A sign-in with that name is already in progress')
            key=next((chr(k) for k in range(ord('a'),ord('z')+1)
                if chr(k) not in s.get('accounts',{}) and chr(k) not in c.login_attempts),None)
            if not key:raise ValueError('Account capacity reached')
            home=c.store.root/'accounts'/key
            home.mkdir(parents=True,exist_ok=True)
            home.chmod(0o700)
            result=c.rpc(key).call('account/login/start',{'type':'chatgptDeviceCode'})
            c.login_attempts[key]={'name':name,'loginId':result['loginId'],'created':time.time()}
            return jsonify(key=key,verificationUrl=result['verificationUrl'],userCode=result['userCode'])

    @app.get('/api/accounts/login/status/<key>')
    def account_login_status(key):
        with c.lock:
            attempt=c.login_attempts.get(key)
            if not attempt:raise ValueError('No pending sign-in for this account')
            identity=(c.rpc(key).call('account/read',{'refreshToken':False}).get('account') or {})
            email=identity.get('email')
            if not email:
                return jsonify(complete=False)
            attempt['email']=email
            return jsonify(complete=True,email=email)

    @app.post('/api/accounts/login/finish/<key>')
    def account_login_finish(key):
        with c.lock:
            attempt=c.login_attempts.get(key)
            if not attempt or not attempt.get('email'):
                raise ValueError('Sign in to the account first')
            s=c.store.settings()
            s.setdefault('accounts',{})[key]={'label':attempt['name'],'email':attempt['email']}
            if s.get('account') not in s['accounts']:
                s['account']=key
            c.store.save_settings(s)
            c.login_attempts.pop(key,None)
            try:c.refresh_limits(key)
            except Exception:logging.exception('Initial account allowance unavailable')
        return jsonify(ok=True)

    @app.post('/api/accounts/login/cancel/<key>')
    def account_login_cancel(key):
        with c.lock:
            attempt=c.login_attempts.pop(key,None)
            if attempt:
                try:
                    if not attempt.get('email'):
                        c.rpc(key).call('account/login/cancel',{'loginId':attempt['loginId']})
                except Exception:logging.exception('Could not cancel sign-in')
                try:c.rpc(key).call('account/logout')
                except Exception:logging.exception('Could not clear canceled account login')
                subprocess.run(['systemctl','--user','stop',RUNTIME_UNIT+key+'.service'],capture_output=True,timeout=15)
                c.clients.pop(key,None)
        return jsonify(ok=True)

    @app.post('/api/accounts/<key>/rename')
    def account_rename(key):
        name=str((request.get_json() or {}).get('name','')).strip()
        if not name:raise ValueError('Give the account a name')
        with c.lock:
            s=c.store.settings()
            if key not in s.get('accounts',{}):raise ValueError('Unknown account')
            if any(k!=key and a.get('label','').casefold()==name.casefold() for k,a in s['accounts'].items()):
                raise ValueError('You already have an account with that name')
            s['accounts'][key]['label']=name
            c.store.save_settings(s)
        return jsonify(ok=True)

    @app.post('/api/accounts/<key>/remove')
    def account_remove(key):
        with c.lock:
            s=c.store.settings()
            if key not in s.get('accounts',{}):raise ValueError('Unknown account')
            if len(s['accounts'])<=1:raise ValueError('Keep at least one account')
            used=[p for p in c.store.projects() if p.get('selected_account',p.get('account'))==key or
                  (p.get('account')==key and (p['state'] in ('running','starting','finishing') or
                   (p['state']=='paused' and p.get('deadline',0)>time.time())))]
            if used:raise ValueError(s['accounts'][key]['label']+' is used by '+str(len(used))+' projects. Move them to another account first.')
            active_ids={t['id'] for t in c.store.rows('SELECT id FROM threads WHERE active=1')}
            if any(active_ids.intersection({p.get('threads',{}).get(key),p.get('threads',{}).get(key+'-discussion')}) for p in c.store.projects()):
                raise ValueError('Wait for active work on this account to finish')
            c.rpc(key).call('account/logout')
            for p in c.store.projects():
                p.get('threads',{}).pop(key,None)
                p.get('threads',{}).pop(key+'-discussion',None)
                p.get('snapshots',{}).pop(key+'-discussion',None)
                if p.get('account')==key:p['account']=p.get('selected_account') or next(a for a in s['accounts'] if a!=key)
                c.store.save(p)
            s['accounts'].pop(key);s['limits'].pop(key,None)
            if s['account']==key:s['account']=next(iter(s['accounts']))
            c.store.save_settings(s)
            for suffix in ('','-discussion'):
                subprocess.run(['systemctl','--user','stop',RUNTIME_UNIT+key+suffix+'.service'],capture_output=True,timeout=15)
                c.clients.pop(key+suffix,None)
        return jsonify(ok=True)

    @app.get('/projects/<ident>/file/<path:name>')
    def file(ident,name):
        p=c.store.get(ident)
        return send_file(checked(c.workspace(p),name),as_attachment=True)

    @app.get('/projects/<ident>/discussion/export/<path:name>')
    def discussion_export(ident,name):
        c.store.get(ident)
        base=c.store.root/'projects'/ident/'discussion-work/exports'
        try:
            path=checked(base,name)
        except ValueError:
            abort(404)
        if not path.is_file():
            abort(404)
        return send_file(path,as_attachment=True)

    @app.get('/projects/<ident>/discussion/snapshot/<digest>/<path:name>')
    def discussion_snapshot(ident,digest,name):
        c.store.get(ident)
        if not re.fullmatch(r'[0-9a-f]{64}',digest):
            abort(404)
        base=c.store.root/'projects'/ident/'discussion'/digest
        try:
            path=checked(base,name)
        except ValueError:
            abort(404)
        if not path.is_file():
            abort(404)
        return send_file(path,as_attachment=True)

    @app.get('/projects/<ident>/pdf')
    def pdf(ident):
        c.store.get(ident)
        path=c.store.root/'projects'/ident/'previews/latest.pdf'
        if not path.exists():
            abort(404)
        return send_file(path,mimetype='application/pdf')

    @app.get('/projects/<ident>/manuscript-reference')
    def manuscript_reference(ident):
        p=c.store.get(ident)
        path=c.store.root/'projects'/ident/'previews/latest.pdf'
        if not path.is_file():
            return jsonify(error='No compiled manuscript is available yet.'),404
        if not request.args.get('label'):
            return jsonify(modified=path.stat().st_mtime)
        ref=p.get('preview',{}).get('references',{}).get(request.args.get('label',''))
        if not ref:
            return jsonify(error='This label is unavailable in the latest compiled manuscript.'),404
        if not ref.get('destination'):
            return jsonify(error='This reference has no PDF anchor. The manuscript needs hyperref to enable links.'),404
        return jsonify(**ref,modified=(c.store.root/'projects'/ident/'previews/latest.pdf').stat().st_mtime)

    @app.get('/projects/<ident>/manuscript-viewer')
    def manuscript_viewer(ident):
        return render_template('manuscript_viewer.html',p=c.store.get(ident))

    @app.get('/projects/<ident>/download')
    def download(ident):
        p=c.store.get(ident)
        output=tempfile.SpooledTemporaryFile(max_size=8*1024**2)
        with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as archive:
            for folder in ['workspace','records/reviews']:
                base=c.store.root/'projects'/ident/folder
                if not base.exists():continue
                for path in base.rglob('*'):
                    if path.is_file() and not path.is_symlink() and '.codex' not in path.parts:
                        checked(base,str(path.relative_to(base)))
                        archive.write(path,folder+'/'+str(path.relative_to(base)))
        output.seek(0)
        return send_file(output,as_attachment=True,download_name=ident+'.zip')

    @app.get('/projects/<ident>/manuscript.zip')
    def manuscript_zip(ident):
        p=c.store.get(ident)
        workspace=c.workspace(p)
        source=workspace/'manuscript'
        output=tempfile.SpooledTemporaryFile(max_size=8*1024**2)
        with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as archive:
            if (source/'manuscript.tex').is_file():
                for path in source.rglob('*'):
                    if path.is_file() and not path.is_symlink():
                        relative=path.relative_to(source)
                        checked(source,str(relative))
                        archive.write(path,'manuscript/'+str(relative))
            else:
                # Existing projects remain downloadable while the lead moves
                # their main file and inputs into manuscript/.
                legacy=[workspace/'manuscript.tex',*workspace.glob('*.bib'),
                        *workspace.glob('*.sty'),*workspace.glob('*.cls'),
                        *workspace.glob('proofs/**/*'),*workspace.glob('figures/**/*')]
                for path in legacy:
                    if path.is_file() and not path.is_symlink():
                        relative=path.relative_to(workspace)
                        checked(workspace,str(relative))
                        archive.write(path,'manuscript/'+str(relative))
        output.seek(0)
        return send_file(output,as_attachment=True,download_name=ident+'-manuscript.zip')

    return app


if __name__=='__main__':
    logging.basicConfig(level=logging.INFO)
    from waitress import serve
    os.umask(0o077)
    serve(make_app(),host='127.0.0.1',port=PORT,threads=8)
