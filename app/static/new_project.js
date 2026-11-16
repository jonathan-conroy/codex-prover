const input=document.getElementById('np-files'),drop=document.getElementById('np-drop'),chips=document.getElementById('np-chips');
let selectedFiles=[];
document.getElementById('np-pick').addEventListener('click',()=>input.click());
function updateFiles(){
  const transfer=new DataTransfer();
  selectedFiles.forEach(file=>transfer.items.add(file));
  input.files=transfer.files;
  chips.hidden=!selectedFiles.length;
  chips.replaceChildren(...selectedFiles.map((file,index)=>{
    const el=document.createElement('span');el.className='chip';
    const name=document.createElement('span');name.className='nm';name.textContent=file.name;
    const size=document.createElement('span');size.className='sz';size.textContent=Math.ceil(file.size/1024)+' KB';
    const button=document.createElement('button');button.type='button';button.className='chip-x';button.textContent='×';
    button.setAttribute('aria-label','Remove '+file.name);
    button.onclick=()=>{selectedFiles.splice(index,1);updateFiles()};
    el.append(name,size,button);return el;
  }));
}
function addFiles(files){selectedFiles.push(...files);updateFiles()}
input.addEventListener('change',()=>addFiles(input.files));
drop.addEventListener('dragover',e=>{e.preventDefault();drop.classList.add('over')});
drop.addEventListener('dragleave',()=>drop.classList.remove('over'));
drop.addEventListener('drop',e=>{e.preventDefault();drop.classList.remove('over');if(e.dataTransfer?.files)addFiles(e.dataTransfer.files)});
