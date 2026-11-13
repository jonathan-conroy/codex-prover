const input=document.getElementById('np-files'),drop=document.getElementById('np-drop'),chips=document.getElementById('np-chips');
document.getElementById('np-pick').addEventListener('click',()=>input.click());
function updateFiles(){chips.hidden=!input.files.length;chips.replaceChildren(...Array.from(input.files).map((f,i)=>{const el=document.createElement('span');el.className='chip';const name=document.createElement('span');name.className='nm';name.textContent=f.name;const size=document.createElement('span');size.className='sz';size.textContent=Math.ceil(f.size/1024)+' KB';const button=document.createElement('button');button.type='button';button.className='chip-x';button.textContent='×';button.setAttribute('aria-label','Remove '+f.name);button.onclick=()=>{const dt=new DataTransfer();Array.from(input.files).forEach((file,n)=>{if(n!==i)dt.items.add(file)});input.files=dt.files;updateFiles()};el.append(name,size,button);return el}))}
input.addEventListener('change',updateFiles);
drop.addEventListener('dragover',e=>{e.preventDefault();drop.classList.add('over')});
drop.addEventListener('dragleave',()=>drop.classList.remove('over'));
drop.addEventListener('drop',e=>{e.preventDefault();drop.classList.remove('over');if(e.dataTransfer?.files){input.files=e.dataTransfer.files;updateFiles()}});
