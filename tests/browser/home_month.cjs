/* Same generated Home task on the native GET form and its enhancement. */
'use strict';
const assert = require('node:assert/strict');

module.exports = async function homeMonth({cdp, base, click, screenshot, data}) {
  const requests = [], results = [];
  cdp.listeners.push(message => {
    if (message.method !== 'Network.requestWillBeSent') return;
    const {request, type} = message.params;
    requests.push({method: request.method, path: new URL(request.url).pathname,
      query: new URL(request.url).search, type});
  });
  const navigations = () => requests.filter(r => r.type === 'Document');
  const el = "document.getElementById('home-month')";
  const view = "document.querySelector('.home-month button')";
  const latest = "document.querySelector('.home-period-link')";
  async function key(key, code, vk, mac, text, {opensPicker=false, modifiers=0}={}) {
    const packet = {key, code, windowsVirtualKeyCode:vk, nativeVirtualKeyCode:mac, modifiers};
    if (opensPicker) assert.equal(await cdp.eval(`document.activeElement===${el} && !${el}.matches(':open')`),true);
    await cdp.call('Input.dispatchKeyEvent', text ? {type:'keyDown', ...packet, text, unmodifiedText:text} : {type:'rawKeyDown', ...packet});
    try {
      // Read the native transition on press, not after another input (release).
      if (opensPicker) await cdp.until(`${el}.matches(':open')`);
    } finally {
      await cdp.call('Input.dispatchKeyEvent', {type:'keyUp', ...packet});
    }
  }
  async function march() {
    await cdp.until(`location.search==='?month=2026-03' && document.readyState==='complete' && ${el}?.value==='2026-03' && document.querySelector('.home-stats')?.ariaLabel==='Recorded totals for 2026-03'`);
    assert.deepEqual(await cdp.eval("[...document.querySelectorAll('.stat-number')].map(n=>n.textContent)"), ['$6,100.00','$2,405.29','$3,694.71']);
    assert.equal(await cdp.eval(`${latest}.textContent`), 'Latest period statement · 2026-06');
    assert.equal(await cdp.eval(`${latest}.getAttribute('href')`), '/statements?month=2026-06');
    assert.equal(await cdp.eval("document.querySelector('.stat-number:last-child[href*=statements]').getAttribute('href')"), '/statements?month=2026-03');
  }
  async function tabToMonth() {
    for (let i=0; i<20 && !(await cdp.eval(`document.activeElement===${el}`)); i++) {
      await key('Tab','Tab',9,48);
    }
    assert.equal(await cdp.eval(`document.activeElement===${el} && ${el}.matches(':focus-visible') && getComputedStyle(${el}).outlineStyle!=='none'`), true);
  }
  async function back(js = true) {
    const {currentIndex, entries} = await cdp.call('Page.getNavigationHistory');
    await cdp.call('Page.navigateToHistoryEntry', {entryId:entries[currentIndex-1].id});
    await cdp.until(`location.pathname==='/' && location.search==='' && document.readyState==='complete' && document.querySelector('.home-stats')?.ariaLabel==='Recorded totals for 2026-06'`);
    assert.equal(await cdp.eval("document.querySelector('.home-period').innerText.startsWith('2026-06')"),true);
    // Without script the browser can restore an unsubmitted form draft. The
    // applied period and totals must still come from the restored document.
    if (js) assert.equal(await cdp.eval(`${el}.value`),'2026-06');
  }
  for (const width of [390,1440]) {
    await cdp.call('Emulation.setDeviceMetricsOverride', {width,height:844,deviceScaleFactor:1,mobile:width<500});
    await cdp.call('Network.setCookie',{url:base,name:'finn_nancy_theme',value:width<500?'light':'dark',path:'/'});
    for (const js of [false,true]) {
      await cdp.call('Emulation.setScriptExecutionDisabled', {value:!js});
      await cdp.call('Page.navigate', {url:base+'/'});
      await cdp.until(`location.search==='' && document.readyState==='complete' && ${el}?.value==='2026-06' && typeof htmx==='${js?'object':'undefined'}'`);
      // Closing the native picker can background headless Chrome. The next
      // motion-aware click requires a visible animation frame.
      await cdp.call('Page.bringToFront');
      await cdp.until("document.visibilityState==='visible'");
      assert.equal(await cdp.eval(`${view}.checkVisibility()`), !js);
      const start = navigations().length;
      // Headless macOS does not expose OS picker rows as pointer targets. Count
      // actual page clicks separately from the one selectOption-style commit.
      let pageClicks = 0;
      await click('#home-month'); pageClicks++;
      assert.equal(await cdp.eval(`document.activeElement===${el}`),true);
      assert.equal(navigations().length, start);
      await key('Escape','Escape',27,53);
      await cdp.until(`!${el}.matches(':open')`);
      await cdp.call('Page.bringToFront');
      await cdp.eval(`(()=>{const m=${el}; m.value='2026-03'; m.dispatchEvent(new Event('input',{bubbles:true})); m.dispatchEvent(new Event('change',{bubbles:true}));})()`);
      if (!js) {
        assert.equal(navigations().length, start);
        await click('.home-month button'); pageClicks++;
      }
      await march();
      assert.deepEqual(navigations().slice(start).map(r=>[r.method,r.path,r.query]), [['GET','/','?month=2026-03']]);
      assert.equal(await cdp.eval('document.documentElement.scrollWidth<=innerWidth'), true);
      results.push({width,js,pageClicks,optionCommits:1,documentGETs:1});
      if (js) {
        assert.equal(await cdp.eval(`document.activeElement===${el}`),true);
        await screenshot('home-march-'+width);
        await back();
        assert.equal(await cdp.eval("document.querySelector('.home-review span').textContent"),'1 transaction isn’t in these totals yet.');
        assert.equal(await cdp.eval(`${latest}.textContent`),'Latest period statement');
        const row = await cdp.eval("document.querySelector('.tx-row:has(.tx-review)').id");
        assert.ok(await cdp.eval("document.querySelector('.home-review a').getBoundingClientRect().height>=48"));
        await screenshot('home-june-'+width);
        await click('.home-review a');
        await cdp.until("location.pathname==='/activity' && document.readyState==='complete' && document.querySelector('#filter-semantic-review')?.checked");
        assert.deepEqual(await cdp.eval("[...document.querySelectorAll('.tx-row')].map(n=>n.id)"),[row]);
        assert.equal(await cdp.eval("document.querySelector('.tx-amount').textContent.trim()"),'-$4.56 CAD');
      }
    }
  }
  // Operate the select and View with actual keyboard input, never assigning a value.
  for (const js of [false,true]) {
    await cdp.call('Emulation.setScriptExecutionDisabled',{value:!js});
    await cdp.call('Page.navigate',{url:base+'/'});
    await cdp.until(`location.search==='' && document.readyState==='complete' && ${el}?.value==='2026-06' && typeof htmx==='${js?'object':'undefined'}'`);
    const start = navigations().length;
    await tabToMonth();
    // Prove an ordinary Space opens a previously closed native picker. Space
    // directly after typeahead can instead belong to the option search.
    await key(' ','Space',32,49,' ',{opensPicker:true});
    await key('Escape','Escape',27,53);
    await cdp.until(`!${el}.matches(':open')`);
    assert.equal(navigations().length,start);
    await key('ArrowDown','ArrowDown',40,125);
    await key('Escape','Escape',27,53);
    await cdp.until(`!${el}.matches(':open')`);
    // On macOS ArrowDown opens the native menu; elsewhere it can preview March.
    if (await cdp.eval(`${el}.value==='2026-06'`)) await key('2','Digit2',50,19,'2');
    assert.equal(await cdp.eval(`${el}.value`),'2026-03');
    assert.equal(await cdp.eval("document.querySelector('.home-stats').ariaLabel"),'Recorded totals for 2026-06');
    assert.equal(navigations().length,start);
    if (js) {
      // Reopen a tentative choice, then cancel without leaving the keyboard.
      await key('ArrowDown','ArrowDown',40,125,undefined,{opensPicker:true,modifiers:1}); // Alt+Down
      await key('Escape','Escape',27,53);
      await cdp.until(`!${el}.matches(':open')`);
      await cdp.call('Page.bringToFront');
      assert.equal(await cdp.eval(`${el}.value==="2026-03" && document.activeElement===${el}`),true);
      assert.equal(navigations().length,start);
    } else {
      await key('Tab','Tab',9,48);
      assert.equal(await cdp.eval(`document.activeElement===${view}`),true);
    }
    await key('Enter','Enter',13,36,'\r');
    await march();
    assert.equal(navigations().length,start+1);
    await back(js);
  }
  const recovery = await require('./home_month_recovery.cjs')({cdp, base, data, click, key,
    march, tabToMonth, el, view, navigations});
  assert.deepEqual(requests.filter(r=>r.method!=='GET'),[]);
  return {monthTasks:results, keyboard:['no JS View','enhanced Enter'], recovery, writes:0};
};
