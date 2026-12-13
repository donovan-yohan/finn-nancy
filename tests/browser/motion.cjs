/* Mounted Activity, generated records only. Run via workspace_ui.cjs --motion-only. */
'use strict';
const assert = require('node:assert/strict');

function audit() {
  const $ = selector => document.querySelector(selector);
  const frames = [], saved = $('#saved-views'), rows = $('#tx');
  const sample = () => [saved.getBoundingClientRect().height, rows.getBoundingClientRect().top + scrollY];
  function record() {
    frames.length = 0;
    window.done = false;
    frames.push(sample());
    requestAnimationFrame(async () => {
      const animation = document.getAnimations().find(a=>a.id==='fn-presence');
      if (animation) {
        animation.pause();
        for (const t of [0,.15,.35,.65]) {
          animation.currentTime=t*animation.effect.getTiming().duration;
          await new Promise(requestAnimationFrame);
          frames.push(sample());
          const fold=animation.effect.target;
          if (!fold.open && t===.15 && fold.querySelector('input:not([type=hidden])')) {
            const field=fold.querySelector('input:not([type=hidden])');
            field.focus({preventScroll:true});
            window.inertExit=field!==document.activeElement;
            window.paintedExit=field.checkVisibility();
          }
        }
        animation.play();
        await animation.finished;
      }
      frames.push(sample());
      window.done = true;
    });
  }
  saved.addEventListener('click', event => { if (event.target.closest('summary')) record(); }, true);
  const submits = [], controls = [...document.querySelectorAll('.tx-toolbar>*')];
  const boxes = () => controls.map(node=>{const {x,y,width,height}=node.getBoundingClientRect();return [x,y+scrollY,width,height];});
  fnMotion.onNativeSubmit((form,button)=>{
    submits.push([form.id,button?.value]);
    requestAnimationFrame(()=>console.debug('native-mark',form.id,button.value,button.dataset.fnMotion,
      button.disabled,button===document.activeElement,JSON.stringify(boxes())===JSON.stringify(window.audit.before)));
  });
  window.audit = {frames, saved, rows, sample, $, submits, boxes, before:boxes()};
}

function travel(frames, direction) {
  const first = frames[0], last = frames.at(-1);
  for (const k of [0,1]) {
    assert.ok((last[k]-first[k])*direction>4, JSON.stringify(frames));
    assert.ok(frames.some(v=> (v[k]-first[k])*direction>1 && (last[k]-v[k])*direction>1),
      'No intermediate frame '+JSON.stringify(frames));
  }
  for (const [height,top] of frames) assert.ok(Math.abs(top-height-first[1]+first[0])<1);
}

