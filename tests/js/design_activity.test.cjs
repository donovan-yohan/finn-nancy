/* Generated-only real-route browser proof. No shared browser or provider I/O. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const net = require('node:net');
const {spawn,execFileSync} = require('node:child_process');
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
async function freePort() {
  const socket = net.createServer();
  await new Promise(resolve => socket.listen(0, '127.0.0.1', resolve));
  const port = socket.address().port;
  await new Promise(resolve => socket.close(resolve));
  return port;
}
class Cdp {
  constructor(url) {
    this.id = 0; this.pending = new Map(); this.listeners = [];
    this.ws = new WebSocket(url);
    this.ready = new Promise((resolve,reject) => {this.ws.onopen=resolve;this.ws.onerror=reject;});
    this.ws.onmessage = event => {
      const message = JSON.parse(event.data);
      const pending = this.pending.get(message.id);
      if (pending) {
        this.pending.delete(message.id); clearTimeout(pending.timer);
        message.error ? pending.reject(Error(message.error.message)) : pending.resolve(message.result);
      } else if (!message.id) for (const listener of this.listeners) listener(message);
    };
  }
  async call(method,params={}) {
    await this.ready; const id=++this.id;
    return new Promise((resolve,reject) => {
      const timer=setTimeout(()=>{this.pending.delete(id);reject(Error('CDP deadline: '+method));},15000);
      this.pending.set(id,{resolve,reject,timer});
      this.ws.send(JSON.stringify({id,method,params}));
    });
  }
  async eval(expression) {
    const result=await this.call('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true});
    if(result.exceptionDetails)throw Error(JSON.stringify(result.exceptionDetails));
    return result.result.value;
  }
  async until(expression) {
    for(let i=0;i<150;i++){if(await this.eval(expression))return;await pause(50);}
    throw Error('Condition not met: '+expression);
  }
}
async function main() {
  assert.ok(process.env.TMPDIR, 'Supply the task-owned scratch directory');
  const root=fs.mkdtempSync(path.join(process.env.TMPDIR,'design-activity-'));
  const artifacts=process.env.ACTIVITY_ARTIFACTS || path.join(root,'artifacts');
  fs.mkdirSync(artifacts,{recursive:true});
  const port=await freePort(),debug=await freePort(),base=`http://127.0.0.1:${port}`;
  const code=`import sys
from pathlib import Path
import uvicorn
from tests.browser.workspace_ui_fixture import generated_workspace
app=generated_workspace(Path(sys.argv[1]))
@app.post('/__rotate_preview_key')
def rotate_preview_key():
    import secrets
    app.state.activity_preview_key=secrets.token_bytes(32)
    return True
uvicorn.run(app,host='127.0.0.1',port=int(sys.argv[2]),lifespan='off',log_level='warning',access_log=False)`;
  const server=spawn(path.resolve('.venv/bin/python'),['-c',code,path.join(root,'data'),String(port)],{
    env:{PATH:process.env.PATH,PYTHONPATH:process.cwd(),TMPDIR:root,STRICT_LOCAL_MODE:'true',PLAID_ENABLED:'false'},stdio:['ignore','ignore','pipe']});
  let serverErrors='';server.stderr.on('data',data=>serverErrors+=data);
  const chrome=spawn(process.env.CHROMIUM_BIN || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',[
    '--headless=new','--disable-gpu','--no-first-run','--no-default-browser-check','--disable-background-networking',
    `--remote-debugging-port=${debug}`,`--user-data-dir=${path.join(root,'chrome')}`,'about:blank'],{stdio:'ignore'});
  let cdp,failNext=false,holdNext=null; const cases=[],errors=[],external=[],requests=[];
  try {
    let targets;
    for(let i=0;i<180;i++) {
      try {targets=await(await fetch(`http://127.0.0.1:${debug}/json/list`)).json(); if((await fetch(base+'/__fixture')).ok)break;}catch{}
      if(server.exitCode!==null)throw Error(serverErrors);
      await pause(100);
    }
    assert.ok(targets,serverErrors);
    cdp=new Cdp(targets.find(target=>target.type==='page').webSocketDebuggerUrl);
    await cdp.call('Page.enable');await cdp.call('Runtime.enable');await cdp.call('Network.enable');
    await cdp.call('Network.setBypassServiceWorker',{bypass:true});
    cdp.listeners.push(message=>{
      if(message.method==='Runtime.exceptionThrown')errors.push(message.params.exceptionDetails.text);
      if(message.method==='Fetch.requestPaused') {
        const req=message.params,url=req.request.url;
        if(/^https?:/.test(url)&&!url.startsWith(base+'/')) {external.push(url);cdp.call('Fetch.failRequest',{requestId:req.requestId,errorReason:'BlockedByClient'});}
        else if(url.startsWith(base+'/transactions')) {
          requests.push(url);
          if(holdNext){holdNext(req.requestId);holdNext=null;return;}
          if(failNext){failNext=false;cdp.call('Fetch.fulfillRequest',{requestId:req.requestId,responseCode:503,responseHeaders:[{name:'Content-Type',value:'text/plain'}],body:Buffer.from('Generated read failure').toString('base64')});}
          else cdp.call('Fetch.continueRequest',{requestId:req.requestId});
        } else cdp.call('Fetch.continueRequest',{requestId:req.requestId});
      }
    });
    await cdp.call('Fetch.enable',{patterns:[{urlPattern:'*',requestStage:'Request'}]});
    async function visit(route) {
      await cdp.call('Page.navigate',{url:base+route});
      await cdp.until(`location.pathname===${JSON.stringify(route.split('?')[0])}&&location.search===${JSON.stringify(route.includes('?')?'?'+route.split('?')[1]:'')}&&document.readyState==='complete'&&!!document.querySelector('h1')`);
    }
    async function settled(){await cdp.until("!document.querySelector('.htmx-request,.htmx-settling,.htmx-swapping')");}
    async function click(selector,{scroll=true}={}) {
      await settled();
      await cdp.until("document.readyState==='complete'");
      const pos=await cdp.eval(`(async()=>{
        const node=document.querySelector(${JSON.stringify(selector)});
        await document.fonts.ready;
        if(scroll) node.scrollIntoView({block:'center',behavior:'instant'});
        let previous;
        for(let i=0;i<20;i++) {
          await new Promise(requestAnimationFrame);
          if(document.querySelector(${JSON.stringify(selector)})!==node) throw Error('Pointer target was replaced');
          const r=node.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;
          const hit=r.width>0 && r.height>0 && !node.matches(':disabled') && node.contains(document.elementFromPoint(x,y));
          if(hit && previous?.x===x && previous.y===y) return {x,y};
          previous=hit ? {x,y} : null;
        }
        throw Error('Pointer target not ready: '+${JSON.stringify(selector)});
      })()`);
      await cdp.call('Input.dispatchMouseEvent',{type:'mousePressed',button:'left',clickCount:1,...pos});
      await cdp.call('Input.dispatchMouseEvent',{type:'mouseReleased',button:'left',clickCount:1,...pos});
    }
    for(const theme of ['light','dark']) {
      await cdp.call('Network.setCookie',{url:base,name:'finn_nancy_theme',value:theme,path:'/'});
      for(const width of [390,1440]) {
        await cdp.call('Emulation.setDeviceMetricsOverride',{width,height:1000,deviceScaleFactor:1,mobile:false});
        for(const route of ['/','/activity','/txn/3/edit']) {
          await visit(route);
          const result=await cdp.eval(`({route:location.pathname,width:innerWidth,theme:document.documentElement.dataset.theme,
            overflow:document.documentElement.scrollWidth>innerWidth+1,
            legacy:[...document.styleSheets].some(s=>s.href?.endsWith('/app.css')),
            heading:document.querySelector('h1').textContent,
            smallControls:[...document.querySelectorAll('main .btn,main .fn-choice,main .form-control,main .form-select,main summary')].filter(n=>n.getClientRects().length&&n.getBoundingClientRect().height<47).map(n=>n.outerHTML.slice(0,150))})`);
          assert.equal(result.overflow,false,JSON.stringify(result));assert.equal(result.legacy,false);assert.deepEqual(result.smallControls,[]);
          cases.push(result);
          if(route==='/activity'||(theme==='light'&&width===1440)) {
            const image=await cdp.call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});
            fs.writeFileSync(path.join(artifacts,`${route==='/'?'home':route.includes('edit')?'editor':'activity'}-${theme}-${width}.png`),Buffer.from(image.data,'base64'));
          }
        }
      }
    }
    await visit('/activity');
    // Native keyboard disclosure, not a replacement click controller.
    await cdp.eval("document.querySelector('.tx-summary').focus()");
    for(const type of ['keyDown','keyUp'])await cdp.call('Input.dispatchKeyEvent',{type,key:'Enter',code:'Enter',windowsVirtualKeyCode:13,nativeVirtualKeyCode:36,text:type==='keyDown'?'\r':'',unmodifiedText:type==='keyDown'?'\r':''});
    await cdp.until("document.querySelector('.tx-row').open");
    await cdp.eval(`new Promise(requestAnimationFrame).then(()=>Promise.allSettled(
      document.getAnimations().filter(a=>a.id==='fn-presence').map(a=>a.finished))).then(()=>true)`);
    const expanded=await cdp.call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});
    fs.writeFileSync(path.join(artifacts,'activity-expanded-dark-1440.png'),Buffer.from(expanded.data,'base64'));
    const firstId=await cdp.eval("document.querySelector('.tx-row').id");
    const oldCount=await cdp.eval("document.querySelectorAll('.tx-row').length");
    await click('.load-more');
    await cdp.until(`document.querySelectorAll('.tx-row').length>${oldCount}`);await settled();
    assert.equal(await cdp.eval(`document.getElementById(${JSON.stringify(firstId)}).open`),true);
    assert.equal(await cdp.eval("document.activeElement.matches('.tx-summary')"),true);
    const ids=await cdp.eval("[...document.querySelectorAll('.tx-row')].map(n=>n.id)");
    assert.equal(new Set(ids).size,ids.length);
    // A held read cannot publish its rows after the user changes the draft,
    // even when the newer debounce has not dispatched yet.
    await visit('/activity?month=2026-06');
    await click('#activity-search');
    await cdp.eval(`window.swapped=[]; document.addEventListener('htmx:afterSwap', e=>{
      if(e.detail.target.id==='tx') swapped.push(document.querySelectorAll('.tx-row').length);
    });`);
    const stale=new Promise(resolve=>{holdNext=resolve;});
    await cdp.call('Input.insertText',{text:'Generated market'});
    const staleId=await Promise.race([stale,pause(5000).then(()=>{throw Error('No first search');})]);
    await cdp.call('Input.insertText',{text:' 000'});
    await cdp.call('Fetch.continueRequest',{requestId:staleId});
    await cdp.until("document.querySelectorAll('.tx-row').length===1");await settled();
    assert.deepEqual(await cdp.eval('swapped'),[1],'A superseded search replaced the current list');
    assert.equal(await cdp.eval('document.activeElement.id'),'activity-search');
    await visit('/activity');
    // Input fires one read; search blur must not replace the pointer target.
    const positions=()=>cdp.eval(`['.tx-search','.tx-toolbar button','#tx','.tx-row'].map(selector=>{
      const {height, width, top}=document.querySelector(selector).getBoundingClientRect();
      return [height,width,top+scrollY];
    })`);
    const idle=await positions();
    const held=new Promise(resolve=>{holdNext=resolve;});
    await cdp.eval("document.querySelector('.tx-search').value='absent-generated-merchant';document.querySelector('.tx-search').dispatchEvent(new Event('input',{bubbles:true}))");
    await cdp.until("document.querySelector('#tx').getAttribute('aria-busy')==='true'");
    const requestId=await Promise.race([held,pause(5000).then(()=>{throw Error('Search did not reach transport');})]);
    try {
      assert.equal(await cdp.eval(`document.querySelector('.tx-toolbar button').dataset.fnMotion`),'pending');
      assert.deepEqual(await positions(),idle,'Pending search moved the toolbar or current records');
    } finally { await cdp.call('Fetch.continueRequest',{requestId}); }
    await cdp.until("document.querySelector('.tx-empty')?.textContent.includes('No matching activity.')");await settled();
    await click('.tx-empty a');await cdp.until("location.search===''&&document.querySelectorAll('.tx-row').length===50");
    // Failed reads keep rows, expose Retry, and recover the exact failed page.
    await cdp.eval("window.activityTrace=[];for(const type of ['htmx:beforeRequest','htmx:afterRequest','htmx:responseError'])document.body.addEventListener(type,e=>activityTrace.push({type,target:e.detail.target?.outerHTML?.slice(0,100),elt:e.detail.elt?.outerHTML?.slice(0,100),failed:e.detail.failed,successful:e.detail.successful,status:e.detail.xhr?.status,errorHidden:document.getElementById('activity-read-error').hidden}))");
    failNext=true;
    await click('.load-more');await cdp.until("!document.getElementById('activity-read-error').hidden");
    await cdp.eval(`Promise.allSettled(document.getAnimations().filter(a=>a.id==='fn-presence').map(a=>a.finished)).then(()=>true)`);
    const errorVisible=await cdp.eval("(()=>{const r=document.getElementById('activity-read-error').getBoundingClientRect();return r.top>=0&&r.bottom<=innerHeight;})()");
    assert.equal(errorVisible,true,'Read failure and Retry must be in the viewport');
    const errorImage=await cdp.call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});
    fs.writeFileSync(path.join(artifacts,'activity-read-error.png'),Buffer.from(errorImage.data,'base64'));
    assert.equal(await cdp.eval("document.querySelectorAll('.tx-row').length"),50);
    const failedURL=requests.at(-1);
    const retryGeometry=()=>cdp.eval(`['#activity-retry','#activity-read-error','#tx'].map(s=>{
      const {x,y,width,height}=document.querySelector(s).getBoundingClientRect();
      return [x,y+scrollY,width,height];
    })`);
    const beforeRetry=await retryGeometry();
    const retryHeld=new Promise(resolve=>{holdNext=resolve;});
    await click('#activity-retry');
    const retryId=await Promise.race([retryHeld,pause(5000).then(()=>{throw Error('Retry did not dispatch');})]);
    try {
      assert.deepEqual(await retryGeometry(),beforeRetry);
      assert.deepEqual(await cdp.eval(`Array.from(document.querySelectorAll('[data-fn-motion]'),n=>[n.id,n.dataset.fnMotion])`),
        [['activity-retry','pending']]);
    } finally { await cdp.call('Fetch.continueRequest',{requestId:retryId}); }
    await cdp.until("document.querySelectorAll('.tx-row').length>50");await settled();
    assert.equal(await cdp.eval(`document.querySelectorAll('[data-fn-motion]').length`),0);
    assert.equal(requests.at(-1),failedURL);
    assert.equal(await cdp.eval("document.getElementById('activity-read-error').hidden"),true);
    // Invalid range never issues a successful-looking empty read.
    const before=requests.length;
    await cdp.eval("document.querySelector('.tx-filter-details').open=true;const f=document.querySelector('.tx-filters');f.elements.date_from.value='2026-07-01';f.elements.date_to.value='2026-06-01';f.elements.date_to.dispatchEvent(new Event('change',{bubbles:true}))");
    await pause(650);
    assert.equal(requests.length,before);
    assert.equal(await cdp.eval("document.getElementById('activity-date-error').hidden"),false);
    // Actual filter submission and cursor append preserve every query field.
    await visit('/activity?q=Generated+market&account_id=1&category_id=4&flow_kind=purchase&date_from=2026-06-01&date_to=2026-06-30');
    await click('.tx-toolbar button');await settled();
    assert.equal(await cdp.eval("document.querySelectorAll('.tx-row').length"),50);
    await click('.load-more');await cdp.until("document.querySelectorAll('.tx-row').length===63");await settled();
    assert.equal(await cdp.eval("document.getElementById('activity-loading').hidden"),true);
    const filteredURL=new URL(requests.at(-1));
    for(const [key,value] of Object.entries({q:'Generated market',account_id:'1',category_id:'4',flow_kind:'purchase',date_from:'2026-06-01',date_to:'2026-06-30'})) assert.equal(filteredURL.searchParams.get(key),value);
    // Exact cents remain intact under narrow and enlarged rendering.
    for(const width of [320,390,768]) {
      await cdp.call('Emulation.setDeviceMetricsOverride',{width,height:1000,deviceScaleFactor:1,mobile:false});
      await visit('/activity?q=Generated+market+000');
      await cdp.eval("document.documentElement.style.fontSize='200%'");
      assert.equal(await cdp.eval('document.documentElement.scrollWidth>innerWidth+1'),false,`enlarged overflow ${width}`);
      assert.ok((await cdp.eval("document.querySelector('.tx-amount').textContent")).includes('90,071,992,547,409.91'));
    }
    for(const route of ['/','/txn/3/edit']) {
      await cdp.call('Emulation.setDeviceMetricsOverride',{width:320,height:1000,deviceScaleFactor:1,mobile:false});
      await visit(route);await cdp.eval("document.documentElement.style.fontSize='200%'");
      assert.equal(await cdp.eval('document.documentElement.scrollWidth>innerWidth+1'),false,`enlarged ${route}`);
      assert.ok(await cdp.eval('parseFloat(getComputedStyle(document.body).fontSize)>=30'));
    }
    // Same generated household, complete native saved-view journey at both widths.
    const viewCases=[], previewRequests=[], resumeRequests=[];
    let protectSearch=false, exposedSearch=false;
    async function press(key,code) {
      for(const type of ['keyDown','keyUp']) await cdp.call('Input.dispatchKeyEvent',{
        type,key,code:key,windowsVirtualKeyCode:code,
        ...(key==='Enter' && type==='keyDown' ? {text:'\r',unmodifiedText:'\r'} : {})});
    }
    async function screenshot(name) {
      const image=await cdp.call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});
      fs.writeFileSync(path.join(artifacts,name+'.png'),Buffer.from(image.data,'base64'));
    }
    cdp.listeners.push(event=>{
      if(event.method!=='Network.requestWillBeSent') return;
      const request=event.params.request, url=new URL(request.url);
      if(protectSearch && (url.searchParams.has('q') || decodeURI(url.href).includes('Generated market')))
        exposedSearch=true;
      if(url.pathname==='/activity/save-view') previewRequests.push([request.method,url.search]);
      if(url.pathname==='/activity/resume') resumeRequests.push([request.method,url.search]);
    });
    await cdp.call('Network.setCookie',{url:base,name:'finn_nancy_theme',value:'light',path:'/'});
    cdp.listeners.push(event=>{
      if(event.method==='Page.javascriptDialogOpening') {
        assert.equal(event.params.type,'confirm');
        cdp.call('Page.handleJavaScriptDialog',{accept:true});
      }
    });
    for(const width of [390,1440]) {
      await cdp.call('Emulation.setDeviceMetricsOverride',{width,height:1000,deviceScaleFactor:1,mobile:false});
      await cdp.call('Page.bringToFront');await visit('/');await click('.fn-nav a[href="/activity"]');
      await cdp.until("location.pathname==='/activity' && !!document.querySelector('.tx-filters')");
      await click('.tx-filter-details>summary');
      for(const [field,value] of Object.entries({category_id:'4',date_from:'2026-06-01',date_to:'2026-06-30'})) {
        // Set native date/select values on the visible controls without launching
        // an OS picker in an unattended browser (which can take window focus).
        await cdp.eval(`(()=>{const control=document.getElementById('filter-'+${JSON.stringify(field)});
          if(!control.checkVisibility()) throw Error('Expected visible filter');
          control.focus();control.value=${JSON.stringify(value)};control.dispatchEvent(new Event('change',{bubbles:true}));})()`);
      }
      await click('.tx-search');await cdp.call('Input.insertText',{text:'Generated market'});
      await cdp.until("document.querySelector('.load-more')?.getAttribute('hx-get').includes('q=Generated+market')");
      const ids=()=>cdp.eval("[...document.querySelectorAll('.tx-row')].map(n=>n.id)");
      const first=await ids();assert.equal(first.length,50);
      await click('.load-more');await cdp.until("document.querySelectorAll('.tx-row').length===63");
      const all=await ids();
      const trigger='.tx-toolbar button[formaction="/activity/save-view"]';
      assert.equal(await cdp.eval("document.querySelector('#saved-views').open"),false);
      protectSearch=true;
      await click(trigger);
      await cdp.until("document.readyState==='complete' && document.activeElement?.id==='view-name'");
      assert.match(await cdp.eval("document.querySelector('#view-visibility').textContent"),/names and search terms.*not a copy/);
      await press('Tab',9);
      assert.equal(await cdp.eval('document.activeElement.textContent'),'Save shared view');
      await press('Tab',9);
      assert.equal(await cdp.eval('document.activeElement.textContent'),'Cancel');
      await press('Enter',13); // Empty required name must not block cancellation.
      await cdp.until(`document.readyState==='complete' && location.pathname==='/activity/resume' && document.activeElement?.matches('${trigger}')`);
      assert.equal(await cdp.eval("document.querySelectorAll('.activity-view-row').length"),0);
      const live=()=>cdp.eval("Object.fromEntries(new FormData(document.querySelector('.tx-filters')))");
      const selected={q:'Generated market',category_id:'4',account_id:'',flow_kind:'',date_from:'2026-06-01',date_to:'2026-06-30'};
      assert.deepEqual(await live(),selected);
      assert.deepEqual(await ids(),first);
      const focus=await cdp.eval(`({trigger:document.activeElement.matches('${trigger}'),active:document.activeElement.tagName,style:getComputedStyle(document.activeElement).outlineStyle,width:getComputedStyle(document.activeElement).outlineWidth})`);
      assert.deepEqual(focus,{trigger:true,active:'BUTTON',style:'solid',width:'3px'});
      await cdp.eval('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
      await screenshot('saved-view-cancel-'+width);
      await click('.load-more');await cdp.until("document.querySelectorAll('.tx-row').length===63");
      assert.deepEqual(await ids(),all);
      await click(trigger);
      await cdp.until("document.readyState==='complete' && document.activeElement?.id==='view-name'");
      assert.deepEqual(previewRequests.at(-1),['POST','']);
      assert.equal(await cdp.eval('location.search'),'');
      await click('#view-name');await cdp.call('Input.insertText',{text:'June market visits'});
      for(const state of ['save','manage']) {
        if(state==='manage') {
          await click('main button[type=submit]');
          await cdp.until("document.querySelector('#opened-view')?.textContent.includes('June market visits')");
          const url=await cdp.eval('location.pathname');
          assert.deepEqual(await ids(),first);
          await click('.fn-nav a[href="/"]');await cdp.until("location.pathname==='/' && document.readyState==='complete'");
          await click('.fn-nav a[href="/activity"]');await cdp.until("location.pathname==='/activity' && !!document.querySelector('#saved-views')");
          assert.equal((await live()).q,'');
          assert.equal(await cdp.eval("document.querySelector('#saved-views>summary').textContent.trim()"),'Saved views (1)');
          await click('#saved-views>summary');await click('.activity-view-row>a');
          await cdp.until(`location.pathname===${JSON.stringify(url)} && !!document.querySelector('#opened-view')`);
          await screenshot('saved-view-reopened-'+width);
          assert.deepEqual(await live(),selected);
          assert.deepEqual(await ids(),first);
          const next=new URL(await cdp.eval("document.querySelector('.load-more').getAttribute('hx-get')"),base);
          assert.equal(next.pathname,url);assert.deepEqual([...next.searchParams.keys()],['cursor']);
          assert.equal((await fetch(base+'/__rotate_preview_key',{method:'POST'})).status,200);
          await click('.load-more');
          await cdp.until("!document.getElementById('activity-read-error').hidden");
          assert.deepEqual(await ids(),first);
          assert.equal(await cdp.eval("document.activeElement.textContent.trim()"),'Reopen saved view');
          await press('Enter',13);
          await cdp.until(`location.pathname===${JSON.stringify(url)} && !location.search &&
            document.querySelector('#activity-read-error')?.hidden && document.querySelector('.load-more') &&
            document.querySelector('.load-more').getAttribute('hx-get')!==${JSON.stringify(next.pathname+next.search)}`);
          assert.deepEqual(await ids(),first);
          await click('.load-more');await cdp.until("document.querySelectorAll('.tx-row').length===63");
          assert.deepEqual(await ids(),all);
          await click('#saved-views>summary');await click('.activity-view-row summary');
        }
        assert.equal(await cdp.eval('document.documentElement.scrollWidth>innerWidth+1'),false);
        const image=await cdp.call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});
        fs.writeFileSync(path.join(artifacts,`saved-view-${state}-${width}.png`),Buffer.from(image.data,'base64'));
      }
      const rename='form[action$="/rename"]';
      await click(rename+' input[name=name]');await cdp.eval('document.activeElement.select()');
      await cdp.call('Input.insertText',{text:'June purchases'});await click(rename+' button');
      // The renamed row exists before Chromium finishes scrolling to the fragment.
      // Do not compete with that scroll or dispatch a press/release across moving rows.
      await cdp.until(`document.readyState==='complete' && location.pathname==='/activity' && location.hash==='#saved-views'
        && document.querySelector('.activity-view-row>a')?.textContent==='June purchases' && document.querySelector('#saved-views').open
        && Math.abs(document.querySelector('#saved-views').getBoundingClientRect().top)<=1`);
      const renamedManage='.activity-view-row summary[aria-label="Manage June purchases"]';
      await cdp.eval(`(()=>{const target=document.querySelector(${JSON.stringify(renamedManage)});
        window.manageGesture=[];
        for(const type of ['pointerdown','pointerup','click']) target.addEventListener(type,e=>{
          if(e.isTrusted) manageGesture.push(type);
        },{once:true});})()`);
      await click(renamedManage,{scroll:false});
      assert.deepEqual(await cdp.eval('manageGesture'),['pointerdown','pointerup','click']);
      await cdp.until("document.querySelector('.activity-view-row details')?.open");
      await click('form[action$="/delete"] button');
      await cdp.until("document.querySelector('#saved-views')?.textContent.includes('No saved views yet.')");
      protectSearch=false;
      viewCases.push({width,firstPage:first.length,totalRows:all.length,cancelRetainsFiltersRowsFocus:true,saveReopenRenameDelete:true});
    }
    // Change only a generated, unbooked category, between native preview and confirmation.
    function categoryGeneration(previous='') {
      const code=`import sys
from app.db import engine
with engine.write_tx(sys.argv[1]) as db:
    if sys.argv[2]: db.execute('DELETE FROM categories WHERE id=?', (sys.argv[2],))
    print(db.execute("INSERT INTO categories(id,name,kind) VALUES (?,'Generated preview scope','expense')",
                     (sys.argv[2] or None,)).lastrowid)`;
      return execFileSync(path.resolve('.venv/bin/python'),['-c',code,path.join(root,'data','workspace.sqlite'),previous],
        {env:{PATH:process.env.PATH,PYTHONPATH:process.cwd(),TMPDIR:root},encoding:'utf8'}).trim();
    }
    const category=categoryGeneration();
    await visit('/activity?category_id='+category);
    await click('.tx-toolbar [formaction="/activity/save-view"]');
    await cdp.until("document.querySelector('.activity-view-filters')?.textContent.includes('Generated preview scope')");
    assert.equal(categoryGeneration(category),category);
    await click('#view-name');await cdp.call('Input.insertText',{text:'Generated stale confirmation'});
    await click('main button[type=submit]');
    await cdp.until("document.querySelector('main [role=alert]')?.textContent.includes('fresh preview')");
    assert.equal(await cdp.eval("!!document.querySelector('main form')"),false);
    await visit('/activity');
    assert.equal(await cdp.eval("document.querySelectorAll('.activity-view-row').length"),0);
    assert.deepEqual(previewRequests,Array(viewCases.length*2+1).fill(['POST','']));
    assert.deepEqual(resumeRequests,Array(viewCases.length*2).fill(['POST','']));
    assert.equal(exposedSearch,false,'Search belongs in protected POST bodies, not request URLs');
    // A DOM acknowledgement can precede the final navigation's stylesheet and
    // script requests. Drain interception before closing its CDP connection.
    await cdp.until("document.readyState==='complete'");
    await cdp.call('Fetch.disable');
    assert.deepEqual(errors,[]);assert.deepEqual(external,[]);
    fs.writeFileSync(path.join(artifacts,'browser-report.json'),JSON.stringify({passed:true,cases,viewCases,staleConfirmationRefused:true,interactions:['superseded search fenced','native Enter disclosure','append retains open row','unique cursor rows','focus after append','search input and pointer Clear filters','503 keeps rows','retry exact cursor','invalid dates block request','composed filters retained in cursor','200% extreme cents'],errors,external,ownedRoot:root},null,2));
    console.log(JSON.stringify({passed:true,renderCases:cases.length,interactions:11,viewCases,artifacts,ownedRoot:root}));
  } catch (error) {
    console.error(JSON.stringify({errors,external,requests, state:cdp?await cdp.eval("({overflow:[...document.querySelectorAll('main *')].filter(n=>n.getClientRects().length&&n.getBoundingClientRect().right>innerWidth+1).map(n=>({tag:n.tagName,cls:n.className,parent:n.parentElement.outerHTML.slice(0,600),text:n.textContent.slice(0,80),width:n.getBoundingClientRect().width})).slice(0,20),trace:window.activityTrace,path:location.href,error:document.getElementById('activity-read-error')?.outerHTML,loading:document.getElementById('activity-loading')?.outerHTML,rows:document.querySelectorAll('.tx-row').length,buttons:[...document.querySelectorAll('.load-more')].map(n=>n.textContent)})"):null}));
    throw error;
  } finally {
    if(cdp)cdp.ws.close();
    await Promise.all([chrome,server].map(child=>new Promise(resolve=>{
      if(child.exitCode!==null){resolve();return;}
      child.once('exit',resolve);child.kill('SIGTERM');
      setTimeout(()=>{if(child.exitCode===null)child.kill('SIGKILL');},3000).unref();
    })));
    if(serverErrors)fs.writeFileSync(path.join(artifacts,'server.log'),serverErrors);
    fs.writeFileSync(path.join(artifacts,'cleanup.json'),JSON.stringify({serverExited:server.exitCode!==null||server.signalCode!==null,chromeExited:chrome.exitCode!==null||chrome.signalCode!==null}));
  }
}
main().catch(error=>{console.error(error);process.exitCode=1;});
