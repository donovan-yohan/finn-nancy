/* Generated Home only. Hold real responses after rendering, not the submit handler. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {setTimeout: pause} = require('node:timers/promises');

module.exports = async function({cdp, base, data, click, key, march, tabToMonth, el, view, navigations}) {
  const hold = path.join(data,'hold-march'), log = path.join(data,'march-gets');
  const count = () => fs.readFileSync(log,'utf8').trim().split('\n').length;
  const stats = "document.querySelector('.home-stats').ariaLabel";
  const failed = new Set();
  let marchId, submits = 0;
  const enters = [], pending = [];
  cdp.listeners.push(({method,params}) => {
    if (method==='Runtime.consoleAPICalled') {
      const [marker,...values]=params.args.map(arg=>arg.value);
      if(marker==='home-test:enter') enters.push(values);
      if(marker==='home-test:submit') submits++;
      if(marker==='home-test:pending') pending.push(values);
    }
    if (method==='Network.requestWillBeSent' && params.type==='Document' &&
        params.request.url===base+'/?month=2026-03') marchId=params.requestId;
    if (method==='Network.loadingFailed' && params.canceled) failed.add(params.requestId);
  });
  async function until(test, description) {
    for(let i=0;i<200;i++) { if(test()) return; await pause(20); }
    throw Error(description);
  }
  async function june() {
    await cdp.eval('window.departingHomeTest=true');
    await cdp.call('Page.navigate',{url:base+'/'});
    await cdp.until(`!window.departingHomeTest && document.readyState==='complete' && ${el}?.value==='2026-06' && location.search===''`);
  }
  const chooseMarch = () => cdp.eval(`const m=${el}; m.value='2026-03'; m.dispatchEvent(new Event('change',{bubbles:true}));`);
  const results = {};
  const enter = {key:'Enter',code:'Enter',windowsVirtualKeyCode:13,nativeVirtualKeyCode:36};
  await june();
  await tabToMonth();
  const layout=`[${el},document.querySelector('.home-spending')].map(n=>{
    const {x,y,width,height}=n.getBoundingClientRect();return [x,y+scrollY,width,height];
  })`;
  const idle=await cdp.eval(layout);
  await key('2','Digit2',50,19,'2');
  assert.equal(await cdp.eval(`${el}.value`),'2026-03');
  assert.deepEqual(await cdp.eval(layout),idle,'Revealing View moved the select or totals');
  await cdp.eval(`fnMotion.onNativeSubmit(()=>console.debug('home-test:pending',${view}.dataset.fnMotion,JSON.stringify(${layout})));
    ${el}.form.addEventListener('keydown',e=>{if(e.key==='Enter') console.debug('home-test:enter',e.isTrusted,e.repeat);}); ${el}.form.addEventListener('submit',()=>console.debug('home-test:submit'));`);
  const start = count(), navStart = navigations().length;
  fs.writeFileSync(hold,'',{flag:'wx'});
  try {
    for(let i=0;i<4;i++) {
      const repeat = i>0;
      await cdp.call('Input.dispatchKeyEvent',{type:'keyDown',...enter,text:'\r',unmodifiedText:'\r',autoRepeat:repeat});
      // On RED, wait for each duplicate to reach the server before the next
      // repeat can cancel it. On GREEN only the first key actuates the form.
      await until(()=>enters.length===i+1 && count()===start+submits,'unobserved key or March response');
    }
    assert.deepEqual(pending,[['pending',JSON.stringify(idle)]],'Held GET changed the period layout');
    assert.deepEqual(enters,[[true,false],[true,true],[true,true],[true,true]]);
  } finally { fs.unlinkSync(hold); }
  await cdp.call('Input.dispatchKeyEvent',{type:'keyUp',...enter});
  await march();
  results.heldEnter = [navigations().length-navStart,count()-start];

  // Sample both rejection boundaries independently on the predecessor as well:
  // cancel the native submit, or stop a real navigation after server receipt.
  for(const mode of ['canceled','aborted','noRequestSubmit']) {
    let init;
    if(mode==='noRequestSubmit') init=await cdp.call('Page.addScriptToEvaluateOnNewDocument',
      {source:'HTMLFormElement.prototype.requestSubmit=undefined'});
    try { await june(); } finally {
      if(init) await cdp.call('Page.removeScriptToEvaluateOnNewDocument',{identifier:init.identifier});
    }
    const before=count(), first=navigations().length;
    if(mode==='canceled') await cdp.eval(`${el}.form.addEventListener('submit',e=>{e.preventDefault();window.canceled=e.defaultPrevented;},{once:true})`);
    if(mode==='aborted') fs.writeFileSync(hold,'',{flag:'wx'});
    try {
      await chooseMarch();
      if(mode==='canceled') assert.equal(await cdp.eval('window.canceled'),true);
      if(mode==='aborted') {
        await until(()=>count()===before+1 && navigations().length===first+1,'March did not reach server');
        const stopped=marchId;
        await cdp.call('Page.stopLoading');
        await until(()=>failed.has(stopped),'expected native cancellation of the held document');
      }
    } finally { if(mode==='aborted') fs.unlinkSync(hold); }
    assert.equal(await cdp.eval(`${el}.value`),'2026-03');
    assert.equal(await cdp.eval(stats),'Recorded totals for 2026-06');
    const visible=await cdp.eval(`${view}.checkVisibility() && !${view}.disabled`);
    const initial=[navigations().length-first,count()-before];
    if(visible) {
      // Strict hit-tested pointer click on the existing View; no new selection.
      await click('.home-month button');await march();
    }
    results[mode]={initial,visible,final:[navigations().length-first,count()-before]};
  }
  const expected = {heldEnter:[1,1],
    canceled:{initial:[0,0],visible:true,final:[1,1]},
    aborted:{initial:[1,1],visible:true,final:[2,2]},
    noRequestSubmit:{initial:[0,0],visible:true,final:[1,1]}};
  console.log('Home navigation recovery (browser/server GETs): '+JSON.stringify(results));
  assert.deepEqual(results,expected);
  return results;
};
