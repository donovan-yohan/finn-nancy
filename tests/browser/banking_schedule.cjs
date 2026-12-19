/* Exercises the real Connections controller, Link grant, preference writer and sync reads. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

module.exports = function schedules({c, base, root, cases, visit, click, set, settled, capture, pause}) {
  const fixture = base + '/__banking_fixture';
  const manifest = async () => (await fetch(fixture)).json();
  async function configure(route) {
    const response = await fetch(`${fixture}/${route}`, {method:'POST'});
    assert.equal(response.status, 200, route);
  }
  async function reload() {
    await c.eval('window.previousConnections = true');
    await visit('/connections');
    await c.until(`!window.previousConnections && !!document.querySelector('[data-onboarding-ready="true"]')`);
  }
  const card = id => `[data-connection="${id}"]`;
  const form = id => `${card(id)} [data-form="auto-sync"]`;
  const read = (id, fn) => c.eval(`(${fn})(document.querySelector('${card(id)}'),document.querySelector('${form(id)}'))`);
  const state = id => read(id, (bank, schedule) => ({
    enabled:schedule.elements.enabled.checked, locked:schedule.elements.enabled.disabled,
    seconds:Number(schedule.elements.interval_seconds.value), intervalDisabled:schedule.elements.interval_seconds.disabled,
    saveDisabled:schedule.querySelector('[data-save]').disabled, revision:Number(schedule.dataset.revision),
    dirty:!!schedule.querySelector('[data-unsaved][role=status]').textContent,
    message:schedule.querySelector('[data-feedback]').innerText,
    status:schedule.querySelector('[data-schedule-state]').dataset.scheduleState,
    reason:schedule.querySelector('[data-schedule-state]').innerText,
    next:schedule.querySelector('[data-schedule-state] time')?.dateTime || null,
    outcome:schedule.querySelector('[data-attempt]')?.dataset.attempt || null,
    last:bank.querySelector('[data-last-staged] time')?.dateTime || null,
    manualDisabled:bank.querySelector('[data-action="sync"]').disabled
  }));
  const viewport = width => c.call('Emulation.setDeviceMetricsOverride', {width,height:844,deviceScaleFactor:1,mobile:width<500});
  const reduce = value => c.call('Emulation.setEmulatedMedia', {features:[{name:'prefers-reduced-motion',value}]});
  const frames = () => c.eval('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
  const toggle = id => click(`${form(id)} label.form-switch`);
  const interval = (id, seconds) => set(`#auto-sync-${id}-interval`, String(seconds));
  const save = async id => { await click(`${form(id)} [data-save]`); await settled(); };
  const sync = async id => { await click(`${card(id)} [data-action="sync"]`); await settled(); };
  async function key(code, key, windowsVirtualKeyCode) {
    const event = {code, key, windowsVirtualKeyCode};
    await c.call('Input.dispatchKeyEvent', code === 'Enter' ? {type:'keyDown', text:'\r', ...event} : {type:'rawKeyDown', ...event});
    await c.call('Input.dispatchKeyEvent', {type:'keyUp', ...event});
  }
  async function afterLink(id) {
    // Do not navigate, re-fetch, scroll or focus anything before checking Link's own redraw.
    await frames();
    await c.eval(`Promise.allSettled(document.getAnimations().filter(a=>a.id==='fn-presence').map(a=>a.finished))`);
    await capture(`schedule-link-${id}`);
    const initial = await read(id, (bank, schedule) => ({
      forms:bank.querySelectorAll('form[data-form="auto-sync"]').length,
      accounts:bank.querySelectorAll('[data-editor]').length,
      focused:document.activeElement === bank.querySelector('h3'),
      visible:bank.querySelector('h3').getBoundingClientRect().top >= -1 && schedule.getBoundingClientRect().bottom <= innerHeight,
      intervals:[...schedule.elements.interval_seconds.options].map(option=>Number(option.value))
    }));
    assert.deepEqual(initial, {forms:1, accounts:id, focused:true, visible:true,
      intervals:[900,1800,3600,7200,14400,21600,43200,86400]});
    const initialState = await state(id);
    assert.equal(initialState.status, 'blocked');
    assert.match(initialState.reason, /save a schedule now.*include at least one active account/i);
    assert.equal(initialState.dirty, false);
    assert.ok(!initialState.enabled && !initialState.locked && initialState.intervalDisabled && initialState.saveDisabled);
    assert.equal(initialState.last, null);
    assert.equal(initialState.next, null);
    assert.equal(initialState.seconds, 3600);
    const before = await manifest();
    assert.deepEqual(before.schedules[id-1], {connection_id:id, enabled:0, interval_seconds:3600, revision:1});
    if (id === 1) {
      await reduce('reduce');
      await key('Tab', 'Tab', 9);
      assert.ok(await c.eval(`document.activeElement.matches('#auto-sync-1-enabled:focus-visible') && getComputedStyle(document.activeElement).outlineStyle !== 'none'`));
      await key('Space', ' ', 32);
      const draft = await state(id);
      assert.ok(draft.enabled && !draft.intervalDisabled && !draft.saveDisabled && draft.dirty);
      await key('Tab', 'Tab', 9);
      assert.equal(await c.eval('document.activeElement.id'), 'auto-sync-1-interval');
      await key('Tab', 'Tab', 9);
      assert.ok(await c.eval(`document.activeElement.matches('${form(id)} [data-save]')`));
      await key('Enter', 'Enter', 13);
      await settled();
      const saved = await state(id);
      assert.ok(saved.enabled && saved.saveDisabled && !saved.dirty && saved.revision === 2, JSON.stringify(saved));
      assert.equal(saved.message, 'Schedule saved.');
      assert.equal(saved.status, 'blocked');
      assert.equal(saved.next, null);
      const after = await manifest();
      assert.deepEqual(after.schedules, [{connection_id:id,enabled:1,interval_seconds:3600,revision:2}]);
      assert.equal(after.schedule_posts, 1);
      assert.deepEqual(after.dispatched, before.dispatched);
      assert.equal(after.consents, before.consents);
      assert.deepEqual(after.bindings, []);
      assert.equal(after.windows, 0);
      assert.equal(after.transactions, 0);
      await capture('schedule-before-mapping');
      await reduce('no-preference');
      cases.push('Link redraw → keyboard save before mapping, no grant, inclusion, sync or booking');
    }
  }

  async function independent() {
    await reload();
    const a = await state(1), b = await state(2);
    assert.ok(a.enabled && !a.locked && !a.intervalDisabled && a.saveDisabled && a.seconds === 3600);
    assert.equal(a.status, 'scheduled');
    assert.ok(a.last && a.next && !a.outcome && !a.manualDisabled);
    assert.equal(Date.parse(a.next)-Date.parse(a.last), 3600000);
    assert.ok(!b.enabled && !b.locked && b.intervalDisabled && b.saveDisabled && !b.manualDisabled);
    assert.equal(b.status, 'off');
    assert.ok(b.last && !b.next && !b.outcome);
    assert.equal(await c.eval('document.querySelectorAll("[data-form=auto-sync]").length'), 2);
    assert.deepEqual((await manifest()).schedules.map(s=>[s.connection_id,s.enabled,s.interval_seconds]), [[1,1,3600],[2,0,3600]]);
    cases.push('reload → A hourly, B manual across two accounts; both staged independently');
  }

  async function otherEditor(seconds) {
    const status = await c.eval(`(async () => {
      const {csrf, connections} = await (await fetch('/connections/data/overview')).json();
      const {id, member_id, auto_sync} = connections.find(bank => bank.id===1);
      const body = {connection_id:id, member_id, enabled:true, interval_seconds:${seconds},
        expected_revision:auto_sync.revision, expected_consent_id:auto_sync.consent_id,
        expected_access_revision:auto_sync.access_revision};
      const response = await fetch('/connections/data/auto-sync', {method:'POST', body:JSON.stringify(body),
        headers:{'Content-Type':'application/json','X-Banking-CSRF':csrf}});
      return response.status;
    })()`);
    assert.equal(status, 200);
  }
  async function saveUntilRead() {
    await configure('failure/hold_read');
    await click(`${form(1)} [data-save]`);
    for (let i=0; i<120; i++) {
      const current = await manifest();
      if (current.failures.read_waiting) return current;
      await pause(25);
    }
    throw Error('Schedule did not reach held read');
  }
  async function draftRaces() {
    const before = await manifest();
    await toggle(2);
    await interval(2, 900);
    await interval(1, 7200);
    // A second editor commits against the rendered revision before this tab submits.
    await otherEditor(1800);
    await save(1);
    const stale = await state(1);
    assert.match(stale.message, /changed elsewhere/);
    assert.ok(stale.seconds === 1800 && stale.saveDisabled && !stale.dirty);
    assert.equal(stale.revision, before.schedules[0].revision + 1);
    assert.ok(await c.eval(`document.activeElement.matches('#auto-sync-1-feedback[data-kind=error]') && !document.querySelector('[data-fn-motion=accepted]')`));
    const secondDraft = await state(2);
    assert.ok(secondDraft.dirty && secondDraft.enabled && secondDraft.seconds === 900 && !secondDraft.saveDisabled);
    await interval(1, 3600);
    await configure('failure/read');
    await c.eval(`(() => {
      const send = window.fetch;
      window.fetch = async (url, options) => {
        const response = await send(url, options);
        if (url === '/connections/data/auto-sync' && response.ok) {
          window.fetch = send;
          await response.text();
          throw Error('Generated lost schedule receipt');
        }
        return response;
      };
    })()`);
    const held = await saveUntilRead();
    assert.equal(held.schedules[0].interval_seconds, 3600);
    assert.equal(held.schedules[0].revision, stale.revision + 1);
    assert.deepEqual(held.schedules[1], before.schedules[1]);
    assert.equal(held.schedule_posts, before.schedule_posts + 3);
    assert.ok(await c.eval(`!!document.querySelector('${form(1)} [data-save][aria-busy=true][data-fn-motion=pending]') && !document.querySelector('[data-household-onboarding] :is(button,input,select):enabled')`));
    await configure('failure/release_read');
    await c.until(`document.querySelector('[data-household-onboarding]').dataset.lastOperation==='read-failed'`);
    assert.ok(await c.eval(`document.activeElement.matches('${form(1)} [data-action=refresh]') && !document.querySelector('[data-fn-motion=accepted]')`));
    await capture('schedule-read-failed');
    await click(`${form(1)} [data-action=refresh]`);
    await settled();
    const recovered = await state(1);
    assert.ok(recovered.seconds === 3600 && recovered.saveDisabled && !recovered.dirty);
    assert.match(recovered.message, /Save not confirmed/);
    assert.deepEqual(await state(2), secondDraft);
    const after = await manifest();
    assert.equal(after.schedule_posts, held.schedule_posts);
    assert.deepEqual(after.dispatched, before.dispatched);
    assert.deepEqual(after.bindings, before.bindings);
    assert.equal(after.consents, before.consents);
    // A valid receipt also cannot claim a newer editor's readback as this tab's success.
    await interval(1, 7200);
    const committed = await saveUntilRead();
    assert.equal(committed.schedules[0].interval_seconds, 7200);
    await otherEditor(3600);
    await configure('failure/release_read');
    await settled();
    const superseded = await state(1);
    assert.equal(superseded.revision, committed.schedules[0].revision + 1);
    assert.ok(superseded.seconds === 3600 && !superseded.dirty && superseded.saveDisabled);
    assert.match(superseded.message, /changed elsewhere/);
    assert.ok(await c.eval(`!document.querySelector('[data-fn-motion=accepted]')`));
    assert.deepEqual(await state(2), secondDraft);
    cases.push('stale schedule, lost receipt and failed read → no replay or rebase, sibling drafts retained');
  }
  async function bindingReadback() {
    const draft = await state(2);
    assert.ok(draft.dirty && draft.enabled && draft.seconds === 900 && !draft.saveDisabled);
    assert.equal((await manifest()).schedules[1].enabled, 0);
  }
  const captures = [];
  async function ready(id) {
    await frames();
    await c.until(`!document.querySelector('${card(id)}').getAnimations({subtree:true}).some(a=>a.playState==='running' && Number.isFinite(a.effect.getComputedTiming().endTime))`);
  }
  async function firstScreen(theme) {
    await c.eval('document.fonts.ready.then(()=>true)');
    await ready(1);
    assert.equal(await c.eval('document.documentElement.dataset.theme'), theme);
    const screen = await read(1, (_, schedule) => ({width:innerWidth, height:innerHeight, scrollY,
      top:schedule.getBoundingClientRect().top, bottom:schedule.getBoundingClientRect().bottom,
      saveTop:schedule.querySelector('[data-save]').getBoundingClientRect().top}));
    assert.ok(screen.scrollY === 0 && screen.top >= 0 && screen.bottom <= screen.height,
      `the first bank’s schedule should fit the initial viewport: ${theme} ${JSON.stringify(screen)}`);
  }
  async function captureCard(id, mode, width, theme, zoom) {
    await viewport(width);
    await set('[data-theme-select]', theme);
    await c.eval(`document.documentElement.style.fontSize='${zoom}%'`);
    await read(id, bank => bank.scrollIntoView({block:'start',behavior:'instant'}));
    await ready(id);
    const result = await read(id, (bank, schedule) => {
      const rect = bank.getBoundingClientRect();
      const select = schedule.elements.interval_seconds;
      const face = select.nextElementSibling;
      const range = document.createRange();
      range.selectNodeContents(face);
      const box = select.getBoundingClientRect();
      const right = box.right - parseFloat(getComputedStyle(face).paddingRight);
      const controls = [schedule.elements.enabled.labels[0], select, schedule.querySelector('[data-save]')];
      return {
        theme:document.documentElement.dataset.theme, bootstrap:document.documentElement.dataset.bsTheme,
        width:innerWidth, scroll:document.documentElement.scrollWidth, font:getComputedStyle(face).fontSize,
        fits:face.innerText === select.selectedOptions[0].label && [...range.getClientRects()].every(r=>
          r.left>=box.left && r.right<=right+1 && r.top>=box.top && r.bottom<=box.bottom),
        controls:controls.map(el=>{
          const r = el.getBoundingClientRect();
          return el.checkVisibility() && r.height>=48 && r.width>=48 && r.left>=0 && r.right<=innerWidth &&
            r.top>=-1 && r.bottom<=innerHeight && (el.disabled || el.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)));
        }),
        clip:{x:rect.x+scrollX-12,y:rect.y+scrollY,width:rect.width+24,height:rect.height,scale:1}
      };
    });
    const name = `schedule-${mode}-${width}-${theme}`;
    const image = await c.call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip:result.clip});
    fs.writeFileSync(path.join(root, name+'.png'), Buffer.from(image.data,'base64'));
    assert.equal(result.theme, theme);
    assert.equal(result.bootstrap, theme);
    assert.equal(result.width, width);
    assert.equal(result.font, zoom===200 ? '30px' : '15px');
    assert.ok(result.scroll<=width+1 && result.fits && result.controls.every(Boolean), name+': '+JSON.stringify(result));
    captures.push({name, ...result});
  }
  async function matrix(id, mode, zoom=100) {
    const baseline = await state(id);
    for (const theme of ['light','dark']) {
      for (const width of zoom===200 ? [320,390] : [320,390,768,1440]) {
        await captureCard(id, mode, width, theme, zoom);
        assert.deepEqual(await state(id), baseline, 'appearance changes cannot rewrite a schedule');
      }
    }
    await c.eval('document.documentElement.style.fontSize=""');
    await viewport(390);
  }
  async function blocked(mode) {
    const a = await state(1);
    assert.equal(a.status, 'blocked');
    assert.ok(a.enabled && !a.next && a.manualDisabled && a.last);
    const reason = {disabled:/Network access/, strict_local:/Network access/, unconfigured:/isn’t configured/, read_only:/read-only/};
    assert.match(a.reason, reason[mode]);
    if (mode === 'read_only') {
      assert.ok(a.locked && a.intervalDisabled && a.saveDisabled);
      await matrix(1, 'disabled');
    }
  }
  async function serverOff() {
    const before = await manifest();
    await configure('setup/server_off');
    await reload();
    for (const seconds of [7200,3600]) {
      await interval(1, seconds);
      await save(1);
      const a = await state(1);
      assert.ok(a.enabled && !a.locked && !a.manualDisabled && !a.next && a.seconds === seconds);
      assert.equal(a.status, 'blocked');
      assert.match(a.reason, /off on the server/);
      assert.equal(a.message, 'Schedule saved.');
    }
    await reload();
    await matrix(1, 'server-off');
    const after = await manifest();
    assert.deepEqual(after.dispatched, before.dispatched);
    assert.deepEqual(after.schedules[1], before.schedules[1]);
    assert.equal(after.schedules[0].revision, before.schedules[0].revision + 2);
    cases.push('server off, network denied, missing configuration and read-only block staging independently');
  }
  async function presentation() {
    const before = await manifest();
    await matrix(1, 'hourly');
    await matrix(2, 'manual');
    await reduce('reduce');
    await matrix(1, 'enlarged', 200);
    await reduce('no-preference');
    assert.deepEqual(await manifest(), before);
    cases.push('isolated cards in both themes, phone to desktop, 200% text and reduced motion');
    const previous = await state(1);
    await configure('failure/sync_failed');
    await sync(1);
    const failed = await state(1);
    assert.equal(failed.outcome, 'failed');
    assert.equal(failed.last, previous.last);
    assert.match(failed.reason, /Next retry/);
    assert.ok(failed.next && !failed.manualDisabled);
    assert.ok(await read(1, bank=>bank.querySelector('[data-attempt] time') && bank.querySelector('[data-attempt]')===document.activeElement));
    assert.doesNotMatch(await c.eval('document.body.innerText'), /BrowserPrivate|RATE_LIMIT_EXCEEDED|could not be confirmed/);
    assert.equal((await manifest()).windows, before.windows);
    await reload();
    assert.deepEqual(await state(1), failed);
    await matrix(1, 'failed');
    await sync(1);
    const recovered = await state(1);
    assert.ok(recovered.last && !recovered.outcome && recovered.status==='scheduled');
    const after = await manifest();
    assert.equal(after.windows, before.windows+1);
    assert.equal(after.transactions, 0);
    assert.deepEqual(after.schedules, before.schedules);
    cases.push('failed sync retains success time, shows safe retry, clears only after committed staging');
  }
  async function access() {
    await reload();
    await toggle(2);
    await save(2);
    assert.equal((await state(2)).status, 'scheduled');
    await interval(2, 7200);
    // A concurrent consent withdrawal must retire the old draft even on a different card's readback.
    const withdrawal = await read(2, async (_, schedule) => {
      const {csrf} = await (await fetch('/connections/data/overview')).json();
      const response = await fetch('/connections/data/consent', {method:'POST',
        headers:{'Content-Type':'application/json','X-Banking-CSRF':csrf},
        body:JSON.stringify({member_id:Number(schedule.dataset.memberId), granted:false,
          version:schedule.closest('[data-household-onboarding]').dataset.consentVersion})});
      return (await response.json()).status;
    });
    assert.equal(withdrawal, 'withdrawn');
    const last = (await state(1)).last;
    await configure('failure/sync_repair');
    await sync(1);
    const repair = await state(1);
    assert.ok(!repair.next && repair.manualDisabled && !repair.locked && repair.last===last);
    assert.equal(repair.status, 'blocked');
    assert.equal(repair.outcome, 'repair');
    assert.match(repair.reason, /Repair/);
    assert.ok(await read(1, bank=>!!bank.querySelector('[data-action=repair]:enabled')));
    assert.doesNotMatch(await c.eval('document.body.innerText'), /BrowserPrivate|ITEM_LOGIN_REQUIRED/);
    const withdrawn = await state(2);
    assert.ok(withdrawn.manualDisabled && !withdrawn.next && withdrawn.intervalDisabled && !withdrawn.dirty);
    assert.equal(withdrawn.seconds, 3600);
    assert.match(withdrawn.message, /access changed/);
    assert.match(withdrawn.reason, /consent/);
    await captureCard(1, 'repair', 320, 'light', 100);
    await captureCard(2, 'consent', 390, 'dark', 100);
    const before = await manifest();
    await toggle(2);
    await save(2);
    const off = await state(2);
    assert.ok(!off.enabled && off.locked && off.saveDisabled && off.manualDisabled);
    assert.equal((await manifest()).consents, before.consents);
    // An older connection inherits Manual while the operator switch is off. The paired
    // browser must be able to opt out explicitly without restoring member consent.
    await configure('setup/server_off');
    await configure('inherited-secondary');
    await reload();
    const inherited = await state(2);
    assert.equal(inherited.revision, 0);
    assert.ok(!inherited.enabled && inherited.locked && inherited.intervalDisabled && inherited.manualDisabled);
    assert.equal(inherited.saveDisabled, false, 'an inherited Manual preference can be saved without consent');
    await save(2);
    await configure('setup/ready');
    await reload();
    const explicit = await state(2);
    assert.equal(explicit.revision, 1);
    assert.ok(!explicit.enabled && explicit.locked && explicit.saveDisabled && explicit.manualDisabled);
    const saved = await manifest();
    assert.equal(saved.schedule_posts, before.schedule_posts + 2);
    assert.equal(saved.consents, before.consents);
    assert.deepEqual(saved.dispatched, before.dispatched);
    assert.deepEqual(saved.schedules[0], before.schedules[0]);
    assert.equal(saved.schedules[1].enabled, 0);
    assert.equal(saved.schedules[1].revision, 1);
    await c.call('Network.clearBrowserCookies');
    await reload();
    for (const id of [1,2]) {
      const restricted = await state(id);
      assert.ok(restricted.locked && restricted.intervalDisabled && restricted.saveDisabled);
      assert.ok(await read(id, (_, schedule) => schedule.innerText.includes('browser or client') &&
        !!schedule.querySelector('details:not([open]) summary')));
    }
    await click(`${form(1)} details summary`);
    assert.ok(await read(1, (_, schedule) => {
      const id = schedule.querySelector('details[open] [data-pairing-id]');
      return id && /^[0-9a-f]{64}-[0-9a-f]{12}$/.test(id.innerText) && getComputedStyle(id).userSelect === 'all';
    }));
    await captureCard(1, 'unauthorized', 390, 'light', 100);
    const after = await manifest();
    assert.equal(after.schedules[1].enabled, 0);
    assert.deepEqual(after.dispatched, before.dispatched);
    assert.equal(after.transactions, 1);
    assert.equal(after.associations, 2);
    cases.push('repair and consent loss retire stale edits; connector can disable, new browser cannot edit');
    fs.writeFileSync(path.join(root,'schedule-evidence.json'),JSON.stringify(captures,null,2));
  }
  return {viewport, afterLink, independent, draftRaces, bindingReadback, state, blocked, serverOff, presentation, firstScreen, access};
};