module.exports = async ({cdp,base,visit,theme,click,screenshot,hold}) => {
  const results=[], native=[];
  cdp.listeners.push(({method,params})=>{
    if (method==='Runtime.consoleAPICalled' && params.args[0]?.value==='native-mark') {
      native.push(params.args.slice(1).map(arg=>arg.value));
    }
  });
  const checkNative=async(value)=>{
    for(let i=0; !native.length && i<120;i++) await new Promise(resolve=>setTimeout(resolve,25));
    assert.deepEqual(native.splice(0),[['activity-filters',value,'pending',false,true,true]]);
  };
  const measure=async(selector,direction)=>{
    await click(selector);
    await cdp.until('window.done');
    const frames=await cdp.eval('audit.frames');
    travel(frames,direction);
    return frames;
  };
  for (const [width,appearance] of [[390,'light'],[1440,'dark']]) {
    await cdp.call('Emulation.setDeviceMetricsOverride',{width,height:844,deviceScaleFactor:1,mobile:width<500});
    await visit('/activity'); await theme(appearance);
    // Exercise a classic scrollbar even on Macs with overlay scrollbars.
    if (width===1440) await cdp.eval(`(()=>{
      const style=document.createElement('style');
      style.textContent='::-webkit-scrollbar{width:15px}';
      document.head.append(style);
    })()`);
    await cdp.eval(`(${audit})()`);
    await screenshot(`closed-${width}`);
    const open=await measure('#saved-views>summary',1);
    await screenshot(`open-${width}`);
    const close=await measure('#saved-views>summary',-1);
    assert.deepEqual(close.at(-1),open[0]);
    const stable=await cdp.eval(`(async()=>{
      const button=audit.$('.tx-toolbar button[formaction]'),name=button.textContent;
      const handle=fnMotion.begin(button), frames=[];
      for(const phase of ['pending','accepted']){
        if(phase==='accepted')handle.finish('accepted');
        for(let i=0;i<4;i++){
          await new Promise(requestAnimationFrame);
          if(button.textContent!==name || button.disabled || button.dataset.fnMotion!==phase ||
              JSON.stringify(audit.boxes())!==JSON.stringify(audit.before))return false;
          frames.push(getComputedStyle(button,'::before').animationName);
        }
      }
      fnMotion.begin(button).finish('cancelled');
      return frames;
    })()`);
    assert.deepEqual(stable,[...Array(4).fill('fn-spin'),...Array(4).fill('fn-check')]);
    results.push({width,appearance,open,close,stable});
  }
  // Exercise a synchronous mutation, interruption and reversal on the real
  // error slot. Business eligibility changes with hidden, never a timer.
  const reversal=await cdp.eval(`(async()=>{
    const {rows,$}=audit, panel=$('#activity-read-error'), region=panel.parentElement;
    const point=()=>[region.getBoundingClientRect().height,rows.getBoundingClientRect().y];
    const sample=async()=>{
      const animations=document.getAnimations().filter(a=>a.id==='fn-presence');
      for(const a of animations){a.pause();a.currentTime=.2*a.effect.getTiming().duration;}
      await new Promise(requestAnimationFrame);
      return point();
    };
    let calls=0;
    const first=point();
    const result=fnMotion.change(region,()=>{panel.hidden=false;return ++calls;});
    const middle=await sample(),opacity=Number(getComputedStyle(panel).opacity);
    fnMotion.change(region,()=>{panel.hidden=true;calls++;});
    const reversed=point(),gone=!panel.checkVisibility(),exiting=await sample();
    for(const a of document.getAnimations().filter(a=>a.id==='fn-presence'))a.finish();
    await new Promise(requestAnimationFrame);
    return {first,middle,reversed,gone,exiting,end:point(),calls,result,opacity};
  })()`);
  assert.equal(reversal.calls,2);assert.equal(reversal.result,1);assert.ok(reversal.gone);
  assert.ok(reversal.opacity>0 && reversal.opacity<1);
  assert.deepEqual(reversal.first,reversal.end);
  assert.deepEqual(reversal.middle,reversal.reversed);
  travel([reversal.reversed,reversal.exiting,reversal.end],-1);
  const states=await cdp.eval(`(()=>{
    const {rows,$}=audit, a=$('.tx-toolbar button'), b=$('.tx-toolbar button[formaction]');
    const scope={}, stale=fnMotion.begin(a,scope), next=fnMotion.begin(b,scope);
    stale.finish('accepted',rows);
    const pending=[a.dataset.fnMotion,b.dataset.fnMotion,rows.dataset.fnMotion];
    next.finish('refused');next.finish('accepted');
    for(const result of ['pending','cancelled','ready','uncertain'])fnMotion.begin(b).finish(result);
    const none=document.querySelectorAll('[data-fn-motion]').length;
    const prior=fnMotion.begin(a);fnMotion.begin(b).finish('refused');prior.finish('accepted',b);
    const late=b.dataset.fnMotion;
    const handle=fnMotion.begin(a);handle.finish('accepted');
    return {pending,none,late,accepted:a.dataset.fnMotion,name:a.textContent,
      ink:getComputedStyle(a,'::before').animationName,boxes:audit.boxes(),before:audit.before};
  })()`);
  assert.deepEqual(states.pending,[null,'pending',null]);assert.equal(states.none,0);
  assert.equal(states.late,undefined);assert.equal(states.accepted,'accepted');
  assert.equal(states.ink,'fn-check');assert.deepEqual(states.boxes,states.before);
  await screenshot('accepted-decoration');
  await cdp.eval(`fnMotion.begin(audit.$('.tx-toolbar button')).finish('cancelled')`);
  const releaseRead=hold('/transactions');
  await click('#activity-search');
  await cdp.call('Input.insertText',{text:'Generated market 000'});
  const pending = `[data-fn-motion="pending"]`;
  await cdp.until(`document.querySelector('.tx-toolbar button${pending}')`);
  assert.equal(await cdp.eval(`document.activeElement.id==='activity-search' && audit.submits.length===0 &&
    JSON.stringify(audit.boxes())===JSON.stringify(audit.before) && audit.rows.querySelectorAll('.tx-row').length>1`),true);
  await screenshot('typeahead');
  await cdp.eval(`document.addEventListener('htmx:afterSwap',()=>{
    const box=audit.rows, a=box.getAnimations().find(a=>a.id==='fn-presence');
    if(!a)return;
    a.pause();const at=t=>{a.currentTime=t*a.effect.getTiming().duration;return box.getBoundingClientRect().height;};
    window.swap=[at(0),at(.35),at(1)];a.finish();
  },{once:true})`);
  await releaseRead();
  await cdp.until(`!document.querySelector('${pending}') && audit.rows.querySelectorAll('.tx-row').length===1`);
  assert.equal(await cdp.eval('document.querySelectorAll("[data-fn-motion]").length'),0);
  const swap=await cdp.eval('window.swap');
  assert.ok(swap && swap[0]>swap[1] && swap[1]>swap[2],JSON.stringify(swap));
  const releasePreview=hold('/activity/save-view');
  await click('.tx-toolbar button[formaction]');
  await checkNative('');
  await screenshot('preview',true);
  await releasePreview();
  await cdp.until(`location.pathname==='/activity/save-view' && document.querySelector('#view-name')`);
  await click('form[action="/activity/views"] button:not([form])');
  assert.equal(await cdp.eval(`!!document.querySelector('${pending}')`),false,'invalid submit');
  await click('#view-name');
  await cdp.call('Input.insertText',{text:'Generated test view'});
  await click('form[action="/activity/views"] button:not([form])');
  await cdp.until(`location.pathname.startsWith('/activity/views/') && document.querySelector('#opened-view')`);
  await visit('/activity');
  await cdp.eval(`(${audit})()`);
  await measure('#saved-views>summary',1);
  await measure('#saved-views details>summary',1);
  await measure('#saved-views details>summary',-1);
  assert.equal(await cdp.eval('window.inertExit'),true,'No focusable closing fields');
  assert.equal(await cdp.eval(`audit.saved.querySelector('a').textContent`),'Generated test view');
  assert.equal(await cdp.eval('window.paintedExit || !CSS.supports("interactivity:inert")'),true,'Closing content remains painted');
  // Exercise both a canceled submit and a navigation stopped during the response.
  await cdp.eval(`window.addEventListener('submit',e=>e.preventDefault(),{capture:true,once:true});`);
  await click('.activity-modes button[value=confirmed]');
  await cdp.eval('new Promise(resolve=>requestAnimationFrame(()=>resolve(true)))');
  assert.equal(await cdp.eval(`audit.submits.length`),0);
  const stopMode=hold('/activity');
  await click('.activity-modes button[value=confirmed]');
  await checkNative('confirmed');
  await stopMode(true);
  await cdp.until(`!document.querySelector('${pending}') && !location.search`);
  const releaseMode=hold('/activity');
  await click('.activity-modes button[value=confirmed]');
  await checkNative('confirmed');
  await releaseMode();
  await cdp.until(`location.search.includes('selection=confirmed') && document.readyState==='complete'`);
  await cdp.call('Network.setCacheDisabled',{cacheDisabled:false});
  await cdp.call('Network.setBypassServiceWorker',{bypass:false});
  await visit('/activity');
  await cdp.eval(`window.addEventListener('pageshow',event=>window.restored=event.persisted)`);
  await cdp.eval(`window.late=fnMotion.begin(document.querySelector('.tx-toolbar button'));`);
  const history=await cdp.call('Page.getNavigationHistory');
  await click('.fn-nav a[href="/"]');
  await cdp.until(`location.pathname==='/' && document.readyState==='complete'`);
  await cdp.call('Page.navigateToHistoryEntry',{entryId:history.entries[history.currentIndex].id});
  await cdp.until(`location.pathname==='/activity' && document.readyState==='complete'`);
  assert.equal(await cdp.eval('window.restored'),true,'Genuine BFCache restore');
  assert.equal(await cdp.eval(`window.late.finish('accepted');document.querySelectorAll('[data-fn-motion]').length`),0);
  const reduce=value=>cdp.call('Emulation.setEmulatedMedia',{features:[{name:'prefers-reduced-motion',value}]});
  assert.equal(await cdp.eval(`new Promise(resolve=>{
    const n=document.querySelector('#saved-views');n.open=false;n.querySelector('summary').click();
    requestAnimationFrame(()=>{
      const a=n.getAnimations().find(a=>a.id==='fn-presence');a?.pause();resolve(!!a);
    });
  })`),true);
  await reduce('reduce');
  await cdp.until(`!document.getAnimations().some(a=>a.id==='fn-presence')`);
  await visit('/activity?mode=all');
  await click('#saved-views>summary');
  const reduced=await cdp.eval(`(()=>{
    const saved=document.querySelector('#saved-views'), button=document.querySelector('.tx-toolbar button');
    const handle=fnMotion.begin(button),busy=button.dataset.fnMotion;
    handle.finish('accepted');
    return [saved.open,busy,button.dataset.fnMotion,getComputedStyle(button,'::before').animationName,
      document.getAnimations().some(a=>a.id==='fn-presence')];
  })()`);
  assert.deepEqual(reduced,[true,'pending','accepted','none',false]);
  await reduce('no-preference');
  await cdp.call('Emulation.setScriptExecutionDisabled',{value:true});
  await cdp.call('Page.navigate',{url:base+'/activity'});
  await cdp.until(`location.search==='' && document.readyState==='complete' && !window.fnMotion`);
  await click('#saved-views>summary');
  assert.equal(await cdp.eval(`document.querySelector('#saved-views').open && document.querySelector('#saved-views a').checkVisibility()`),true);
  await click('.activity-modes button[value=confirmed]');
  await cdp.until(`location.search.includes('selection=confirmed') && document.readyState==='complete' && !window.fnMotion`);
  await cdp.call('Emulation.setScriptExecutionDisabled',{value:false});
  return {results,restored:true,noScript:true,reduced,swap,reversal};
};
