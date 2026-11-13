// A small adapter around Mozilla's unmodified generic PDF.js viewer.
const project=document.body.dataset.project;
const viewer=document.getElementById('viewer'),notice=document.getElementById('notice');
let generation=0,version=null;
const ready=new Promise((resolve,reject)=>{
  viewer.addEventListener('load',async()=>{
    try{
      const app=viewer.contentWindow.PDFViewerApplication;
      await app.initializedPromise;
      const options=viewer.contentWindow.PDFViewerApplicationOptions;
      options.set('sidebarViewOnLoad',0);
      options.set('viewOnLoad',1);
      options.set('defaultZoomValue','page-width');
      options.set('enableScripting',false);
      resolve(app);
    }catch(error){reject(error)}
  },{once:true});
  viewer.src='/static/pdfjs/web/viewer.html?file=';
});
let queue=Promise.resolve();
function navigate(){
  const current=++generation,label=new URLSearchParams(location.hash.slice(1)).get('label');
  queue=queue.catch(()=>{}).then(async()=>{
    if(current!==generation)return;
    notice.hidden=true;
    const response=await fetch('/projects/'+encodeURIComponent(project)+'/manuscript-reference'+(label?'?label='+encodeURIComponent(label):''),{cache:'no-store'});
    const ref=await response.json();if(!response.ok)throw Error(ref.error);
    const app=await ready;if(current!==generation)return;
    if(version!==ref.modified){
      const initialized=new Promise(resolve=>app.eventBus.on('documentinit',resolve,{once:true}));
      await app.open({url:'/projects/'+encodeURIComponent(project)+'/pdf?v='+encodeURIComponent(ref.modified)});
      await initialized;version=ref.modified;
      app.viewsManager.close();
    }
    if(current!==generation)return;
    if(label)await app.pdfLinkService.goToDestination(ref.destination);
  }).catch(error=>{if(current===generation){notice.textContent=error.message;notice.hidden=false}});
}
addEventListener('hashchange',navigate);
navigate();
