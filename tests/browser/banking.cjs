/* Generated canonical banking journey; actual app factory, no provider egress. */
'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),net=require('node:net');
const {spawn}=require('node:child_process');
const pause=ms=>new Promise(r=>setTimeout(r,ms));
async function port(){const s=net.createServer();await new Promise(r=>s.listen(0,'127.0.0.1',r));const p=s.address().port;await new Promise(r=>s.close(r));return p;}
class CDP{
 constructor(url){this.id=0;this.pending=new Map();this.listeners=[];this.ws=new WebSocket(url);this.ready=new Promise((r,j)=>{this.ws.onopen=r;this.ws.onerror=j;});this.ws.onmessage=e=>{const m=JSON.parse(e.data);if(m.id){const p=this.pending.get(m.id);this.pending.delete(m.id);if(!p)return;m.error?p.reject(Error(m.error.message)):p.resolve(m.result);}else this.listeners.forEach(f=>f(m));};}
 async call(method,params={}){await this.ready;const id=++this.id;return new Promise((resolve,reject)=>{const timer=setTimeout(()=>{this.pending.delete(id);reject(Error('CDP deadline '+method));},15000);this.pending.set(id,{resolve:r=>{clearTimeout(timer);resolve(r);},reject:e=>{clearTimeout(timer);reject(e);}});this.ws.send(JSON.stringify({id,method,params}));});}
 close(){for(const p of this.pending.values())p.reject(Error('Harness closing'));this.pending.clear();this.ws.close();}
 async eval(expression){const r=await this.call('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true});if(r.exceptionDetails)throw Error(JSON.stringify(r.exceptionDetails));return r.result.value;}
 async until(expression){for(let i=0;i<160;i++){if(await this.eval(expression))return;await pause(50);}throw Error('Timeout '+expression+' '+await this.eval('document.body.innerText'));}
}
async function main(){
 const root=fs.mkdtempSync(path.join(process.env.TMPDIR||os.tmpdir(),'banking-browser-'));console.log('ARTIFACTS '+root);
 const p=await port(),debug=await port(),base=`http://127.0.0.1:${p}`;
 const code='import sys;from pathlib import Path;import uvicorn;from tests.browser.banking_fixture import generated_banking;uvicorn.run(generated_banking(Path(sys.argv[1]),sys.argv[2]),host="127.0.0.1",port=int(sys.argv[3]),lifespan="off",log_level="warning",access_log=False)';
 const server=spawn(path.resolve('.venv/bin/python'),['-c',code,path.join(root,'data'),base,String(p)],{env:{PATH:process.env.PATH,PYTHONPATH:process.cwd(),TMPDIR:root,STRICT_LOCAL_MODE:'true'},stdio:['ignore','ignore','pipe']});let stderr='';server.stderr.on('data',d=>stderr+=d);
 const chrome=spawn(process.env.CHROMIUM_BIN||'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',['--headless=new','--disable-gpu','--no-first-run','--no-default-browser-check','--disable-background-networking',`--remote-debugging-port=${debug}`,`--user-data-dir=${path.join(root,'chrome')}`,'about:blank'],{stdio:'ignore'});
 let c,hostedCdp;const cases=[],external=[],errors=[],httpErrors=[],interceptionErrors=[],interceptions=new Set();
 function intercept(client,method,params){const work=client.call(method,params).catch(e=>interceptionErrors.push({method,error:e.message})).finally(()=>interceptions.delete(work));interceptions.add(work);}
 async function settleInterceptions(){while(interceptions.size)await Promise.all([...interceptions]);}
 async function drain(client){await settleInterceptions();await client.call('Fetch.disable');await Promise.all([...interceptions]);}
 try{
  let targets;
  for(let i=0;i<150;i++){try{targets=await(await fetch(`http://127.0.0.1:${debug}/json/list`)).json();await fetch(base+'/__banking_fixture').then(r=>r.json());break;}catch{}if(server.exitCode!==null)throw Error(stderr);await pause(100);}
  assert.ok(targets,stderr);c=new CDP(targets.find(t=>t.type==='page').webSocketDebuggerUrl);
  await c.call('Page.enable');await c.call('Runtime.enable');await c.call('Network.enable');await c.call('Network.setBypassServiceWorker',{bypass:true});
  c.listeners.push(m=>{if(m.method==='Runtime.exceptionThrown')errors.push(m.params.exceptionDetails.text);if(m.method==='Network.responseReceived'&&m.params.response.status>=400)httpErrors.push({requestId:m.params.requestId,status:m.params.response.status,url:m.params.response.url});if(m.method==='Fetch.requestPaused'){const q=m.params,url=q.request.url;if(/^https?:/.test(url)&&!url.startsWith(base+'/')){external.push(url);intercept(c,'Fetch.failRequest',{requestId:q.requestId,errorReason:'BlockedByClient'});}else intercept(c,'Fetch.continueRequest',{requestId:q.requestId});}});
  await c.call('Fetch.enable',{patterns:[{urlPattern:'*',requestStage:'Request'}]});
  async function visit(route){await settleInterceptions();await c.call('Page.navigate',{url:base+route});await c.until(`location.pathname===${JSON.stringify(route.split('?')[0])}&&document.readyState==='complete'&&!!document.querySelector('h1')`);}
  async function click(selector){
   const box=await point(selector);
   await c.call('Input.dispatchMouseEvent',{type:'mousePressed',button:'left',clickCount:1,...box});
   await c.call('Input.dispatchMouseEvent',{type:'mouseReleased',button:'left',clickCount:1,...box});
   return box;
  }
  async function point(selector){
   await c.eval(`new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))`);
   await c.eval(`Promise.allSettled(document.getAnimations().filter(a=>a.id==='fn-presence').map(a=>a.finished))`);
   await c.eval(`new Promise(resolve=>{const e=document.querySelector(${JSON.stringify(selector)});if(!e)throw Error('Missing control');e.scrollIntoView({block:'center',behavior:'instant'});requestAnimationFrame(()=>requestAnimationFrame(resolve));})`);
   return c.eval(`(()=>{const e=document.querySelector(${JSON.stringify(selector)});const r=e.getBoundingClientRect();if(r.width===0||r.height===0)throw Error('Hidden control');const x=r.x+r.width/2,y=r.y+r.height/2;const hit=document.elementFromPoint(x,y);if(!e.contains(hit))throw Error('Control covered');return{x,y};})()`);
  }
  async function set(selector,value){await c.eval(`(()=>{const e=document.querySelector(${JSON.stringify(selector)});e.value=${JSON.stringify(value)};e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));})()`);}
  await fetch(base+'/__banking_fixture/setup/local_only',{method:'POST'});
  await visit('/connections');

  const onboarding='[data-household-onboarding]';
  async function settled(){await c.until(`document.querySelector('${onboarding}')?.dataset.lastOperation==='settled'&&!document.querySelector('${onboarding}').hasAttribute('aria-busy')`);}
  async function capture(name){const image=await c.call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});fs.writeFileSync(path.join(root,name+'.png'),Buffer.from(image.data,'base64'));}
  const schedules=require('./banking_schedule.cjs')({c,base,root,cases,visit,click,set,settled,capture,pause});
  const empty=await c.eval('document.body.innerText');assert.ok(empty.includes('Add yourself'));assert.ok(!empty.includes('Sample Member'));assert.equal((await(await fetch(base+'/__banking_fixture')).json()).members,0);
  for(const theme of ['light','dark'])for(const width of [320,390,768,1440]){
   await c.call('Emulation.setDeviceMetricsOverride',{width,height:844,deviceScaleFactor:1,mobile:width<500});
   await set('[data-theme-select]',theme);
   const geometry=await c.eval('({scroll:document.documentElement.scrollWidth,width:innerWidth})');assert.ok(geometry.scroll<=width+1,JSON.stringify(geometry));await capture(`empty-${width}-${theme}`);
  }
  for(const name of ['Generated Alex','Generated Blair']){await set('#member-name',name);await click('form[data-form="member-add"] button');await c.until(`document.readyState==='complete'&&!!document.querySelector('[data-onboarding-ready="true"]')&&document.querySelector('#member-name')?.value===''&&document.body.innerText.includes(${JSON.stringify(name)})&&document.querySelector('[data-household-onboarding]').dataset.lastOperation==='settled'`);}
  const household=await(await fetch(base+'/__banking_fixture')).json();assert.equal(household.members,2);assert.deepEqual(household.dispatched,[]);
  const manifest=async()=> (await fetch(base+'/__banking_fixture')).json();
  async function heldRead(){
   for(let attempt=0;attempt<120;attempt++){
    const state=await manifest();
    if(state.failures.read_waiting)return state;
    await pause(25);
   }
   throw Error('Held read boundary not reached');
  }
  async function editNames([a,b]){
   const writes=[];
   c.listeners.push(({method,params})=>{
    if(method!=='Network.requestWillBeSent')return;
    const request=params.request;
    if(request.url.startsWith(base+'/connections/data/member/'))writes.push([request.method,request.url,request.postData]);
   });
   const write=(person,name)=>['POST',base+'/connections/data/member/'+person.id,JSON.stringify({name})];
   const trigger=person=>`#edit-member-${person.id}`;
   const editor=person=>`#member-editor-${person.id}`;
   const type=text=>c.call('Input.insertText',{text});
   async function tap(selector,screen){
    const box=await point(selector);
    if(screen)await capture(screen);
    await c.call('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[box]});
    await c.call('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
   }
   async function press(key,windowsVirtualKeyCode,modifiers=0){
    const event={key,code:key,windowsVirtualKeyCode,modifiers};
    const down=key==='Enter'?{type:'keyDown',text:'\r',unmodifiedText:'\r',nativeVirtualKeyCode:36,...event}:{type:'rawKeyDown',...event};
    await c.call('Input.dispatchKeyEvent',down);
    if(key==='Enter')await c.call('Input.dispatchKeyEvent',{...down,autoRepeat:true});
    await c.call('Input.dispatchKeyEvent',{type:'keyUp',...event});
   }
   async function closed(person){
    assert.deepEqual(await c.eval(`(() => {
     const button=document.querySelector('${trigger(person)}'),form=document.querySelector('${editor(person)}');
     return [button===document.activeElement,button.innerText,button.getAttribute('aria-expanded'),form.checkVisibility(),form.elements.name.value,form.querySelector('[data-save]').disabled];
    })()`),[true,person.name,'false',false,person.name,true]);
   }
   await schedules.viewport(320);
   await c.call('Emulation.setTouchEmulationEnabled',{enabled:true});
   assert.equal(await c.eval(`document.querySelector('${trigger(b)}').getAttribute('aria-label')`),'Edit name for '+b.name);
   await tap(`#member-${b.id}-title`,'member-before-tap');
   assert.deepEqual(await c.eval(`[document.activeElement.id,document.activeElement.selectionStart,document.activeElement.selectionEnd]`),
    [`member-name-${b.id}`,0,b.name.length],'one tap on the displayed name selects its whole field');
   assert.ok(await c.eval(`document.querySelector('${editor(b)} [data-save]').disabled`));
   assert.equal(await c.eval(`getComputedStyle(document.querySelector('${trigger(b)} .fn-edit-text')).textDecorationLine`),'none');
   await press('Enter',13);
   await type('   ');
   assert.ok(await c.eval(`document.querySelector('${editor(b)} [data-save]').disabled`));
   await tap(trigger(b));await type(b.name);
   assert.ok(await c.eval(`document.querySelector('${editor(b)} [data-save]').disabled`));
   await tap(trigger(b));
   await type('Generated draft');
   await press('Tab',9);
   assert.ok(await c.eval(`document.activeElement.matches('${editor(b)} [data-save]:enabled')`));
   await press('Escape',27);
   await closed(b);
   assert.deepEqual(writes,[],'opening, holding Enter, blur and Escape do not submit');
   assert.deepEqual((await manifest()).people,[a,b]);
   const renamedB={...b,name:'Generated Blake'};
   await tap(trigger(b));
   await type(renamedB.name);
   await tap(editor(b)+' [data-save]','member-edit-320');await settled();
   await closed(renamedB);
   assert.deepEqual((await manifest()).people,[a,renamedB]);
   await c.call('Emulation.setTouchEmulationEnabled',{enabled:false});
   await schedules.viewport(1440);
   await press('Enter',13);
   await type('Neighbor draft');
   await press('Tab',9,8); // Shift+Tab back to the name with a dirty field.
   assert.ok(await c.eval(`document.activeElement.matches('${trigger(b)}:focus-visible') && getComputedStyle(document.activeElement).outlineStyle!=='none'`));
   await press('Enter',13);
   assert.equal(await c.eval('document.activeElement.value'),'Neighbor draft');
   const box=await click(trigger(a));
   assert.deepEqual(await c.eval(`[document.activeElement.id,document.activeElement.selectionStart,document.activeElement.selectionEnd]`),[`member-name-${a.id}`,0,a.name.length]);
   for(const type of ['mousePressed','mouseReleased'])await c.call('Input.dispatchMouseEvent',{type,button:'left',clickCount:2,...box});
   assert.ok(await c.eval(`document.activeElement.id==='member-name-${a.id}' && document.querySelector('${editor(a)} [data-save]').disabled`));
   assert.deepEqual(writes,[write(b,renamedB.name)],'repeat activation and double click do not save');
   await type(renamedB.name);
   await click(editor(a)+' [data-save]');await settled();
   assert.match(await c.eval(`document.querySelector('#member-${a.id}-feedback').innerText`),/already used/);
   assert.deepEqual(await c.eval('[document.activeElement.id,document.activeElement.value]'),[`member-name-${a.id}`,renamedB.name]);
   assert.deepEqual((await manifest()).people,[a,renamedB]);
   await capture('member-duplicate');
   const renamedA={...a,name:'Generated Ann'};
   await click(trigger(a));await type(renamedA.name);
   await press('Tab',9);
   await fetch(base+'/__banking_fixture/failure/hold_read',{method:'POST'});
   try{
    await press('Enter',13);
    assert.deepEqual((await heldRead()).people,[renamedA,renamedB]);
    assert.ok(await c.eval(`document.querySelector('${trigger(a)}').disabled && !document.querySelector('.household-person :is(button,input):enabled')`));
   }finally{await fetch(base+'/__banking_fixture/failure/release_read',{method:'POST'});}
   await settled();await closed(renamedA);
   assert.ok(await c.eval(`document.querySelector('${editor(b)}').checkVisibility() && document.querySelector('#member-name-${b.id}').value==='Neighbor draft' && !document.querySelector('${editor(b)} [data-save]').disabled`));
   await click(editor(b)+' [type=reset]');await closed(renamedB);
   assert.deepEqual(writes,[write(b,renamedB.name),write(a,renamedB.name),write(a,renamedA.name)]);
   const after=await manifest();
   assert.deepEqual(after.people,[renamedA,renamedB]);assert.deepEqual(after.dispatched,[]);
   assert.equal(await c.eval('location.search'),'');
   // A second save wins before readback. A's success mark must not land on a
   // different name, nor may losing edit access silently discard B's draft.
   const unsaved='Draft <b>only</b>';
   await click(trigger(b));await type(unsaved);
   await click(trigger(a));await type('Intermediate');
   await fetch(base+'/__banking_fixture/failure/hold_read',{method:'POST'});
   try{
    await click(editor(a)+' [data-save]');
    assert.equal((await heldRead()).people.find(person=>person.id===a.id).name,'Intermediate');
    assert.ok(await c.eval(`(async()=>{
     const {csrf}=await (await fetch('/connections/data/overview')).json();
     return (await fetch('/connections/data/member/${a.id}', {method:'POST',
      headers:{'Content-Type':'application/json','X-Banking-CSRF':csrf},body:JSON.stringify({name:${JSON.stringify(renamedA.name)}})})).ok;
    })()`));
   }finally{await fetch(base+'/__banking_fixture/failure/release_read',{method:'POST'});}
   await settled();
   assert.match(await c.eval(`document.querySelector('#member-${a.id}-feedback').innerText`),/changed again/);
   assert.deepEqual((await manifest()).people,[renamedA,renamedB]);

   // Lose the next acknowledgement after the real commit. Both the first
   // read-only response and Check current state must retain B's draft.
   await c.eval(`(() => {
    const send=window.fetch;
    window.fetch=async (url,options)=>{
     const response=await send(url,options);
     if(url==='/connections/data/member/${a.id}' && options?.method==='POST'){
      window.fetch=send;
      if(response.ok)throw new Error('Lost response');
     }
     return response;
    };
   })()`);
   await click(trigger(a));await type('Generated Arlo');
   await fetch(base+'/__banking_fixture/failure/hold_read',{method:'POST'});
   try{
    await click(editor(a)+' [data-save]');
    assert.equal((await heldRead()).people.find(person=>person.id===a.id).name,'Generated Arlo');
    await fetch(base+'/__banking_fixture/setup/read_only',{method:'POST'});
   }finally{await fetch(base+'/__banking_fixture/failure/release_read',{method:'POST'});}
   await settled();
   async function retainedName(){
    assert.equal(await c.eval(`document.querySelectorAll('[data-form=member-rename], [data-action=edit-name]').length`),0);
    assert.ok(await c.eval(`document.querySelector('[data-member="${b.id}"]').innerText.includes(${JSON.stringify(unsaved)})`));
   }
   await retainedName();
   const writeCount=writes.length;
   await click('[data-action="refresh"]');
   await c.until(`document.querySelector('[data-refresh-panel]').hidden`);
   await settled();await retainedName();
   assert.equal(writes.length,writeCount,'checking the saved name must not replay it');
   assert.deepEqual((await manifest()).people,[{...a,name:'Generated Arlo'},renamedB]);
   const refused=httpErrors.filter(e=>e.url.includes('/connections/data/'));
   assert.deepEqual(refused.map(e=>[e.status,e.url]),[[409,base+'/connections/data/member/'+a.id]]);
   return refused[0];
  }
  const nameRefusal=await editNames(household.people);
  cases.push('default local-only household with no Plaid origin → two named members; direct rename, rejection and cancel without provider dispatch');
  await fetch(base+'/__banking_fixture/setup/ready',{method:'POST'});await visit('/connections');
  for(const [index,person] of household.people.entries()){
   const member=person.id,ordinal=index+1;
   await schedules.viewport(index===0?320:390);
   await click(`[data-disclosure-key="consent-${member}"] > summary`);await click(`[data-action="consent"][data-member-id="${member}"]`);await settled();
   assert.equal((await(await fetch(base+'/__banking_fixture')).json()).dispatched.length,index*5);
   await click(`[data-action="link"][data-member-id="${member}"]`);await settled();
   const unexpected=httpErrors.filter(x=>x.url.includes('/connections/data/')&&x!==nameRefusal);
   for(const failure of unexpected){const body=await c.call('Network.getResponseBody',{requestId:failure.requestId});console.log('generated request failure',failure.status,new URL(failure.url).pathname,body.body);}
   assert.equal(unexpected.length,0);await c.until("!!document.querySelector('a[data-focus-key=\"hosted-link\"]')");
   assert.equal(await c.eval("document.querySelector('[data-fn-motion=accepted]')"),null,'Hosted Link is not connected');
   const hosted=await c.eval("document.querySelector('a[data-focus-key=\"hosted-link\"]').href");assert.equal(hosted,`https://secure.plaid.com/hl/generated-${ordinal}`);
   // Navigate the generated, intercepted Hosted UI then return without tokens.
   const hostedTarget=await c.call('Target.createTarget',{url:'about:blank'});
   const allTargets=await(await fetch(`http://127.0.0.1:${debug}/json/list`)).json();
   hostedCdp=new CDP(allTargets.find(t=>t.id===hostedTarget.targetId).webSocketDebuggerUrl);
   await hostedCdp.call('Page.enable');await hostedCdp.call('Runtime.enable');
   hostedCdp.listeners.push(m=>{if(m.method==='Fetch.requestPaused'){const q=m.params;if(q.resourceType==='Document'&&q.request.url===hosted)intercept(hostedCdp,'Fetch.fulfillRequest',{requestId:q.requestId,responseCode:200,responseHeaders:[{name:'Content-Type',value:'text/html'}],body:Buffer.from('<html><head><link rel="icon" href="data:,"></head><body><h1>Generated Hosted Link</h1><button id="authorize" onclick="document.body.dataset.completed=1">Authorize generated institution</button></body></html>').toString('base64')});else intercept(hostedCdp,'Fetch.failRequest',{requestId:q.requestId,errorReason:'BlockedByClient'});}});
   await hostedCdp.call('Fetch.enable',{patterns:[{urlPattern:'*',requestStage:'Request'}]});
   await hostedCdp.call('Page.navigate',{url:hosted});await hostedCdp.until("document.querySelector('#authorize')!==null");
   await hostedCdp.eval("document.querySelector('#authorize').click()");await hostedCdp.until("document.body.dataset.completed==='1'");
   // Finish the generated authorization before focus returns. Let the real
   // Connections tab finish its automatic read before testing a reload.
   await fetch(base+`/__banking_fixture/hosted/${ordinal}`,{method:'POST'});
   await drain(hostedCdp);hostedCdp.close();hostedCdp=null;await c.call('Target.closeTarget',{targetId:hostedTarget.targetId});
   await c.until(`!!document.querySelector('[data-onboarding-ready="true"] [data-connection="${ordinal}"]')`);
   await settled();
   await schedules.afterLink(ordinal);
   await visit('/connections');
   await c.until(`!!document.querySelector('[data-onboarding-ready="true"] [data-connection="${ordinal}"]')`);
   const form=`form[data-form="binding"][data-connection-id="${ordinal}"]`;
   await click(`[data-connection="${ordinal}"] [data-editor] > summary`);
   assert.deepEqual(await c.eval(`['account_id','owner','included','role'].map(n=>document.querySelector(${JSON.stringify(form)}).elements[n].value)`),['','','','']);
   if(ordinal===1){await set(form+' [name=account_id]','new');await set(form+' [name=new_name]','Generated household chequing');await set(form+' [name=role]','primary');}
   else{await set(form+' [name=account_id]','1');await set(form+' [name=role]','secondary');}
   await set(form+' [name=owner]','shared');await set(form+' [name=included]','include');await click(form+' [type=submit]');await settled();
   assert.equal(await c.eval(`document.querySelector(${JSON.stringify(form)}).dataset.revision`),'1');
   assert.match(await c.eval(`document.querySelector('[data-connection="${ordinal}"]').innerText`), /Last staged successfully: Never/);
   if(ordinal===2){
    await fetch(base+'/__banking_fixture/failure/sync_not_ready',{method:'POST'});
    await click(`[data-action="sync"][data-connection-id="${ordinal}"]`);await settled();
    const notReady=await c.eval(`document.querySelector('[data-connection="${ordinal}"]').innerText`);
    assert.equal(await c.eval("document.querySelector('[data-fn-motion=accepted],[data-feedback][data-kind=success]')"),null);
    assert.match(notReady,/Plaid isn’t ready yet. Nothing was staged/);
    assert.match(notReady,/Last staged successfully: Never/);
    assert.equal(await c.eval('document.querySelectorAll("[data-connection] [data-last-staged] time[datetime]").length'),1);
    const manual=await schedules.state(ordinal);
    assert.ok(!manual.enabled&&!manual.manualDisabled&&!manual.next&&manual.outcome==='not_ready');
   }
   await click(`[data-action="sync"][data-connection-id="${ordinal}"]`);await settled();
   assert.match(await c.eval(`document.querySelector('[data-connection="${ordinal}"]').innerText`), /Bank feed sync finished/);
   assert.equal(await c.eval(`document.querySelector('[data-connection="${ordinal}"] [data-action=sync]').dataset.fnMotion`),'accepted');
   cases.push(`member ${ordinal} consent → hosted server verification → explicit ${ordinal===1?'primary new account':'secondary joint binding'} → sync`);
  }
  await c.call('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:true});
  await schedules.independent();
  const first='form[data-form="binding"][data-connection-id="1"]',second='form[data-form="binding"][data-connection-id="2"]';
  for(const connection of [1,2])await click(`[data-connection="${connection}"] [data-editor] > summary`);
  // A native select can clip the selected label without overflowing the page.
  async function bindingFit() {
   return c.eval(`['account_id','owner','included','role'].map(name=>{
    const select=document.querySelector('${second}').elements[name];
    const text=select.selectedOptions[0].label, box=select.getBoundingClientRect();
    const face=select.parentElement.querySelector('[aria-hidden="true"]');
    const style=getComputedStyle(face||select);
    const left=box.left+select.clientLeft+parseFloat(style.paddingLeft);
    const right=box.left+select.clientLeft+select.clientWidth-parseFloat(style.paddingRight);
    let fits;
    if(face){
     const range=document.createRange();range.selectNodeContents(face);
     const lines=[...range.getClientRects()];
     fits=face.innerText===text && face.checkVisibility({opacityProperty:true,visibilityProperty:true}) &&
      lines.length>0 && lines.every(r=>r.left>=left-1 && r.right<=right+1 && r.top>=box.top && r.bottom<=box.bottom);
    }else{
     const canvas=document.createElement('canvas').getContext('2d');canvas.font=style.font;
     fits=canvas.measureText(text).width<=right-left;
    }
    const inset=Number(style.backgroundPositionX.match(/([\\d.]+)px/)?.[1]);
    const arrow=style.backgroundImage!=='none' && inset+parseFloat(style.backgroundSize)<=parseFloat(style.paddingRight);
    return {name,text,fits:fits && box.left>=0 && box.right<=innerWidth && box.height>=48,arrow,font:style.fontSize};
   })`);
  }
  const fitFailures=[];
  for(const theme of ['light','dark'])for(const [width,scale] of [[320,100],[390,200]]){
   await c.call('Emulation.setDeviceMetricsOverride',{width,height:844,deviceScaleFactor:1,mobile:true});
   await set('[data-theme-select]',theme);
   await c.eval(`document.documentElement.style.fontSize='${scale}%'`);
   for(const field of ['account_id','role']){
    assert.ok(await c.eval(`(()=>{
     const select=document.querySelector('${second}').elements.${field};
     select.scrollIntoView({block:'center',behavior:'instant'});
     const r=select.getBoundingClientRect();
     return document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)===select;
    })()`),field+' must still receive pointer input');
    await capture(`binding-${theme}-${width}-${field}`);
   }
   const results=await bindingFit();
   assert.deepEqual(results.map(r=>r.text),['Generated household chequing · CAD','Shared household account',
    'Include in review','Matching source · Existing transactions only']);
   fitFailures.push(...results.filter(r=>!r.fits || !r.arrow || r.font!==(scale===200?'30px':'15px')).map(r=>({width,theme,...r})));
  }
  assert.deepEqual(fitFailures,[]);
  await c.eval('document.documentElement.style.fontSize=""');
  await set(first+' [name=owner]',String(household.people[0].id));
  await set(second+' [name=included]','exclude');
  await schedules.draftRaces();
  assert.equal(await c.eval(`document.querySelector(${JSON.stringify(first)}).elements.owner.value`),String(household.people[0].id));
  assert.equal(await c.eval(`document.querySelector(${JSON.stringify(second)}).elements.included.value`),'exclude');
  await fetch(base+'/__banking_fixture/failure/bind',{method:'POST'});
  await click(first+' [type=submit]');await settled();
  assert.equal(await c.eval(`document.querySelector(${JSON.stringify(first)}).elements.owner.value`),String(household.people[0].id));
  assert.equal(await c.eval(`document.querySelector(${JSON.stringify(second)}).elements.included.value`),'exclude');
  assert.equal((await(await fetch(base+'/__banking_fixture')).json()).bindings[0].ownership,'shared');
  await fetch(base+'/__banking_fixture/failure/read',{method:'POST'});
  await fetch(base+'/__banking_fixture/failure/hold_read',{method:'POST'});
  await click(first+' [type=submit]');
  await heldRead();
  assert.ok(await c.eval(`[...document.querySelectorAll('[data-household-onboarding] input,[data-household-onboarding] select,[data-household-onboarding] button:not([data-action="refresh"])')].every(e=>e.disabled)`));
  assert.ok(await c.eval(`document.querySelector('${first} [type=submit]').matches('[data-fn-motion=pending][aria-busy=true]')`));
  assert.equal(await c.eval(`document.querySelector('${first}').closest('[data-scope]').querySelector('[data-feedback]').checkVisibility({checkVisibilityCSS:true})`),false,'the previous refusal is not the pending attempt');
  await capture('binding-held-read');
  const committed=(await(await fetch(base+'/__banking_fixture')).json()).bindings[0];assert.equal(committed.ownership,'personal');assert.equal(committed.owner_member_id,household.people[0].id);
  await fetch(base+'/__banking_fixture/failure/release_read',{method:'POST'});
  await c.until(`document.querySelector('[data-household-onboarding]').dataset.lastOperation==='read-failed'`);
  assert.ok(await c.eval(`[...document.querySelectorAll('[data-household-onboarding] input,[data-household-onboarding] select,[data-household-onboarding] button:not([data-action="refresh"])')].every(e=>e.disabled)`));
  assert.equal(await c.eval("document.querySelector('[data-fn-motion]')"),null);
  await click('[data-action="refresh"]');await settled();
  assert.equal(await c.eval("document.querySelector('[data-fn-motion]')"),null,'retry read is not write acceptance');
  assert.equal(await c.eval(`document.querySelector(${JSON.stringify(second)}).elements.included.value`),'exclude');
  assert.ok((await bindingFit()).every(r=>r.fits),'restored draft shows the selected exclusion');
  assert.equal(await c.eval(`document.querySelector(${JSON.stringify(first)}).dataset.revision`),'2');
  await schedules.bindingReadback();
  await click(second+' [type=reset]');assert.equal(await c.eval(`document.querySelector(${JSON.stringify(second)}).elements.included.value`),'include');
  assert.equal(await c.eval(`document.activeElement.dataset.focusKey`),'edit-account-2-2');
  await click('[data-connection="2"] [data-editor] > summary');
  assert.ok((await bindingFit()).every(r=>r.fits),'Cancel restores the visible selection');
  await set(first+' [name=owner]','shared');await click(first+' [type=submit]');await settled();
  for(const state of ['disabled','strict_local','unconfigured','read_only']){
   await fetch(base+'/__banking_fixture/setup/'+state,{method:'POST'});await visit('/connections');
   assert.ok(await c.eval(`[...document.querySelectorAll('[data-action="link"],[data-action="accounts"],[data-action="sync"],[data-action="disconnect"]')].every(e=>e.disabled)`));
   assert.equal(await c.eval('document.querySelector("#member-name").disabled'),state==='read_only');
   assert.equal(await c.eval(`document.querySelectorAll('[data-member] h2 .fn-edit-value').length`),state==='read_only'?0:2);
   if(state==='read_only'){
    assert.equal(await c.eval(`document.querySelectorAll('[data-form="member-rename"]').length`),0);
    assert.deepEqual(await c.eval(`[...document.querySelectorAll('[data-member] h2')].map(el=>el.innerText.trim())`),['Generated Arlo','Generated Blake']);
   }
   await capture(`setup-${state}-390`);
   await schedules.blocked(state);
  }
  await schedules.serverOff();
  await fetch(base+'/__banking_fixture/setup/ready',{method:'POST'});await visit('/connections');
  for(const theme of ['light','dark']){
   await set('[data-theme-select]',theme);await c.eval('document.documentElement.style.fontSize="200%"');
   await click('[data-connection="1"] [data-editor] > summary');
   const geometry=await c.eval(`({width:innerWidth,scroll:document.documentElement.scrollWidth,font:getComputedStyle(document.querySelector('#member-name')).fontSize,targets:[...document.querySelectorAll('button,input,select,summary')].filter(e=>e.getClientRects().length).map(e=>{const r=(e.matches('input[role=switch]')?e.labels[0]:e).getBoundingClientRect();return{id:e.id||e.textContent.trim().slice(0,30),w:r.width,h:r.height}})})`);
   assert.ok(geometry.scroll<=geometry.width+1,JSON.stringify(geometry));assert.equal(geometry.font,'30px');assert.ok(geometry.targets.every(t=>t.w>=44&&t.h>=44),JSON.stringify(geometry.targets));
   await capture(`enlarged-${theme}-390`);await c.eval('document.documentElement.style.fontSize=""');await click('[data-connection="1"] [data-editor] > summary');
  }
  cases.push('draft rejection and held committed-write/read-failure recovery preserve identity; blocked policies and enlarged phone controls');
  await visit('/connections');assert.equal(await c.eval('document.querySelectorAll("[data-connection] [data-last-staged] time[datetime]").length'),2);
  await capture('connections-staging-time');
  await schedules.presentation();
  await visit('/bank-feed');await click('.banking-row > summary');
  assert.match(await c.eval('document.querySelector(".banking-row[open] .banking-category").innerText'), /Plaid category/);
  for(const width of [1440,768,390]){
   await c.call('Emulation.setDeviceMetricsOverride',{width,height:844,deviceScaleFactor:1,mobile:width<500});
   assert.ok(await c.eval(`(()=>{
    const row=document.querySelector('.banking-row[open]');
    const left=sel=>row.querySelector(sel).getBoundingClientRect().left;
    const bg=sel=>getComputedStyle(row.querySelector(sel)).backgroundColor;
    const aligned=(first,second)=>Math.abs(left(first)-left(second))<1;
    return aligned('.banking-merchant','.banking-evidence p') &&
      (innerWidth<768 || (aligned('.banking-amount','.banking-category div:nth-child(2)') &&
        aligned('.banking-row-state','.banking-category div:nth-child(3)'))) &&
      bg('.banking-evidence')!==bg('summary') && document.documentElement.scrollWidth<=innerWidth;
   })()`),`bank evidence at ${width}`);
  }
  await capture('feed-evidence-before-booking');
  await visit('/bank-feed/1');
  const category=await c.eval('document.querySelector(".banking-category").innerText');
  assert.match(category,/Food and drink · Coffee/);assert.match(category,/Very high/);assert.match(category,/No household suggestion yet/);
  assert.equal(await c.eval('document.querySelectorAll("input[name=action]:checked").length'),0);
  assert.doesNotMatch(await c.eval('document.documentElement.outerHTML'), /BrowserPrivate|suggestion_json/);
  await capture('review-evidence-before-booking');
  await visit('/bank-feed/2');assert.match(await c.eval('document.querySelector(".banking-category").innerText'), /Not provided/);
  cases.push('Plaid facts, missing evidence, no preselection, privacy and committed local staging time');
  await visit('/bank-feed/1');await click('[name=action][value=new]');await set('[name=flow_kind]','purchase');await set('[name=reason]','Reviewed generated daily expense');
  // Suppress the first committed transaction ID. An incomplete response cannot
  // trigger feed acceptance; an explicit retry must reuse the same operation.
  await c.eval(`(() => {
    const request=window.fetch;
    window.fetch=async (url,options)=>{
      const response=await request(url,options);
      if(url!=='/connections/data/decision/1')return response;
      window.fetch=request;
      const result=await response.json();
      delete result.transaction_id;
      return Response.json(result);
    };
  })()`);
  await click('#banking-decision [type=submit]');
  await c.until("document.querySelector('#banking-error:not([hidden])')?.textContent.includes('not confirmed')");
  assert.equal(await c.eval("document.querySelector('[data-fn-motion]')"),null);
  assert.equal((await(await fetch(base+'/__banking_fixture')).json()).transactions,1);
  await click('#banking-decision [type=submit]');await c.until("location.pathname==='/bank-feed'&&document.readyState==='complete'");
  assert.equal(await c.eval("document.querySelector('[data-banking=feed] h1').dataset.fnMotion"),'accepted');
  await visit('/bank-feed');
  assert.equal(await c.eval("document.querySelector('[data-fn-motion=accepted]')"),null,'no replay');
  await visit('/bank-feed/2');await click('[name=action][value="match:1"]');await set('[name=reason]','Reviewed same shared charge');await click('#banking-decision [type=submit]');await c.until("location.pathname==='/bank-feed'&&document.readyState==='complete'");
  const evidence=await(await fetch(base+'/__banking_fixture')).json();assert.equal(evidence.transactions,1);assert.equal(evidence.associations,2);cases.push('primary explicit purchase + secondary explicit match = one canonical booking');
  await visit('/?month=2026-06');assert.ok((await c.eval('document.body.innerText')).includes('12.34'));cases.push('canonical dashboard includes reviewed bank purchase');
  const transactionsResponse=await fetch(base+'/api/finance/transactions?limit=20',{headers:{Authorization:'Bearer generated-browser-finance'}});assert.equal(transactionsResponse.status,200);
  const transactions=await transactionsResponse.json();assert.equal(transactions.rows.length,1);assert.equal(transactions.rows[0].source,'bank_feed');assert.equal(transactions.rows[0].amount_cents,-1234);
  fs.writeFileSync(path.join(root,'finance-api.json'),JSON.stringify(transactions,null,2));cases.push('canonical Namako finance API readback');
  for(const theme of ['light','dark'])for(const width of [320,390,768,1440]){
   await c.call('Emulation.setDeviceMetricsOverride',{width,height:844,deviceScaleFactor:1,mobile:width<500});
   for(const route of ['/connections','/bank-feed','/bank-feed/1']){
    await visit(route);await c.eval(`(()=>{const s=document.querySelector('[data-theme-select]');s.value=${JSON.stringify(theme)};s.dispatchEvent(new Event('change',{bubbles:true}));})()`);
    if(route==='/connections')await schedules.firstScreen(theme);
    const geometry=await c.eval('({scroll:document.documentElement.scrollWidth,width:innerWidth,title:document.querySelector("h1").innerText})');assert.ok(geometry.scroll<=geometry.width+1,JSON.stringify({theme,width,route,geometry}));
    const image=await c.call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});fs.writeFileSync(path.join(root,`${theme}-${width}-${route.replaceAll('/','_')}.png`),Buffer.from(image.data,'base64'));
   }
  }
  await schedules.access();
  await drain(c);assert.deepEqual(interceptionErrors,[]);assert.deepEqual(external,[]);assert.deepEqual(errors,[]);cases.push('320/390/768/1440 both themes no horizontal overflow; no browser egress/runtime exceptions');
  fs.writeFileSync(path.join(root,'evidence.json'),JSON.stringify({cases,evidence,external,errors,httpErrors,fixture:'canonical create_app + app.state.banking_service.transport MockTransport'},null,2));console.log(JSON.stringify({passed:cases.length,cases,artifacts:root}));
 }finally{if(hostedCdp)hostedCdp.close();if(c)c.close();await Promise.all([...interceptions]);chrome.kill('SIGTERM');server.kill('SIGTERM');await Promise.all([chrome,server].map(child=>child.exitCode!==null?Promise.resolve():new Promise(resolve=>{const timer=setTimeout(()=>{child.kill('SIGKILL');resolve();},3000);child.once('exit',()=>{clearTimeout(timer);resolve();});})));fs.writeFileSync(path.join(root,'server-errors.txt'),stderr);fs.writeFileSync(path.join(root,'interception-errors.json'),JSON.stringify(interceptionErrors,null,2));}
}
main().catch(e=>{console.error(e);process.exitCode=1;});
