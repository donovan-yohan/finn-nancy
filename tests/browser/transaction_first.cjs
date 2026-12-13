/* Exercise the normal Home → exact Activity → reversible review journey. */
'use strict';
const assert = require('node:assert/strict');

module.exports = async function transactionFirst({cdp, visit, theme, click, screenshot}) {
  const month = '2026-07';
  const displayed = "document.querySelector('[data-spending-cents]')?.dataset.spendingCents";
  const ids = () => cdp.eval("[...document.querySelectorAll('[data-activity-id]')].map(n=>n.dataset.activityId)");
  const results = [];
  let searchReads = 0;
  cdp.listeners.push(event => {
    if (event.method === 'Network.requestWillBeSent' && new URL(event.params.request.url).pathname === '/transactions') searchReads++;
  });
  for (const [width, appearance] of [[390, 'light'], [1440, 'dark']]) {
    await cdp.call('Emulation.setDeviceMetricsOverride', {width,height:844,deviceScaleFactor:1,mobile:width<500});
    await visit(`/?month=${month}`);
    await theme(appearance);
    await cdp.until(`(()=>{const a=document.querySelector('.home-spending .btn');const style=getComputedStyle(a);const p=style.color.match(/\\d+/g).map(Number);return ${appearance === 'light' ? 'p.every(v=>v<90)' : 'p.every(v=>v>170)'};})()`);
    assert.equal(await cdp.eval(displayed), '6500');
    await screenshot(`transaction-first-home-${width}`);
    await click('[data-spending-cents]');
    await cdp.until(`location.pathname==='/activity' && location.search.includes('contributors=1') && ${displayed}==='6500'`);
    const all = await ids();
    assert.deepEqual(all.map(id=>id.split(':')[0]), ['statement','ledger']);
    await click('.activity-cohort-filters > summary');
    await click('#activity-search');
    await cdp.call('Input.insertText', {text: 'market'});
    await cdp.until(`${displayed}==='2500' && document.querySelectorAll('[data-activity-id]').length===1`);
    await click('.activity-modes button[value="confirmed"]');
    await cdp.until(`location.search.includes('selection=confirmed') && ${displayed}==='0' && document.querySelector('#activity-search')?.value==='market'`);
    assert.deepEqual(await ids(), []);
    await click('#activity-search');
    const readsBeforeEnter = searchReads;
    for (const type of ['keyDown', 'keyUp']) await cdp.call('Input.dispatchKeyEvent', {
      type, key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 36,
      ...(type === 'keyDown' ? {text: '\r', unmodifiedText: '\r'} : {}),
    });
    await cdp.until(`location.search.includes('selection=confirmed') && ${displayed}==='0' && document.querySelector('#tx')?.getAttribute('aria-busy')!== 'true'`);
    for (let i=0; searchReads === readsBeforeEnter && i<20; i++) await new Promise(resolve => setTimeout(resolve, 20));
    assert.equal(searchReads, readsBeforeEnter+1, 'Enter applies the search without switching modes');
    await visit(`/activity?month=${month}&mode=all&contributors=1`);
    const staged = '[data-activity-id^="statement:"]';
    const actions = `${staged} + .activity-row-actions`;
    assert.equal(await cdp.eval(`(()=>{const b=document.querySelector(${JSON.stringify(actions+' button[value="flag"]')}).getBoundingClientRect(), r=document.querySelector(${JSON.stringify(staged)});return b.width>=48&&b.height>=48&&!r.open&&document.documentElement.scrollWidth<=innerWidth;})()`), true);
    await screenshot(`transaction-first-activity-${width}`);
    await cdp.eval(`document.querySelector(${JSON.stringify(staged)}).scrollIntoView({block:'center',behavior:'instant'})`);
    await screenshot(`transaction-first-rows-${width}`, true);
    await click(`${actions} button[value="flag"]`);
    await cdp.until(`location.hash.startsWith('#statement-') && document.querySelector('button[value="unflag"]')?.getAttribute('aria-pressed')==='true' && ${displayed}==='6500'`);
    await click(`${staged} summary`);
    await click(`${staged} button[value="wrong"]`);
    await cdp.until("!location.search.includes('contributors') && document.querySelector('button[value=undo_wrong]')?.checkVisibility()");
    await visit(`/?month=${month}`);
    assert.equal(await cdp.eval(displayed), '4000');
    await visit(`/activity?month=${month}&triage=wrong`);
    assert.deepEqual(await ids(), [all[0]]);
    await click(`${actions} button[value="undo_wrong"]`);
    await cdp.until(`location.search.includes('triage=wrong') && document.querySelector('.tx-empty h2')?.textContent==='No matching activity.'`);
    await visit(`/activity?month=${month}&triage=flagged`);
    assert.deepEqual(await ids(), [all[0]]);
    await click(`${actions} button[value="unflag"]`);
    await cdp.until("document.querySelector('.tx-empty h2')?.textContent==='No matching activity.'");
    await visit(`/?month=${month}&mode=confirmed`);
    assert.equal(await cdp.eval(displayed), '4000');
    await click('[data-spending-cents]');
    await cdp.until(`location.search.includes('mode=confirmed') && ${displayed}==='4000'`);
    assert.deepEqual(await ids(), [all[1]]);
    const plaidMonth = '2026-08';
    await visit(`/?month=${plaidMonth}`);
    assert.equal(await cdp.eval(displayed), '1725');
    await click('[data-spending-cents]');
    await cdp.until(`location.search.includes('month=${plaidMonth}') && ${displayed}==='1725'`);
    const [plaid] = await ids();
    assert.ok(plaid.startsWith('plaid:'));
    assert.equal(await cdp.eval("!document.querySelector('.tx-row').open && !document.body.textContent.includes('Generated private merchant descriptor')"), true);
    await screenshot(`transaction-first-plaid-${width}`);
    await click('[data-activity-id^="plaid:"] + .activity-row-actions button[value="recognize"]');
    await cdp.until("location.hash.startsWith('#plaid-') && document.querySelector('button[value=unrecognize]')?.getAttribute('aria-pressed')==='true'");
    await visit(`/?month=${plaidMonth}&mode=confirmed`);
    assert.equal(await cdp.eval(displayed), '1725');
    await click('[data-spending-cents]');
    await cdp.until(`location.search.includes('mode=confirmed') && ${displayed}==='1725'`);
    assert.deepEqual(await ids(), [plaid]);
    await click('[data-activity-id^="plaid:"] + .activity-row-actions button[value="unrecognize"]');
    await cdp.until(`${displayed}==='0' && document.querySelector('.tx-empty')`);
    results.push({width, appearance, all: 6500, confirmed: 4000, flag: true, wrong: true, undo: true,
      liveSearchMode: true, plaidOnly: true, recognize: true});
  }
  const privateView = await savedViewJourney({cdp, visit, click, screenshot});
  return {results, privateView};
};

