/* Owned headless Chrome and generated-only loopback fixture. No shared browser. */
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const net = require('node:net');
const os = require('node:os');
const root = path.resolve(__dirname, '../..');
const artifacts = path.resolve(process.argv[2] || path.join(os.tmpdir(), 'design-evidence'));
const scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'design-evidence-runtime-'));
const chrome = process.env.CHROMIUM_BIN || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const pause = ms => new Promise(r => setTimeout(r, ms));
async function port() {
  const s = net.createServer(); await new Promise(r => s.listen(0,'127.0.0.1',r));
  const n = s.address().port; await new Promise(r => s.close(r)); return n;
}
async function poll(fn) {
  let last; for (let i=0;i<200;i++) {try {const result=await fn(); if(result)return result;} catch(e){last=e;} await pause(50);}
  throw last || new Error('Timed out');
}
class CDP {
  constructor(url) {
    this.id=0; this.pending=new Map(); this.errors=[]; this.socket=new WebSocket(url);
    this.ready=new Promise((res,rej)=>{this.socket.addEventListener('open',res);this.socket.addEventListener('error',rej);});
    this.socket.addEventListener('message',event=>{
      const m=JSON.parse(event.data);
      if(m.id){
        const p=this.pending.get(m.id);
        if(!p)return;
        clearTimeout(p.timer);
        this.pending.delete(m.id);
        m.error?p.reject(m.error):p.resolve(m.result);
      } else if(m.method==='Runtime.bindingCalled' && m.params.name==='sampleSubmit') {
        this.observed=JSON.parse(m.params.payload);
      } else if(m.method==='Fetch.requestPaused')this.held=m.params;
      else if(m.method==='Runtime.exceptionThrown')this.errors.push(m.params);
    });
  }
  async call(method,params={}) {
    await this.ready;
    const id=++this.id;
    const result=new Promise((resolve,reject)=>{
      const timer=setTimeout(()=>{this.pending.delete(id);reject(Error('CDP deadline: '+method));},10000);
      this.pending.set(id,{resolve,reject,timer});
    });
    this.socket.send(JSON.stringify({id,method,params}));
    return result;
  }
  async eval(expression) {const r=await this.call('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});if(r.exceptionDetails)throw new Error(JSON.stringify(r.exceptionDetails));return r.result.value;}
  async go(url) {await this.call('Page.navigate',{url}); await poll(()=>this.eval(`location.href===${JSON.stringify(url)} && document.readyState==='complete'`));}
  async hold(urlPattern) {
    this.held=null;
    await this.call('Fetch.enable',{patterns:[{urlPattern,requestStage:'Request'}]});
  }
  async release(fail=false) {
    const requestId=this.held.requestId;
    if(fail)await this.call('Fetch.failRequest',{requestId,errorReason:'Failed'});
    else await this.call('Fetch.continueRequest',{requestId});
    await this.call('Fetch.disable');
  }
  async click(selector) {
    const pos=await this.eval(`(()=>{const e=document.querySelector(${JSON.stringify(selector)}); if(!e)throw Error('Missing '+${JSON.stringify(selector)});e.scrollIntoView({block:'center',behavior:'instant'});const r=e.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2};})()`);
    await this.call('Input.dispatchMouseEvent',{type:'mousePressed',...pos,button:'left',clickCount:1});
    await this.call('Input.dispatchMouseEvent',{type:'mouseReleased',...pos,button:'left',clickCount:1});
  }
}
const fixture = String.raw`
import os,json
from pathlib import Path
root=Path(os.environ['EVIDENCE_RUNTIME'])
os.environ.update(DB_PATH=str(root/'fixture.sqlite'),DATA_DIR=str(root/'data'),STRICT_LOCAL_MODE='true',READ_ONLY='false',HOME_CURRENCY='CAD',API_TOKEN='',EMBEDDINGS_ENABLED='false',PLAID_ENABLED='false')
from app.config import Settings,get_settings
Settings.model_config['env_file']=None
get_settings.cache_clear()
from app.db import migrate,engine
migrate.init_db(os.environ['DB_PATH'])
from tests.test_design_evidence import seed_evidence
from tests.test_statement_reviews import _review,_parsed,_pdf
from tests.test_statement_source_view import _store,_good_pdf
from PIL import Image
receipt=root/'data'/'generated-receipt.png'
receipt.parent.mkdir(exist_ok=True)
Image.new('RGB',(240,510),'white').save(receipt)
ids=seed_evidence(os.environ['DB_PATH'],receipt_png=receipt.read_bytes())
blocked,unused=_review(os.environ['DB_PATH'],_parsed(),source_suffix='-blocked')
with engine.write_tx(os.environ['DB_PATH']) as conn:
 conn.execute("UPDATE accounts SET currency='USD' WHERE id=(SELECT account_id FROM statement_reviews WHERE source_document_id=?)",(blocked,))
(root/'data'/'blobs').mkdir(parents=True,exist_ok=True)
(root/'data'/'blobs'/'synthetic').write_bytes(_pdf())
(root/'data'/'blobs'/'synthetic-blocked').write_bytes(_pdf())
ids['blocked']=blocked
ids['source']=_store(os.environ['DB_PATH'],_good_pdf(),name='generated-source.pdf')
from app.web.app import create_app
app=create_app()
@app.get('/__fixture')
def manifest():return ids
import uvicorn
uvicorn.run(app,host='127.0.0.1',port=int(os.environ['EVIDENCE_PORT']),lifespan='off',log_level='warning')
`;
(async()=>{
 fs.mkdirSync(artifacts,{recursive:true});
 const serverPort=await port(), debugPort=await port(), base=`http://127.0.0.1:${serverPort}`;
 let server,browser,cdp; const logs=[];const checks=[];
 try {
  server=spawn(path.join(root,'.venv/bin/python'),['-c',fixture],{cwd:root,env:{...process.env,EVIDENCE_RUNTIME:scratch,EVIDENCE_PORT:String(serverPort)},stdio:['ignore','pipe','pipe']});
  server.stdout.on('data',d=>logs.push(String(d)));server.stderr.on('data',d=>logs.push(String(d)));
  const ids=await poll(async()=>{const r=await fetch(base+'/__fixture');return r.ok&&r.json();});
  browser=spawn(chrome,['--headless=new','--no-first-run','--no-default-browser-check','--disable-background-networking',`--user-data-dir=${scratch}/chrome`,`--remote-debugging-port=${debugPort}`,'about:blank'],{stdio:'ignore'});
  const targets=await poll(async()=>{const r=await fetch(`http://127.0.0.1:${debugPort}/json/list`);return r.ok&&r.json();});
  cdp=new CDP(targets.find(t=>t.type==='page').webSocketDebuggerUrl); await cdp.call('Page.enable');await cdp.call('Runtime.enable');
  const routes=[['review','/review'],['statement',`/review/statement/${ids.statement}`],['blocked',`/review/statement/${ids.blocked}`],['recon','/recon?month=2026-06'],['source',`/review/pdf/${ids.source}`]];
  await cdp.call('Network.enable');
  // Cache-key probe: keep the unversioned predecessor in the controlling worker's
  // cache through the first real visit to each preview, before bypassing it below.
  await cdp.go(base+'/upload');
  await poll(()=>cdp.eval('!!navigator.serviceWorker.controller'));
  const legacy='/static/evidence-lens.js';
  const marker='window.legacyLens = true;';
  const legacyStyle='/static/foundation/evidence.css';
  const oldStyle='.evidence-preview-image { display:block; width:100%; }';
  await cdp.eval(`(async()=>{
    const cache=await caches.open((await caches.keys())[0]);
    await cache.put('${legacy}',new Response('${marker}',{headers:{'Content-Type':'application/javascript'}}));
    await cache.put('${legacyStyle}',new Response('${oldStyle}',{headers:{'Content-Type':'text/css'}}));
  })()`);
  assert.equal(await cdp.eval(`fetch('${legacy}').then(r=>r.text())`),marker);
  assert.equal(await cdp.eval(`fetch('${legacyStyle}').then(r=>r.text())`),oldStyle);
  for(const [route,selector] of [['/review','.evidence-image'],[`/review/pdf/${ids.source}`,'.page-canvas']]) {
    await cdp.go(base+route);
    assert(await cdp.eval('!!navigator.serviceWorker.controller'));
    assert.equal(await cdp.eval('!!window.legacyLens'),false,route);
    assert.equal(await cdp.eval(`caches.match('${legacy}').then(r=>r.text())`),marker);
    assert.equal(await cdp.eval(`caches.match('${legacyStyle}').then(r=>r.text())`),oldStyle);
    const previewHeight=`document.querySelector('${selector}').getBoundingClientRect().height`;
    const before=await cdp.eval(previewHeight);
    assert(before>0,route);
    assert(await cdp.eval(`new Promise(resolve=>{
      const preview=document.querySelector('${selector}');
      const img=preview.querySelector('img');
      img.addEventListener('error',()=>resolve(img.getAttribute('aria-busy')==='false' &&
        preview.querySelector('[role=status]').checkVisibility()),{once:true});
      img.src='/missing-preview.png';
    })`),route);
    assert.equal(await cdp.eval(`getComputedStyle(document.querySelector('${selector} [role=status]')).position`),'absolute',route);
    assert.equal(await cdp.eval(previewHeight),before,route);
  }
  await cdp.call('Network.setBypassServiceWorker',{bypass:true});
  await cdp.call('Network.setCacheDisabled',{cacheDisabled:true});
  await cdp.call('Emulation.setDeviceMetricsOverride',{width:390,height:1000,deviceScaleFactor:1,mobile:false});
  await cdp.call('Runtime.addBinding',{name:'sampleSubmit'});
  async function heldSubmit(path,selector,neighbor) {
    await cdp.hold(base+path);
    const boxes=`[${JSON.stringify(selector)},${JSON.stringify(neighbor)}].map(selector=>{
      const node=document.querySelector(selector),rect=node.getBoundingClientRect();
      return [node.textContent.trim(),rect.x+scrollX,rect.y+scrollY,rect.width,rect.height];
    })`;
    const before=await cdp.eval(boxes);
    assert(before.every(box=>box[3]>0 && box[4]>=44));
    cdp.observed=null;
    // Chrome may defer Runtime.evaluate once navigation starts. Publish the
    // painted observation from the departing document while the POST is held.
    await cdp.eval(`navigation.addEventListener('navigate',()=>requestAnimationFrame(()=>{
      const submitter=document.querySelector(${JSON.stringify(selector)});
      sampleSubmit(JSON.stringify({pending:submitter.matches('[data-fn-motion=pending][aria-busy=true]'),
        count:document.querySelectorAll('main [data-fn-motion]').length, boxes:${boxes}}));
    }),{once:true})`);
    await cdp.click(selector);
    const {request}=await poll(()=>cdp.held);
    assert.equal(request.method,'POST');
    assert.equal(request.url,base+path);
    const observed=await poll(()=>cdp.observed);
    assert.equal(observed.pending,true,JSON.stringify(observed));
    assert.equal(observed.count,1);
    assert.deepEqual(observed.boxes,before,'Pending changed button or neighbor bounds');
    await cdp.release();
  }
  const receiptPath=base+`/review/doc/${ids.receipt}/file?*`;
  const previewBox=`[...document.querySelectorAll('.evidence-preview-image,.resolution-review-form')].map(node=>{
    const {x,y,width,height}=node.getBoundingClientRect();return [x,y,width,height];})`;
  for(const fail of [false,true]) {
    await cdp.hold(receiptPath);
    await cdp.call('Page.navigate',{url:base+'/review'});
    await poll(()=>cdp.held && cdp.eval(`document.readyState==='interactive' && !!document.querySelector('.resolution-review-form') && !document.querySelector('.evidence-preview-image').complete`));
    const before=await cdp.eval(previewBox);
    assert.equal(before.length,2);
    await cdp.release(fail);
    await poll(()=>cdp.eval(`document.readyState==='complete' && document.querySelector('.evidence-preview-image').complete`));
    assert.equal(await cdp.eval(`document.querySelector('.evidence-preview-image').naturalWidth`),fail?0:240);
    assert.deepEqual(await cdp.eval(previewBox),before,'Receipt decode moved the review form');
    assert.equal(await cdp.eval(`document.querySelector('.evidence-preview [role=status]').checkVisibility()`),fail);
    assert.equal(await cdp.eval(`!!document.querySelector('[data-fn-motion=accepted]')`),false);
  }
  for(const width of [1440,768,320,390]) for(const theme of ['light','dark']) {
   await cdp.call('Emulation.setDeviceMetricsOverride',{width,height:1000,deviceScaleFactor:1,mobile:false});
   for(const [name,route] of routes){
    await cdp.go(base+route);
    await cdp.eval(`document.documentElement.setAttribute('data-bs-theme','${theme}')`);
    await pause(200);
    const geometry=await cdp.eval(`(()=>{const main=document.querySelector('main'),h=document.querySelector('h1');return {width:innerWidth,scroll:document.documentElement.scrollWidth,main:main.getBoundingClientRect().left,heading:h.getBoundingClientRect().left,legacy:!!document.querySelector('link[href="/static/app.css"]'),controls:[...document.querySelectorAll('.evidence-workspace button,.evidence-workspace select,.evidence-workspace summary')].filter(e=>e.getBoundingClientRect().height).map(e=>({text:e.textContent.trim().slice(0,50),height:e.getBoundingClientRect().height})),labels:[...document.querySelectorAll('.evidence-workspace input:not([type=hidden]),.evidence-workspace select,.evidence-workspace textarea')].filter(e=>e.getBoundingClientRect().height).every(e=>e.labels.length>0)}})()`);
    if(geometry.scroll>width+1) { console.log(await cdp.eval('[...document.querySelectorAll("body *")].filter(e=>e.getBoundingClientRect().right>innerWidth && !e.closest("table")).map(e=>({tag:e.tagName,cls:e.className,x:e.getBoundingClientRect().x,right:e.getBoundingClientRect().right,width:e.getBoundingClientRect().width,overflow:getComputedStyle(e).overflowX,scroll:e.scrollWidth})).slice(0,40)')); console.log(await cdp.eval('[...document.querySelectorAll(".fn-table-wrap")].map(e=>({w:e.clientWidth,s:e.scrollWidth,x:e.getBoundingClientRect().x,ov:getComputedStyle(e).overflowX}))')); const debug=await cdp.call('Page.captureScreenshot',{format:'png'});fs.writeFileSync(path.join(artifacts,'overflow.png'),Buffer.from(debug.data,'base64')); }
    assert(geometry.scroll<=width+1,JSON.stringify({name,width,...geometry}));assert.equal(geometry.heading,geometry.main);assert.equal(geometry.legacy,false);assert.equal(geometry.labels,true);
    assert(geometry.controls.every(c=>c.height>=47),JSON.stringify(geometry.controls));
    if(name==='recon') {
      assert(await cdp.eval(`(()=>{
        const table=document.querySelector('.evidence-candidates'), range=document.createRange();
        range.selectNodeContents(table.caption);
        return range.getClientRects().length===1 && [...table.rows[1].cells].every(cell=>cell.dataset.label);
      })()`),'Candidate caption wraps or a mobile field is unlabeled');
    }
    const buttonColor=await cdp.eval('(()=>{const e=document.querySelector(".evidence-workspace .btn-outline-secondary");return e&&({color:getComputedStyle(e).color,opacity:getComputedStyle(e).opacity});})()');
    if(buttonColor)assert.equal(buttonColor.opacity,'1');
    const screenshot=await cdp.call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});fs.writeFileSync(path.join(artifacts,`${name}-${width}-${theme}.png`),Buffer.from(screenshot.data,'base64'));
    checks.push({name,width,theme,...geometry});
   }
  }
  await cdp.go(base+'/review');
  await heldSubmit(`/review/${ids.extraction}/preview-purchases`,
    '.resolution-review-form [formaction]', '.resolution-review-form .btn-finn');
  await poll(()=>cdp.eval(`location.pathname.endsWith('/preview-purchases') && document.readyState==='complete'`));
  assert(await cdp.eval(`document.body.innerText.includes('Nothing saved.') && !document.querySelector('[data-fn-motion=accepted]')`));
  await cdp.go(base+'/review');
  assert(await cdp.eval(`document.querySelector('.resolution-review-form [name=total]').value==='12.34'`));
  // Scrolled working controls, not just page headers.
  for(const [name,route,selector] of [
    ['statement-editor',`/review/statement/${ids.statement}`,'.statement-metadata'],
    ['statement-row',`/review/statement/${ids.statement}`,'.statement-rows'],
    ['candidate','/recon?month=2026-06','.evidence-candidates'],
    ['receipt-editor','/review','.resolution-review-form']]) {
    await cdp.go(base+route);
    await cdp.eval(`document.querySelector(${JSON.stringify(selector)}).scrollIntoView({block:'start',behavior:'instant'})`);
    const shot=await cdp.call('Page.captureScreenshot',{format:'png'});
    fs.writeFileSync(path.join(artifacts,`${name}-390.png`),Buffer.from(shot.data,'base64'));
  }
  for(const width of [390,320]) {
    await cdp.call('Emulation.setDeviceMetricsOverride',{width,height:1000,deviceScaleFactor:1,mobile:false});
    await cdp.go(base+`/review/statement/${ids.statement}`);
    await cdp.eval('document.documentElement.style.fontSize="200%"');
    const geometry=await cdp.eval('({scroll:document.documentElement.scrollWidth,body:getComputedStyle(document.body).fontSize})');
    assert.equal(geometry.body,'30px');assert(geometry.scroll<=width+1,JSON.stringify({width,...geometry}));
  }
  await cdp.call('Emulation.setDeviceMetricsOverride',{width:390,height:1000,deviceScaleFactor:1,mobile:false});
  await cdp.go(base+`/review/statement/${ids.statement}`);
  // Sample the mounted row and its following form in layout coordinates.
  await cdp.eval(`(()=>{
    const row=document.querySelector('.statement-row-tools details');
    const sibling=row.nextElementSibling;
    const measure=()=>[row.getBoundingClientRect().height,sibling.getBoundingClientRect().top+scrollY];
    row.querySelector('summary').addEventListener('click',()=>{
      const samples=[measure()];
      window.fold=new Promise(resolve=>requestAnimationFrame(function frame(){
        samples.push(measure());
        if(row.getAnimations().length)requestAnimationFrame(frame);
        else resolve(samples);
      }));
    });
  })()`);
  for(const open of [true,false]) {
    await cdp.click('.statement-row-tools summary');
    const samples=await cdp.eval('window.fold');
    const [start,top]=samples[0], [end,bottom]=samples.at(-1);
    assert(open ? start<end : start>end);
    assert(samples.some(([height,y])=>height>Math.min(start,end) && height<Math.max(start,end)
      && y>Math.min(top,bottom) && y<Math.max(top,bottom)),JSON.stringify(samples));
    assert.equal(await cdp.eval('document.querySelector(".statement-row-tools details").open'),open);
  }
  await cdp.call('Emulation.setEmulatedMedia',{features:[{name:'prefers-reduced-motion',value:'reduce'}]});
  await cdp.click('.statement-row-tools summary');
  assert.equal((await cdp.eval('window.fold')).length,2);
  assert(await cdp.eval('document.querySelector(".statement-row-tools details").open'));
  await cdp.call('Emulation.setEmulatedMedia',{features:[]});
  assert(await cdp.eval('document.querySelector(".statement-row-form [name=expected_line_revision]").value === "1"'));
  for (const width of [1200,390]) {
    await cdp.call('Emulation.setDeviceMetricsOverride',{width,height:1000,deviceScaleFactor:1,mobile:false});
    assert(await cdp.eval(`(()=>{
      const row=document.querySelector('.statement-row:has(details[open])');
      const box=sel=>row.querySelector(sel).getBoundingClientRect();
      const form=row.querySelector('.statement-row-form');
      return Math.abs(box('.statement-row-summary strong').left-box('[name=source_page]').left)<1 &&
        (innerWidth<768 || Math.abs(box('.statement-row-amount').right-box('[name=posted_on]').right)<1) &&
        getComputedStyle(form).backgroundColor!==getComputedStyle(document.body).backgroundColor &&
        document.documentElement.scrollWidth<=innerWidth;
    })()`),`statement correction at ${width}`);
  }
  await cdp.go(base+`/review/statement/${ids.blocked}`);assert(await cdp.eval('document.querySelector(".statement-approval-form button").disabled'));
  await cdp.hold(base+`/review/pdf/${ids.source}/page/0.png`);
  await cdp.call('Page.navigate',{url:base+`/review/pdf/${ids.source}#row-2`});
  await poll(()=>cdp.held && cdp.eval(`document.querySelector('#row-2')?.classList.contains('is-active')`));
  const pageGeometry=`['.page-canvas','.page-canvas img','#region-2-0'].map(selector=>{
    const node=document.querySelector(selector);return [node.offsetLeft,node.offsetTop,node.offsetWidth,node.offsetHeight];
  })`;
  const reserved=await cdp.eval(pageGeometry);
  assert(reserved.every(box=>box[2]>0 && box[3]>0));
  await cdp.release();
  await poll(()=>cdp.eval(`document.readyState==='complete' && document.querySelector('.page-canvas img').naturalWidth>0`));
  assert.deepEqual(await cdp.eval(pageGeometry),reserved);
  assert(await cdp.eval('document.querySelector("#row-2").classList.contains("is-active")'));
  await cdp.click('#row-1');assert(await cdp.eval('document.querySelector("#region-1-0").classList.contains("is-active")'));
  await cdp.call('Input.dispatchKeyEvent',{type:'keyDown',key:'ArrowDown',code:'ArrowDown'});await cdp.call('Input.dispatchKeyEvent',{type:'keyUp',key:'ArrowDown',code:'ArrowDown'});
  assert(await cdp.eval('document.activeElement.id === "row-2"'));
  await cdp.go(base+'/recon?month=2026-06');
  await heldSubmit(`/recon/line/${ids.negative_line}/confirm`,
    `form[action="/recon/line/${ids.negative_line}/confirm"] button`,
    `form[action="/recon/line/${ids.negative_line}/promote"] button`);
  await poll(()=>cdp.eval(`document.readyState==='complete' && !document.querySelector('form[action="/recon/line/${ids.negative_line}/confirm"]')`));
  // Use the real native POST form with its server-supplied month and flow guard.
  await cdp.go(base+'/recon?month=2026-06');
  await cdp.click(`form[action="/recon/line/${ids.positive_line}/promote"] button`);
  await poll(()=>cdp.eval('document.readyState === "complete" && !!document.querySelector("[action$=accept-classification]")'));
  const action=await cdp.eval('document.querySelector("[action$=accept-classification]").getAttribute("action")');
  await cdp.click(`form[action="${action}"] button`);
  await poll(()=>cdp.eval('document.readyState === "complete" && !!document.querySelector("[action$=undo]")'));
  assert(await cdp.eval('document.querySelector("[action$=undo] [name=evidence_fingerprint]").value.length > 0'));
  // Readback proves acceptance. Exact Undo POST is covered in Python using the rendered authority.
  assert.equal(cdp.errors.length,0,JSON.stringify(cdp.errors));
  const report={checks,interactions:['predecessor cache receipt and source errors','receipt decode','receipt error','pending receipt preview and neutral return','pending candidate geometry','edit-row collapse','reduced-motion open','edit-row disclosure','hard-blocked approval disabled','PDF reserved region geometry','source deep link','row/source paired pointer selection','ArrowDown source navigation','native candidate confirmation','native unknown-credit promotion','native accounting acceptance and resolved readback'],scaledText:{widths:[390,320],body:'30px',pageOverflow:false},runtimeErrors:cdp.errors};
  fs.writeFileSync(path.join(artifacts,'browser-report.json'),JSON.stringify(report,null,2));
  console.log(JSON.stringify({renders:checks.length,interactions:report.interactions.length,runtimeErrors:0}));
 } finally {
  if(cdp)cdp.socket.close();
  for(const process of [browser,server]) if(process && process.exitCode===null){process.kill('SIGTERM');await Promise.race([new Promise(r=>process.once('exit',r)),pause(3000)]);if(process.exitCode===null)process.kill('SIGKILL');}
  fs.writeFileSync(path.join(artifacts,'fixture.log'),logs.join(''));
  fs.rmSync(scratch,{recursive:true,force:true});
 }
})().catch(e=>{console.error(e);process.exitCode=1;});
