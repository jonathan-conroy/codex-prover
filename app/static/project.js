const csrf=document.querySelector('meta[name=csrf]').content;
const app=document.getElementById('app');
const byId=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let lastData=null,loading=false,questionSignature='',guidanceSignature='',settingsReady=false;
let freshContextEdited=false;
let view='overview',log='questions',sending=false;
const renderedHTML=new WeakMap();
function humanTime(t){return t?new Date(t*1000).toLocaleString(undefined,{weekday:'short',hour:'numeric',minute:'2-digit'}):''}
function remaining(t){const n=Math.max(0,Math.ceil((Number(t)-Date.now()/1000)/60));return Math.floor(n/60)+'h '+n%60+'m'}
function resetRemaining(t){const hours=Math.max(0,Math.floor((Number(t)-Date.now()/1000)/3600));return Math.floor(hours/24)+'d '+hours%24+'h'}
function duration(s){if(s==null)return 'Not recorded';s=Math.max(0,Math.floor(s));return Math.floor(s/3600)+'h '+Math.floor(s%3600/60)+'m '+s%60+'s'}
function toast(message,error=false){const old=byId('toast');if(old)old.remove();const el=document.createElement('div');el.id='toast';el.className='toast show';el.setAttribute('role','status');el.textContent=message;if(error)el.style.background='var(--warn)';document.body.append(el);setTimeout(()=>el.remove(),4500)}
function setHTML(id,html,math=false){const el=byId(id);if(renderedHTML.get(el)===html)return false;if(math&&window.MathJax?.typesetClear)MathJax.typesetClear([el]);el.innerHTML=html;renderedHTML.set(el,html);if(math&&window.MathJax?.typesetPromise)MathJax.typesetPromise([el]).catch(()=>{});return true}
function filesHTML(files){return (files||[]).length?'<div class="msg-files">'+files.map(path=>'<a class="chip" href="/projects/'+encodeURIComponent(projectID)+'/file/'+path.split('/').map(encodeURIComponent).join('/')+'">📎 <span class="nm">'+esc(path.split('/').pop())+'</span></a>').join('')+'</div>':''}
function setView(next){view=next;app.dataset.mview=next;document.querySelectorAll('[data-view]').forEach(b=>b.setAttribute('aria-selected',b.dataset.view===next));document.querySelectorAll('.mtabs [data-mview]').forEach(b=>b.setAttribute('aria-selected',b.dataset.mview===next));document.querySelectorAll('.view').forEach(el=>el.hidden=el.id!=='v-'+next);if(next==='manuscript')loadPDF();if(window.innerWidth<=999)window.scrollTo({top:0,behavior:'smooth'})}
function setLog(next){log=next;document.querySelectorAll('[data-log]').forEach(b=>b.setAttribute('aria-selected',b.dataset.log===next));byId('thread').hidden=next!=='questions';byId('glog').hidden=next!=='guidance';byId('ask-form').hidden=next!=='questions';byId('guide-form').hidden=next!=='guidance';const pane=next==='questions'?byId('thread'):byId('glog');requestAnimationFrame(()=>pane.scrollTop=pane.scrollHeight);syncHeights()}
function loadPDF(){if(!lastData)return;const frame=byId('pdf-frame'),info=lastData.preview_info;if(info.available){const src=frame.dataset.src+'?v='+encodeURIComponent(info.modified||'');if(frame.src!==location.origin+src)frame.src=src}else frame.removeAttribute('src')}
function openManuscript(label=null){const hash=new URLSearchParams({request:crypto.randomUUID()});if(label)hash.set('label',label);const tab=window.open('/projects/'+encodeURIComponent(projectID)+'/manuscript-viewer#'+hash,'codex-prover-manuscript-'+projectID);if(tab)tab.focus();else toast('Allow this site to open the manuscript tab.',true)}
document.addEventListener('click',e=>{const a=e.target.closest('a');if(!a)return;const href=a.getAttribute('href')||'';if(href.startsWith('manuscript#')){e.preventDefault();const label=new URLSearchParams(href.split('#')[1]).get('label');if(label)openManuscript(label)}else if(a.id==='open-pdf'){e.preventDefault();openManuscript()}});
function timelineItem(label,t){return '<div class="event"><span class="ev">'+esc(label)+'<span class="when">'+esc(humanTime(t))+'</span></span></div>'}
function timeline(sessions,switches=[]){const out=[];(sessions||[]).forEach((s,i)=>{if(s.started)out.push({at:s.started,html:timelineItem('Session '+(i+1)+' started',s.started)});(s.events||[]).forEach(e=>{if(['paused','resumed','ended','interrupted'].includes(e.kind))out.push({at:e.at,html:timelineItem('Session '+(i+1)+' '+e.kind,e.at)})});if(s.ended&&!(s.events||[]).some(e=>['paused','interrupted'].includes(e.kind)&&Math.abs(e.at-s.ended)<2))out.push({at:s.ended,html:timelineItem('Session '+(i+1)+' ended',s.ended)})});for(const change of switches)out.push({at:change.at,html:timelineItem('Account switched. Context may be lost.',change.at)});return out}
function renderQuestions(d){
  const entries=timeline(d.sessions,d.project.account_switches),messages=d.messages||[];let current=null;
  for(const m of messages){
    if(m.role==='user'){if(current){entries.push(current);current=null}current={at:m.created,question:m,answers:[]}}
    else if(m.role==='assistant'){
      if(!current)current={at:m.created,question:null,answers:[]};
      current.answers.push(m)
    }
  }
  if(current)entries.push(current);
  (d.guidance||[]).forEach(g=>entries.push({at:g.created,html:'<div class="event"><span class="ev"><button type="button" class="evlink" data-guidance-ref="'+esc(g.id)+'">You sent guidance to the prover</button><span class="when">'+esc(humanTime(g.created))+'</span></span></div>'}));
  entries.sort((a,b)=>a.at-b.at);
  const html=entries.map(item=>{
    if(item.html)return item.html;
    let content='<div class="turn">';
    if(item.question)content+='<div class="msg-user prose">'+item.question.html+'</div>'+filesHTML(item.question.files);
    const answers=item.answers||[];
    if(answers.length>1){const notes=answers.slice(0,-1),first=notes[0].html.replace(/<[^>]*>/g,' ').replace(/\s+/g,' ').trim();
      content+='<div class="notes-wrap"><button type="button" class="notes-toggle" aria-expanded="false"><span class="chev"></span><span class="first">'+esc(first)+'</span>'+(notes.length>1?'<span class="count">+'+(notes.length-1)+' more</span>':'')+'<span class="openlabel">Hide working notes</span></button><div class="notes prose" hidden>'+notes.map(n=>n.html).join('')+'</div></div>'}
    if(answers.length)content+='<div class="answer prose">'+answers[answers.length-1].html+'</div>';
    else if(item.question&&d.discussion_busy)content+='<div class="pending">Reading the snapshot…</div>';
    return content+'</div>';
  }).join('');
  const changed=setHTML('thread',html,true);if(changed&&log==='questions')requestAnimationFrame(()=>{const e=byId('thread');e.scrollTop=e.scrollHeight});
}
function renderGuidance(d){
  const entries=timeline(d.sessions);let queued=0;
  (d.guidance||[]).forEach(g=>{if(g.state==='pending')queued++;
    const text=g.text.split(/\n\s*\n/).map(p=>'<p>'+esc(p).replace(/\n/g,'<br>')+'</p>').join('');
    let status='<span class="gstate'+(g.state==='pending'?' queued':'')+'">'+(g.state==='pending'?'Queued':g.state==='delivered'?'Delivered':g.state==='withdrawn'?'Withdrawn':g.state==='uncertain'?'Delivery unconfirmed':'Sending')+'</span>';
    if(g.state==='pending'){
      const state=d.project.state;
      status+='<span>'+(state==='running'||state==='finishing'?'Delivered at the prover’s next research turn.':state==='paused'?'Delivered when you resume.':'Delivered when the next session starts.')+'</span>';
      status+='<button type="button" class="linkbtn" data-guidance-edit="'+esc(g.id)+'">Edit</button><button type="button" class="linkbtn" data-guidance-withdraw="'+esc(g.id)+'">Withdraw</button><button type="button" class="linkbtn" data-guidance-now="'+esc(g.id)+'" title="Deliver to the lead now without waiting for the next turn"'+(!d.project.thread?' disabled':'')+'>Send now</button>';
    }else if(g.state==='uncertain')status+='<span>Delivery needs checking; this message will not be resent automatically.</span>';else if(g.delivered)status+='<span>'+esc(humanTime(g.delivered))+'</span>';
    entries.push({at:g.created,html:'<div class="gturn" id="g-'+esc(g.id)+'"><div class="msg-guide prose">'+text+'</div>'+filesHTML(g.files)+'<p class="gstatus">'+status+'</p></div>'});
  });
  byId('qbadge').hidden=!queued;byId('qbadge').textContent=queued+' queued';
  entries.sort((a,b)=>a.at-b.at);const changed=setHTML('glog',entries.map(e=>e.html).join(''),true);
  if(changed&&log==='guidance')requestAnimationFrame(()=>{const e=byId('glog');e.scrollTop=e.scrollHeight});
}
function syncSettings(d){
  const p=d.project,s=d.settings,active=['running','starting','finishing'].includes(p.state),paused=p.state==='paused'&&p.deadline>d.now;
  let note='Changes apply to the next session.';
  if(active)note='Pause the session to change these.';
  else if(paused)note=p.queue_run_id?'This queued session uses its scheduled models. Changes apply to your next manual session.':'Models and helper count apply when you resume. Session length applies next session. End the session to switch accounts.';
  byId('settings-note').textContent=note;
  for(const id of ['account','model','subagent_model','hours','helpers','lead_refresh_every','fresh_lead_next'])byId(id).disabled=active||(id==='account'&&paused);
  byId('save-settings').disabled=active;
  const account=p.selected_account||p.account||s.account;
  const opts=Object.entries(s.accounts||{}).map(([key,a])=>'<option value="'+esc(key)+'">'+esc(a.label||a.email||key.toUpperCase())+'</option>').join('');
  if(byId('account').dataset.options!==opts){byId('account').innerHTML=opts;byId('account').dataset.options=opts}
  if(!settingsReady||!byId('v-settings').contains(document.activeElement)){
    byId('account').value=account;byId('model').value=p.model;byId('subagent_model').value=p.subagent_model;byId('hours').value=p.hours;byId('helpers').value=p.helpers;byId('lead_refresh_every').value=p.lead_refresh_every??2;
  }
  if(!freshContextEdited)byId('fresh_lead_next').checked=d.lead_refresh_checked;
  settingsReady=true;
}
function renderMetrics(d){
  const m=d.metrics,p=d.project;
  const rows=[
    ['Research time',duration(m.research_seconds),'Project total: time with research agents working; overlapping agents count once.'],
    ['Agent working time',duration(m.agent_seconds),'Lead plus helpers and referee; overlapping agents count separately.'],
    ['Goal tokens',m.goal_tokens==null?'Not recorded':Number(m.goal_tokens).toLocaleString(),'Native /goal budget counter; excludes cached input.'],
    ['Helpers active',m.active_helpers+' of '+p.helpers+' now, '+m.average_helpers+' on average','Helper thread activity across this project.']
  ];
  setHTML('metrics',rows.map(row=>'<div class="st"><span class="k">'+esc(row[0])+'</span><span class="v">'+esc(row[1])+'</span><span class="help">'+esc(row[2])+'</span></div>').join(''));
}
function renderHeader(d){
  const p=d.project,control=d.session_control,btn=byId('session-action'),s=d.settings,account=(['running','starting','finishing'].includes(p.state)||(p.state==='paused'&&p.deadline>d.now)?p.account:p.selected_account)||p.account||s.account,a=(s.accounts||{})[account]||{},limit=(s.limits||{})[account]||{};
  if(!btn.classList.contains('is-pending')){btn.dataset.action=control.action;btn.textContent=control.label;btn.disabled=control.disabled;btn.classList.toggle('primary',control.action!=='pause')}
  const count=d.sessions.length;
  let label=p.interrupted?'Session interrupted':p.state==='draft'?'Draft, not started':p.state==='running'||p.state==='starting'?remaining(p.deadline)+' left in session '+count:p.state==='finishing'?'Finishing current turn':p.state==='paused'&&p.deadline>d.now?'Paused with '+remaining(p.deadline)+' left in session '+count:p.ended?'Last session ended '+humanTime(p.ended):p.state;
  byId('session-text').innerHTML=(['running','finishing'].includes(p.state)?'<span class="live" aria-hidden="true"></span>':'')+esc(label);
  byId('end-session').hidden=!(p.state==='paused'&&p.deadline>d.now);
  byId('meter-account').textContent=a.label||a.email||account.toUpperCase();
  byId('meter-value').textContent=limit.remaining==null?'—':limit.remaining+'%';
  byId('meter-fill').style.width=limit.remaining==null?'0%':Math.max(0,Math.min(100,limit.remaining))+'%';
  byId('meter-note').textContent=limit.resetsAt?'Resets in '+resetRemaining(limit.resetsAt):'No usage reading yet';
  const status=d.research_status||'open',words={open:'Open',in_review:'In review',partial:'Partial',resolved:'Resolved'};
  const halfFilled=status==='in_review'||status==='partial';
  byId('verdict').className='section verdict '+(status==='resolved'?'solved':halfFilled?'review':'unproved');
  byId('verdict-icon').textContent=status==='resolved'?'✓':halfFilled?'◐':'○';
  byId('verdict-text').textContent=words[status]||'Open';
  byId('reason').textContent=['error','blocked'].includes(p.state)?p.reason||'':'';
}
function renderManuscript(d){
  byId('manuscript-title').textContent=d.preview_info.title||'Manuscript';
  const p=d.project,info=d.preview_info;
  byId('preview-status').textContent=p.preview?.error?'Compilation error; research continues. '+p.preview.error:info.available?'Compiled '+humanTime(info.modified):'No compiled PDF yet.';
  byId('open-pdf').hidden=!info.available;byId('pages').hidden=!info.available;
  if(view==='manuscript')loadPDF();
}
async function refresh(){
  if(loading)return;loading=true;
  try{const response=await fetch('/api/projects/'+encodeURIComponent(projectID),{cache:'no-store'});if(!response.ok)throw Error('Project status unavailable');
    const d=await response.json();lastData=d;
    renderHeader(d);syncSettings(d);renderMetrics(d);renderManuscript(d);setHTML('progress',d.status_html||'No progress update was found.',true);
    renderQuestions(d);renderGuidance(d);
    byId('ask').disabled=!!(d.discussion_busy||sending);syncHeights();
  }catch(e){toast(e.message,true)}finally{loading=false}
}
async function act(action,body={},button=null,files=null){
  if(button)buttonPending(button);
  try{let request={method:'POST',headers:{'X-CSRF-Token':csrf}},data={request_id:crypto.randomUUID(),...body};
    if(files&&files.length){const form=new FormData();Object.entries(data).forEach(([k,v])=>form.append(k,v));for(const f of files)form.append('files',f);request.body=form}
    else{request.headers['Content-Type']='application/json';request.body=JSON.stringify(data)}
    const r=await fetch('/api/projects/'+encodeURIComponent(projectID)+'/'+action,request);
    const result=await r.json();if(!r.ok)throw Error(result.error||'Request failed');
    if(button)buttonDone(button,true);await refresh();return true;
  }catch(e){if(button)buttonDone(button,false);toast(e.message,true);return false}
}
function syncHeights(){const tabs=document.querySelector('.mtabs'),composer=log==='questions'?byId('ask-form'):byId('guide-form'),pane=log==='questions'?byId('thread'):byId('glog');const height=composer?.offsetHeight||96,old=parseFloat(app.style.getPropertyValue('--composer-h'))||height,delta=height-old,mobile=innerWidth<=999;const pinned=mobile?scrollY+innerHeight>=document.documentElement.scrollHeight-24:pane.scrollHeight-pane.clientHeight-pane.scrollTop<=Math.max(0,delta)+24;app.style.setProperty('--mtabs-h',(tabs?.offsetHeight||44)+'px');app.style.setProperty('--composer-h',height+'px');if(delta&&pinned)requestAnimationFrame(()=>{if(mobile&&app.dataset.mview==='messages')window.scrollTo(0,document.documentElement.scrollHeight);else if(!mobile)pane.scrollTop=pane.scrollHeight})}
function growInput(el){el.style.height='auto';const max=parseFloat(getComputedStyle(el).maxHeight);el.style.height=Math.min(el.scrollHeight,max)+'px';el.style.overflowY=el.scrollHeight>max?'auto':'hidden';syncHeights()}
function chips(which){const input=byId(which+'-files'),el=byId(which+'-chips');el.hidden=!input.files.length;el.innerHTML=Array.from(input.files).map((f,i)=>'<span class="chip"><span class="nm">'+esc(f.name)+'</span><span class="sz">'+Math.ceil(f.size/1024)+' KB</span><button type="button" class="chip-x" data-file-remove="'+which+':'+i+'" aria-label="Remove '+esc(f.name)+'">×</button></span>').join('');syncHeights()}
document.querySelectorAll('[data-view]').forEach(b=>b.addEventListener('click',()=>setView(b.dataset.view)));
document.querySelectorAll('.mtabs [data-mview]').forEach(b=>b.addEventListener('click',()=>{const x=b.dataset.mview;setView(x==='messages'?'overview':x);app.dataset.mview=x;document.querySelectorAll('.mtabs [data-mview]').forEach(t=>t.setAttribute('aria-selected',t===b));if(x==='messages')setLog(log)}));
document.querySelectorAll('[data-log]').forEach(b=>b.addEventListener('click',()=>setLog(b.dataset.log)));
byId('session-action').addEventListener('click',e=>act(e.currentTarget.dataset.action,{},e.currentTarget));
byId('end-session').addEventListener('click',e=>act('end_session',{},e.currentTarget));
byId('fresh_lead_next').addEventListener('change',()=>{freshContextEdited=true});
byId('save-settings').addEventListener('click',async e=>{
  const fields=['account','model','subagent_model','hours','helpers','lead_refresh_every'];
  const body=Object.fromEntries(fields.map(k=>[k,byId(k).value]));
  if(freshContextEdited)body.fresh_lead_next=byId('fresh_lead_next').checked;
  if(await act('settings',body,e.currentTarget))freshContextEdited=false;
});
byId('metrics-help').addEventListener('click',()=>{byId('metrics').classList.toggle('show-help');byId('metrics-help').textContent=byId('metrics').classList.contains('show-help')?'Hide explanations':'What these measure'});
byId('ask-form').addEventListener('submit',async e=>{e.preventDefault();if(sending)return;sending=true;const text=byId('question').value,files=Array.from(byId('ask-files').files);const ok=await act('discussion',{text},byId('ask'),files);if(ok){byId('question').value='';growInput(byId('question'));byId('ask-files').value='';chips('ask')}sending=false});
byId('guide-form').addEventListener('submit',async e=>{e.preventDefault();const text=byId('guidance').value,files=Array.from(byId('guide-files').files);const ok=await act('guidance',{text},byId('guide-send'),files);if(ok){byId('guidance').value='';growInput(byId('guidance'));byId('guide-files').value='';chips('guide');toast('Guidance queued')}});
document.querySelectorAll('[data-pick]').forEach(b=>b.addEventListener('click',()=>byId(b.dataset.pick+'-files').click()));
for(const name of ['ask','guide'])byId(name+'-files').addEventListener('change',()=>chips(name));
document.addEventListener('click',async e=>{const target=e.target.closest('[data-guidance-ref],[data-guidance-edit],[data-guidance-withdraw],[data-guidance-now],[data-file-remove],.notes-toggle');if(!target)return;
  if(target.classList.contains('notes-toggle')){const shown=target.getAttribute('aria-expanded')==='true';target.setAttribute('aria-expanded',String(!shown));target.nextElementSibling.hidden=shown;return}
  if(target.dataset.guidanceRef){setLog('guidance');app.dataset.mview='messages';setTimeout(()=>{const row=byId('g-'+target.dataset.guidanceRef);row?.scrollIntoView({block:'center',behavior:'smooth'});row?.classList.add('flash')},20)}
  if(target.dataset.guidanceEdit){const g=lastData.guidance.find(x=>x.id===target.dataset.guidanceEdit);if(!g)return;setLog('guidance');byId('guidance').value=g.text;growInput(byId('guidance'));byId('guidance').focus();byId('guide-send').dataset.edit=g.id;toast('Edit the guidance and queue it again')}
  if(target.dataset.guidanceWithdraw){if(await act('guidance_withdraw',{id:target.dataset.guidanceWithdraw},target))toast('Guidance withdrawn')}
  if(target.dataset.guidanceNow){if(await act('guidance_send_now',{id:target.dataset.guidanceNow},target))toast('Guidance delivered to the lead');else await refresh()}
  if(target.dataset.fileRemove){const [which,index]=target.dataset.fileRemove.split(':'),input=byId(which+'-files'),dt=new DataTransfer();Array.from(input.files).forEach((f,i)=>{if(i!==Number(index))dt.items.add(f)});input.files=dt.files;chips(which)}
});
for(const id of ['question','guidance']){const el=byId(id);el.addEventListener('input',()=>growInput(el));el.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();e.target.closest('form').requestSubmit()}});growInput(el)}
byId('guide-form').addEventListener('submit',async e=>{const id=byId('guide-send').dataset.edit;if(!id)return;e.preventDefault();e.stopImmediatePropagation();const ok=await act('guidance_edit',{id,text:byId('guidance').value},byId('guide-send'));if(ok){delete byId('guide-send').dataset.edit;byId('guidance').value='';growInput(byId('guidance'));toast('Guidance updated')}},true);
addEventListener('resize',syncHeights);
refresh();setInterval(refresh,5000);