async function savedViewJourney({cdp, visit, click, screenshot}) {
  const canary = 'gEnErAtEd MaRkEt';
  const requests = [];
  let observe = false;
  cdp.listeners.push(event => {
    if (observe && event.method === 'Network.requestWillBeSent') {
      const {method, url} = event.params.request;
      if (new URL(url).pathname.startsWith('/activity') || new URL(url).pathname === '/transactions') {
        requests.push({method, url});
      }
    }
  });
  const safe = () => assert.deepEqual(requests.filter(({url}) => {
    const parsed = new URL(url);
    return parsed.searchParams.has('q') || decodeURIComponent(url.replace(/\+/g, ' ')).includes(canary);
  }), [], 'Private search escaped in an actual outgoing URL');
  const allRows = "[...document.querySelectorAll('[data-activity-id]')].map(node=>node.dataset.activityId)";
  const selected = (mode) => `document.readyState==='complete' && document.querySelector('.activity-modes button[value=${mode}]')?.getAttribute('aria-current')==='true'`;
  await visit('/activity');
  observe = true;
  const saved = await cdp.eval(`(async()=>{
    const form = new URLSearchParams({q:${JSON.stringify(canary)},date_from:'2026-06-01',date_to:'2026-06-30'});
    const preview = await fetch('/activity/save-view', {method:'POST',body:form});
    const doc = new DOMParser().parseFromString(await preview.text(),'text/html');
    form.set('confirmation',doc.querySelector('#cancel-preview input[name=confirmation]').value);
    form.set('name','Generated private market view');
    const created = await fetch('/activity/views', {method:'POST',body:form});
    return new URL(created.url).pathname;
  })()`);
  assert.match(saved, /^\/activity\/views\/[0-9a-f]{32}$/);
  await visit('/activity');
  await click('#saved-views > summary');
  await click(`.activity-view-row>a[href="${saved}"]`);
  await cdp.until(`location.pathname===${JSON.stringify(saved)} && !!document.querySelector('#opened-view')`);
  const first = await cdp.eval(allRows);
  assert.equal(first.length, 50);
  await click('.activity-modes button[value=confirmed]');
  await cdp.until(selected('confirmed'));
  safe(); // Baseline RED: native mode navigation exposes the persisted query.
  assert.deepEqual(await cdp.eval(allRows), []);
  assert.match(await cdp.eval("document.querySelector('#opened-view').textContent"), /Generated private market view/);
  await click('.activity-modes button[value=all]');
  await cdp.until(selected('all'));
  assert.deepEqual(await cdp.eval(allRows), first);
  const liveSearch = async (value, count) => {
    await click('#activity-search');
    await cdp.eval('document.activeElement.select()');
    await cdp.call('Input.insertText',{text:value});
    await cdp.until(`document.querySelectorAll('[data-activity-id]').length===${count}`);
  };
  await liveSearch(canary+' 000', 1);
  assert.equal(await cdp.eval("document.querySelector('#opened-view')?.checkVisibility()||false"),false);
  // Apply can post back to the same URL with the same live result count.
  await cdp.eval('window.beforeApply = true');
  await click('#activity-filters .tx-toolbar button:not([formaction])');
  await cdp.until("!window.beforeApply && location.pathname==='/activity/filter' && document.readyState==='complete' && document.querySelectorAll('[data-activity-id]').length===1");
  await click('.activity-modes button[value=confirmed]');
  await cdp.until(selected('confirmed'));
  assert.deepEqual(await cdp.eval(allRows), []);
  await click('.activity-modes button[value=all]');
  await cdp.until(selected('all'));
  assert.equal((await cdp.eval(allRows)).length,1);
  safe();

  await visit(saved);
  await click('.tx-toolbar button[formaction="/activity/save-view"]');
  await cdp.until("location.pathname==='/activity/save-view' && document.querySelector('#cancel-preview')");
  await click('button[form=cancel-preview]');
  await cdp.until("location.pathname==='/activity/resume' && document.readyState==='complete'");
  assert.deepEqual(await cdp.eval(allRows), first);
  await liveSearch(canary+' 000', 1);
  await liveSearch(canary, 50);
  assert.deepEqual(await cdp.eval(allRows), first);
  await click('.activity-modes button[value=confirmed]');
  await cdp.until(selected('confirmed'));
  assert.deepEqual(await cdp.eval(allRows), []);
  await click('.activity-modes button[value=all]');
  await cdp.until(selected('all'));
  assert.deepEqual(await cdp.eval(allRows), first);
  await click('.load-more');
  await cdp.until("document.querySelectorAll('[data-activity-id]').length===64");
  const complete = await cdp.eval(allRows);
  assert.equal(new Set(complete).size,64);
  const last = `[data-activity-id="${complete.at(-1)}"]`;
  await click(`${last} summary`);
  await click(`${last} button[value=wrong]`);
  await cdp.until("location.pathname==='/activity/review' && document.querySelector('button[value=undo_wrong]')?.checkVisibility()");
  assert.equal(await cdp.eval("document.getElementById('review-receipt').dataset.fnMotion"),'accepted');
  assert.deepEqual(await cdp.eval(allRows), [complete.at(-1)]);
  await screenshot('transaction-first-private-review');
  // Replaying the exact operation acknowledges it, but is not a new review.
  await cdp.call('Page.reload', {ignoreCache:true});
  await cdp.until("performance.getEntriesByType('navigation')[0]?.type==='reload' && document.readyState==='complete'");
  assert.equal(await cdp.eval("document.getElementById('review-receipt')?.textContent"),'Review saved.');
  assert.equal(await cdp.eval("document.getElementById('review-receipt').hasAttribute('data-fn-motion')"),false);
  assert.deepEqual(await cdp.eval(allRows), [complete.at(-1)]);
  await click('button[value=undo_wrong]');
  await cdp.until("location.pathname==='/activity/review' && document.readyState==='complete' && document.body.textContent.includes('Review saved.') && !document.querySelector('button[value=undo_wrong]')");
  assert.deepEqual(await cdp.eval(allRows), [complete.at(-1)]);
  safe();
  const history = await cdp.call('Page.getNavigationHistory');
  assert.equal(history.entries.some(({url})=>decodeURIComponent(url.replace(/\+/g,' ')).includes(canary)),false);
  assert.ok(requests.some(({method,url}) => method==='POST' && new URL(url).pathname==='/activity/filter'));
  assert.ok(requests.filter(({method,url}) => method==='POST' && new URL(url).pathname==='/activity/resume').length >= 2);
  return {opened:true, cancelled:true, confirmedAll:true, liveSearch:true, apply:true, pages:complete.length, undo:true, noQueryInRequests:true};
}
