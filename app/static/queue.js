const csrf=document.querySelector('meta[name=csrf]').content,el=id=>document.getElementById(id),esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const date=t=>t?new Date(t*1000).toLocaleString(undefined,{weekday:'short',month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}):'Not available';
let queueData,loading=false;
function startLabel(a,d){
 if(!d.config.enabled)return 'Queue paused';
 if(a.stale)return 'Waiting for a fresh usage reading';
 if(!a.allowed||a.remaining===0)return 'Waiting for allowance';
 if(!a.eligible.length)return a.active?'Research in progress · no other projects ready':'No projects ready to run';
 if(a.due)return 'Ready to start when resources are available';
 return a.estimated_start?'Estimated start '+date(a.estimated_start):'Start estimate unavailable';
}
function activationLabel(a,d){
 if(!d.config.activation)return 'Reset activation off';
 const x=a.activation;
 if(x.state==='check_due')return 'Verification '+date(x.verify_due_at);
 if(x.state==='verified')return 'Reset clock verified';
 if(x.state==='unconfirmed')return 'Reset clock needs checking';
 if(['pending','submitting'].includes(x.state))return 'Activating reset clock…';
 return 'Reset activation '+date((x.reset||a.reset)?(x.reset||a.reset)+60:null);
}
async function post(body,button){if(button){button.disabled=true;button.classList.add('is-pending')}try{const r=await fetch('/api/queue',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},body:JSON.stringify(body)});const d=await r.json();if(!r.ok)throw Error(d.error||'Could not save');el('queue-notice').textContent='Saved';await refresh();}finally{if(button){button.disabled=false;button.classList.remove('is-pending')}}}
async function refresh(){if(loading)return;loading=true;try{const r=await fetch('/api/queue');if(!r.ok)throw Error('Queue status unavailable');const d=queueData=await r.json();
el('accounts').innerHTML=d.accounts.map(a=>'<article class="queue-account"><div class="queue-account-head"><h2>'+esc(accountLabels[a.account]?.label||a.account)+'</h2><span class="queue-allowance">'+esc(a.remaining??'—')+'<small>% left</small></span></div><div class="queue-usage-bar"><span style="width:'+Math.max(0,Math.min(100,a.remaining||0))+'%"></span></div><p class="queue-start">'+esc(startLabel(a,d))+'</p><dl class="queue-account-meta"><div><dt>Weekly reset</dt><dd>'+esc(date(a.reset))+'</dd></div><div><dt>Research</dt><dd>'+a.active+' active · ≈ '+a.rate+'% / hour</dd></div></dl><p class="queue-activation" title="'+esc(a.activation.reason||'A small request starts the reset clock; verification follows one hour later.')+'">'+esc(activationLabel(a,d))+'</p></article>').join('');
el('queue-count').textContent=d.entries.length+' project'+(d.entries.length===1?'':'s');
// Preserve unsaved edits across background polls, even after focus leaves a field.
if(!el('entries').dataset.dirty&&!el('entries').contains(document.activeElement))el('entries').innerHTML=d.entries.map(e=>'<form class="queue-entry" data-project="'+e.project+'"><div class="queue-entry-title"><a href="/projects/'+e.project+'">'+esc(e.title)+'</a><span class="queue-entry-state">'+(e.enabled?(e.remaining?'Round '+(e.next_round+1):'Allocation used'):'On hold')+'</span></div><label class="queue-field">Lead model<select name="model"><option value="gpt-6.1-sol" '+(e.model==='gpt-6.1-sol'?'selected':'')+'>Sol Max</option><option value="gpt-6-astra" '+(e.model==='gpt-6-astra'?'selected':'')+'>Astra Max</option></select></label><label class="queue-field">Sessions left<input name="remaining" type="number" min="0" max="1000" value="'+e.remaining+'"></label><label class="queue-field">Priority<input name="priority" type="number" value="'+e.priority+'"></label><div class="queue-entry-actions"><label class="queue-check"><input name="enabled" type="checkbox" '+(e.enabled?'checked':'')+'> Enabled</label><button class="btn sm">Save</button><button type="button" class="pbtn" data-remove="'+e.project+'" aria-label="Remove '+esc(e.title)+' from queue">Remove</button></div></form>').join('')||'<div class="queue-empty">No projects queued. Add a project below to schedule research.</div>';
el('history').innerHTML=d.history.map(h=>'<div class="queue-history-row"><a href="/projects/'+h.project+'">'+esc(h.title)+'</a><span>'+h.sessions_run+' session'+(h.sessions_run===1?'':'s')+' run</span></div>').join('')||'<div class="queue-empty">Completed and interrupted queue sessions will appear here.</div>';
el('runs').innerHTML=d.runs.map(r=>'<div class="queue-run"><a href="/projects/'+r.project+'">'+esc(d.entries.find(e=>e.project===r.project)?.title||d.history.find(h=>h.project===r.project)?.title||r.project)+'</a><span>'+esc(accountLabels[r.account]?.label||r.account)+' · '+esc(r.state)+'</span>'+(r.reason?'<p>'+esc(r.reason)+'</p>':'')+'</div>').join('')||'<p class="small muted queue-empty">No sessions yet.</p>';
}catch(e){el('queue-notice').textContent=e.message}finally{loading=false}}
el('entries').addEventListener('input',()=>el('entries').dataset.dirty='true');
document.addEventListener('submit',async e=>{if(!['queue-config','add-entry'].includes(e.target.id)&&!e.target.matches('.queue-entry'))return;e.preventDefault();const f=e.target,b=Object.fromEntries(new FormData(f));if(f.id==='queue-config'){b.action='config';b.enabled=f.elements.enabled.checked;b.activation=f.elements.activation.checked}else{b.project=f.dataset.project||b.project;b.enabled=f.elements.enabled?f.elements.enabled.checked:true}try{await post(b,e.submitter);delete el('entries').dataset.dirty;await refresh()}catch(x){el('queue-notice').textContent=x.message}});
document.addEventListener('click',async e=>{const b=e.target.closest('[data-remove]');if(b)try{await post({action:'remove',project:b.dataset.remove},b);delete el('entries').dataset.dirty;await refresh()}catch(x){el('queue-notice').textContent=x.message}});refresh();setInterval(refresh,15000);
