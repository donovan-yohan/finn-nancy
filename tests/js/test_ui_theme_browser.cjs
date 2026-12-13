/* Generated shell + shipped assets in a fresh headless Chromium profile. */
'use strict';
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const fs = require('node:fs');
const http = require('node:http');
const net = require('node:net');
const path = require('node:path');
const {once} = require('node:events');
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

class Cdp {
  constructor(url) {
    this.ordinal = 0;
    this.pending = new Map();
    this.ws = new WebSocket(url);
    this.ready = new Promise((resolve, reject) => {
      this.ws.onopen = resolve;
      this.ws.onerror = reject;
    });
    this.ws.onmessage = event => {
      const message = JSON.parse(event.data);
      const pending = this.pending.get(message.id);
      if (!pending) return;
      this.pending.delete(message.id);
      clearTimeout(pending.timer);
      if (message.error) pending.reject(Error(JSON.stringify(message.error)));
      else pending.resolve(message.result);
    };
  }
  async call(method, params = {}) {
    await this.ready;
    const id = ++this.ordinal;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(Error(`CDP timeout: ${method}`));
      }, 10000);
      this.pending.set(id, {resolve, reject, timer});
      this.ws.send(JSON.stringify({id, method, params}));
    });
  }
  async eval(expression) {
    const result = await this.call('Runtime.evaluate', {
      expression, awaitPromise: true, returnByValue: true,
    });
    assert.ok(!result.exceptionDetails, JSON.stringify(result.exceptionDetails));
    return result.result.value;
  }
  async until(expression) {
    for (let attempt = 0; attempt < 150; attempt++) {
      if (await this.eval(expression)) return;
      await pause(30);
    }
    throw Error(`Browser condition not met: ${expression}`);
  }
}

async function key(cdp, name, code, virtual, modifiers = 0) {
  for (const type of ['rawKeyDown', 'keyUp']) {
    await cdp.call('Input.dispatchKeyEvent', {
      type, key: name, code, windowsVirtualKeyCode: virtual, modifiers,
    });
  }
}

async function tabTo(cdp, selector) {
  for (let attempt = 0; attempt < 30; attempt++) {
    await key(cdp, 'Tab', 'Tab', 9);
    if (await cdp.eval(`document.activeElement.matches(${JSON.stringify(selector)})`)) return;
  }
  throw Error(`Keyboard could not reach ${selector}`);
}

async function firstInstallOffline(cdp, base, stopServer) {
  // The bootstrap has no application assets or registration; all state is fresh.
  await cdp.call('Page.navigate', {url: base + '/__bootstrap'});
  await cdp.until("location.pathname==='/__bootstrap' && document.readyState==='complete'");
  assert.deepEqual(await cdp.eval(`(async()=>({
    workers:(await navigator.serviceWorker.getRegistrations()).length,
    caches:(await caches.keys()).length
  }))()`), {workers: 0, caches: 0});
  await cdp.call('Emulation.setEmulatedMedia', {
    features: [{name: 'prefers-color-scheme', value: 'light'}],
  });
  await cdp.call('Network.setCookie', {
    url: base, name: 'finn_nancy_theme', value: 'dark', path: '/', sameSite: 'Lax',
  });
  await cdp.call('Page.navigate', {url: base + '/upload'});
  await cdp.until("location.pathname==='/upload' && document.readyState==='complete' && !!navigator.serviceWorker.controller");
  await cdp.eval('navigator.serviceWorker.ready.then(()=>true)');
  // Inspect CacheStorage without requesting theme.js through the active worker.
  // A controlled online reload here would silently mask the first-install bug.
  const themePrecached = await cdp.eval("caches.match('/static/theme.js').then(Boolean)");
  const stylesheetCache = await cdp.eval(`(async()=>Promise.all(
    [...document.querySelectorAll('link[rel="stylesheet"]')].map(async link=>({
      href:new URL(link.href).pathname,cached:!!(await caches.match(link.href))
    }))
  ))()`);
  assert.ok(stylesheetCache.some(asset=>asset.href==='/static/foundation/capture.css'));
  assert.deepEqual(stylesheetCache.filter(asset=>!asset.cached), [], 'first install must include the actual capture-page stylesheet');
  assert.equal(await cdp.eval('document.documentElement.dataset.theme'), 'dark');
  await cdp.call('Network.clearBrowserCache');
  await cdp.call('Network.setCacheDisabled', {cacheDisabled: true});
  await stopServer();
  await cdp.call('Network.emulateNetworkConditions', {
    offline: true, latency: 0, downloadThroughput: 0, uploadThroughput: 0,
  });
  await cdp.call('Page.navigate', {url: base + '/upload?first-install-offline=1'});
  await cdp.until("location.search==='?first-install-offline=1' && document.readyState==='complete'");
  const state = await cdp.eval(`({
    theme:document.documentElement.dataset.theme ?? null,
    cookie:document.cookie,
    background:getComputedStyle(document.body).backgroundColor,
    controlVisible:!!document.querySelector('.theme-control:not([hidden])'),
    selected:document.querySelector('[data-theme-select]').value,
    chrome:document.querySelector('meta[name="theme-color"]').content
  })`);
  console.log(JSON.stringify({themePrecached, serverStopped: true, offline: state}));
  assert.equal(state.theme, 'dark', 'first offline navigation must retain the explicit preference, independently of HTTP cache');
  assert.equal(state.background, 'rgb(0, 0, 0)');
  assert.equal(state.chrome, '#000000');
  assert.equal(state.controlVisible, true, 'offline Appearance must remain available');
  assert.equal(state.selected, 'dark');
  assert.equal(themePrecached, true, 'theme.js must be available at first SW activation');
  await tabTo(cdp, '[data-theme-select]');
  await cdp.eval(`(()=>{const select=document.querySelector('[data-theme-select]');
    select.value='light';select.dispatchEvent(new Event('change',{bubbles:true}));})()`);
  await cdp.until("document.documentElement.dataset.theme==='light'");
  assert.ok((await cdp.eval('document.cookie')).includes('finn_nancy_theme=light'));
  await cdp.call('Emulation.setEmulatedMedia', {
    features: [{name: 'prefers-color-scheme', value: 'dark'}],
  });
  await cdp.call('Page.navigate', {url: base + '/upload?offline-changed=1'});
  await cdp.until("location.search==='?offline-changed=1' && document.readyState==='complete'");
  assert.equal(await cdp.eval('document.documentElement.dataset.theme'), 'light');
  assert.equal(await cdp.eval("document.querySelector('[data-theme-select]').value"), 'light');
  console.log(JSON.stringify({themePrecached, offlineTheme: state.theme, changedTheme: 'light', serverStopped: true}));
}

const contrast = (a, b) => {
  function luminance(color) {
    // Chromium serializes color-mix(in srgb, ...) as 0..1, not rgb(0..255).
    const c = color.match(/[\d.]+/g).slice(0,3).map(Number);
    const scale = color.startsWith('color(srgb ') ? 1 : 255;
    return c.map(v=>v/scale).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4)
      .reduce((sum,v,i)=>sum+v*[.2126,.7152,.0722][i],0);
  }
  const [low, high] = [luminance(a), luminance(b)].sort((x,y)=>x-y);
  return (high+.05)/(low+.05);
};

async function workspaceFocus(cdp, base, theme) {
  await cdp.call('Emulation.setEmulatedMedia', {
    features: [{name: 'prefers-color-scheme', value: theme === 'light' ? 'dark' : 'light'}],
  });
  await cdp.call('Network.setCookie', {
    url: base, name: 'finn_nancy_theme', value: theme, path: '/', sameSite: 'Lax',
  });
  await cdp.call('Page.navigate', {url: base + '/focus'});
  await cdp.until("location.pathname==='/focus' && document.readyState==='complete'");
  assert.equal(await cdp.eval('document.documentElement.dataset.theme'), theme);
  const targets = ['period-total', 'period-link', 'period-primary', 'period-select',
    'close-button', 'close-link', 'close-input', 'close-select', 'close-summary'];
  const measures = [];
  for (const id of targets) {
    await tabTo(cdp, '#' + id);
    const measure = await cdp.eval(`(()=>{
      const node=document.activeElement, style=getComputedStyle(node);
      function rgba(color){return color.match(/[\\d.]+/g).map(Number);}
      function luminance(c){return c.slice(0,3).map(v=>{v/=255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4})
        .reduce((sum,v,i)=>sum+v*[.2126,.7152,.0722][i],0);}
      // These fixtures place the offset ring against their opaque shared card.
      let ancestor=node.parentElement;
      while(ancestor && rgba(getComputedStyle(ancestor).backgroundColor)[3]===0) ancestor=ancestor.parentElement;
      const background=rgba(getComputedStyle(ancestor).backgroundColor);
      const ring=rgba(style.outlineColor),alpha=ring[3]??1;
      const composited=ring.slice(0,3).map((v,i)=>v*alpha+background[i]*(1-alpha));
      const levels=[luminance(composited),luminance(background)].sort((a,b)=>a-b);
      const probe=document.createElement('span');probe.style.color='var(--fn-focus-ring)';node.after(probe);
      const token=getComputedStyle(probe).color;probe.remove();
      return {id:node.id,visible:node.matches(':focus-visible'),color:style.outlineColor,
        token,width:style.outlineWidth,style:style.outlineStyle,offset:style.outlineOffset,
        background:getComputedStyle(ancestor).backgroundColor,contrast:(levels[1]+.05)/(levels[0]+.05)};
    })()`);
    assert.equal(measure.id, id, 'real Tab navigation must focus the expected control');
    assert.equal(measure.visible, true, 'keyboard focus must activate :focus-visible');
    assert.equal(measure.width, '3px');
    assert.equal(measure.style, 'solid');
    // The shared foundation uses the same visible ring on every workspace control.
    assert.equal(measure.offset, '3px');
    measures.push(measure);
  }
  console.log(JSON.stringify({theme, keyboardTargets: measures.length, measures}));
  assert.deepEqual(measures.filter(measure=>measure.contrast<3), [],
    `${theme}: focused workspace controls need at least 3:1 contrast against the adjacent surface`);
  assert.deepEqual(measures.filter(measure=>measure.color!==measure.token), [],
    `${theme}: focus must resolve to the shared neutral ring`);
}

async function peerRoles(cdp, base, profile, theme, viewport) {
  const phone = viewport === 'phone';
  const width = phone ? 390 : 1440, height = 844;
  await cdp.call('Emulation.setDeviceMetricsOverride', {width, height, deviceScaleFactor: 1, mobile: phone});
  await cdp.call('Emulation.setTouchEmulationEnabled', {enabled: phone, maxTouchPoints: 1});
  const media = forced => cdp.call('Emulation.setEmulatedMedia', {features: [
    {name: 'prefers-color-scheme', value: theme}, {name: 'forced-colors', value: forced},
    {name: 'prefers-reduced-motion', value: 'reduce'},
  ]});
  await media('none');
  await cdp.call('Page.navigate', {url: base + '/peer-roles'});
  await cdp.until(`document.readyState==='complete' && document.documentElement.dataset.theme==='${theme}' && !!document.querySelector('#peer-notes')`);
  const shot = async name => {
    const {data} = await cdp.call('Page.captureScreenshot', {format: 'png'});
    fs.writeFileSync(path.join(path.dirname(profile), name + '.png'), Buffer.from(data, 'base64'));
  };
  const press = async selector => {
    const {x, y} = await cdp.eval(`(()=>{const n=document.querySelector('${selector}');
      n.scrollIntoView({block:'nearest'}); const r=n.getBoundingClientRect();
      return {x:r.x+r.width/2,y:r.y+r.height/2};})()`);
    if (phone) {
      await cdp.call('Input.dispatchTouchEvent', {type: 'touchStart', touchPoints: [{x, y}]});
      await cdp.call('Input.dispatchTouchEvent', {type: 'touchEnd', touchPoints: []});
    } else {
      await cdp.call('Input.dispatchMouseEvent', {type: 'mousePressed', x, y, button: 'left', clickCount: 1});
      await cdp.call('Input.dispatchMouseEvent', {type: 'mouseReleased', x, y, button: 'left', clickCount: 1});
    }
  };
  const measures = await cdp.eval(`(()=>{
    const css = s => getComputedStyle(document.querySelector(s));
    const rect = s => document.querySelector(s).getBoundingClientRect();
    const paint = (s,p='color') => css(s)[p];
    const pad = s => ['paddingBlockStart','paddingInlineStart'].map(p=>parseFloat(css(s)[p]));
    return {width:innerWidth,scroll:document.documentElement.scrollWidth,
      canvas:paint('body','backgroundColor'),ink:paint('body'),amount:paint('.fn-money'),
      current:paint('.fn-nav [aria-current=page]'),currentMark:paint('.fn-nav [aria-current=page]','textDecorationLine'),
      warning:paint('[data-kind=warning]'),danger:paint('[data-kind=error]'),
      field:{height:rect('#peer-notes').height,pad:pad('#peer-notes'),border:paint('#peer-notes','borderTopColor'),
             bg:paint('#peer-notes','backgroundColor'),caret:paint('#peer-notes','caretColor')},
      roles:['finn','nancy'].map(role=>{
        const primary='#'+role+'-primary', choice='#'+role+'-choice', link='#'+role+'-link';
        return {role,roleInk:paint('.fn-role-label[data-fn-role='+role+']'),
          link:paint(link),fill:paint(primary,'backgroundColor'),on:paint(primary),
          targets:[primary,choice,link].map(s=>[rect(s).width,rect(s).height]),
          paddings:[primary,choice,link].map(pad)};
      })};
  })()`);

  const state = selector => cdp.eval(`(()=>{const n=document.querySelector('${selector}'),s=getComputedStyle(n);
    return {active:document.activeElement===n,visible:n.matches(':focus-visible'),
      pressed:n.getAttribute('aria-pressed'),mark:s.borderTopWidth,decoration:s.textDecorationLine,bg:s.backgroundColor,shadow:s.boxShadow,
      ring:s.outlineColor,style:s.outlineStyle,ringWidth:parseFloat(s.outlineWidth),offset:parseFloat(s.outlineOffset)};})()`);
  const ring = focus => {
    assert.equal(focus.active, true);
    assert.equal(focus.visible, true);
    assert.equal(focus.style, 'solid');
    assert.equal(focus.ringWidth, 3);
    assert.equal(focus.offset, 3);
  };
  const assertSelectedFocus = async role => {
    const ax = await cdp.call('Accessibility.getFullAXTree');
    const button = ax.nodes.find(n=>n.name?.value===`Include ${role} example` && !n.ignored && n.properties?.some(p=>p.name==='pressed'));
    assert.ok(button, 'native toggle must be exposed in the accessibility tree');
    assert.equal(button.role.value, 'button');
    const property = name => button.properties?.find(p=>p.name===name)?.value.value;
    assert.equal(property('focused'), true);
    assert.ok([true,'true'].includes(property('pressed')));
  };
  await shot('specimen-rest');
  assert.equal(measures.current, measures.roles[1].roleInk, 'current destination retains Nancy hue');
  assert.equal(measures.currentMark, 'underline');
  assert.notEqual(measures.roles[0].fill, measures.roles[1].fill, 'Finn and Nancy need coequal distinct primary fills');
  assert.equal(measures.width, width);
  assert.equal(measures.scroll, width, 'no document overflow');
  assert.equal(measures.amount, measures.ink);
  assert.equal(measures.field.caret, measures.ink);
  assert.deepEqual(measures.field.pad, [12,12]);
  assert.ok(measures.field.height >= 48);
  const boundary = contrast(measures.field.border, measures.field.bg);
  assert.ok(boundary >= 3);
  assert.equal(new Set([measures.warning, measures.danger, ...measures.roles.map(r=>r.roleInk)]).size, 4);
  const statuses = [measures.warning, measures.danger].map(ink=>contrast(ink, measures.canvas));
  assert.ok(statuses.every(r=>r>=4.5));
  const roles = [];
  for (const {role,roleInk,link,fill,on,targets,paddings} of measures.roles) {
    assert.equal(link, roleInk);
    const baseContrast = [contrast(roleInk, measures.canvas), contrast(on, fill)];
    assert.ok(baseContrast.every(r=>r>=4.5));
    assert.ok(targets.every(pair=>pair.every(v=>v>=48)), JSON.stringify({role,targets}));
    assert.deepEqual(paddings, [[12,16],[12,16],[12,16]]);
    const choice = '#' + role + '-choice';
    await press(choice);
    await cdp.until(`document.querySelector('${choice}').getAttribute('aria-pressed')==='true'`);
    const selected = await state(choice);
    assert.equal(selected.active, true, 'pointer selection retains DOM focus');
    assert.equal(selected.visible, false);
    assert.equal(selected.style, 'none');
    assert.equal(selected.mark, '3px');
    assert.equal(selected.decoration, 'none');
    const selectedContrast = contrast(roleInk, selected.bg);
    assert.ok(selectedContrast>=4.5);
    if (role === 'nancy') await shot('specimen-selected');
    await assertSelectedFocus(role);
    await key(cdp, 'Tab', 'Tab', 9);
    ring(await state('#' + role + '-link'));
    await key(cdp, 'Tab', 'Tab', 9, 8); // Shift
    const keyboard = await state(choice);
    ring(keyboard);
    assert.equal(keyboard.pressed, 'true');
    assert.equal(keyboard.mark, selected.mark);
    assert.equal(keyboard.bg, selected.bg);
    assert.notEqual(keyboard.ring, roleInk);
    const focusContrast = contrast(keyboard.ring, measures.canvas);
    assert.ok(focusContrast>=3);
    if (role === 'nancy') await shot('specimen-keyboard');
    // Use the keyboard to deselect, then click/tap the SAME focused toggle.
    await key(cdp, ' ', 'Space', 32);
    ring(await state(choice));
    assert.equal((await state(choice)).pressed, 'false');
    assert.equal((await state(choice)).mark, '1px');
    await press(choice);
    await cdp.until(`document.querySelector('${choice}').getAttribute('aria-pressed')==='true'`);
    const again = await state(choice);
    assert.equal(again.active, true);
    assert.equal(again.style, 'none', `${role}: same-control pointer activation retained the keyboard outline`);
    assert.equal(again.mark, selected.mark);
    assert.equal(again.bg, selected.bg);
    assert.equal(again.shadow, 'none');
    await assertSelectedFocus(role);
    await key(cdp, 'Tab', 'Tab', 9);
    ring(await state('#' + role + '-link'));
    await key(cdp, 'Tab', 'Tab', 9, 8);
    ring(await state(choice));
    const primary = '#' + role + '-primary';
    await key(cdp, 'Tab', 'Tab', 9, 8);
    ring(await state(primary));
    await press(primary);
    const clicked = await state(primary);
    assert.equal(clicked.active, true);
    assert.equal(clicked.style, 'none', `${role}: same-control button retained the keyboard outline`);
    assert.equal(clicked.shadow, 'none');
    await key(cdp, ' ', 'Space', 32);
    ring(await state(primary)); // Resuming keyboard use need not move focus.
    await key(cdp, 'Tab', 'Tab', 9);
    ring(await state(choice));
    roles.push({role,targets,paddings,baseContrast,selectedContrast,focusContrast});
  }
  await press('#peer-notes');
  ring(await state('#peer-notes')); // Editable fields retain their native pointer focus indication.
  await key(cdp, 'Home', 'Home', 36);
  await key(cdp, 'ArrowRight', 'ArrowRight', 39);
  await cdp.call('Input.insertText', {text: 'X'});
  assert.deepEqual(await cdp.eval(`(()=>{const n=document.querySelector('#peer-notes');
    return [n.value,n.selectionStart,n.selectionEnd,document.activeElement===n];})()`), ['aXbcd',2,2,true]);
  await key(cdp, 'ArrowLeft', 'ArrowLeft', 37, 8);
  assert.deepEqual(await cdp.eval(`(()=>{const n=document.querySelector('#peer-notes');
    return [n.selectionStart,n.selectionEnd];})()`), [1,2]);
  await media('active');
  assert.equal(await cdp.eval("matchMedia('(forced-colors: active)').matches"), true);
  await tabTo(cdp, '#nancy-choice');
  const forced = await state('#nancy-choice');
  ring(forced);
  assert.equal(forced.mark, '3px');
  assert.equal(forced.pressed, 'true');
  const forcedCanvas = await cdp.eval('getComputedStyle(document.body).backgroundColor');
  const forcedContrast = contrast(forced.ring, forcedCanvas);
  assert.ok(forcedContrast>=3);
  await shot('specimen-forced');
  console.log(JSON.stringify({theme,viewport,peerRoles:roles.length,...measures,roles,boundary,statuses,forcedContrast}));
}

async function actionStates(cdp, base, theme, capability) {
  await cdp.call('Emulation.setEmulatedMedia', {features: [
    {name:'prefers-color-scheme', value:theme}, {name:'prefers-reduced-motion', value:'reduce'},
  ]});
  await cdp.call('Page.navigate', {url: base + '/peer-roles'});
  await cdp.until(`document.readyState==='complete' && document.documentElement.dataset.theme==='${theme}'`);
  assert.equal(await cdp.eval(`Array.from(document.styleSheets).some(s=>
    s.href?.endsWith('/vendor/bootstrap.min.css') && s.cssRules.length>0)`), true);
  for (const role of ['finn', 'nancy']) {
    const selector = '#' + role + '-primary';
    const sample = async (state, mixPercent) => {
      const ink = `var(--${role})`;
      const fillToken = capability==='modern' && mixPercent ? `color-mix(in srgb,${ink} ${mixPercent}%,var(--ink))` : ink;
      const paint = await cdp.eval(`(()=>{const n=document.querySelector('${selector}'), s=getComputedStyle(n);
        const p=document.createElement('span');n.after(p);p.style.color='${fillToken}';
        const fill=getComputedStyle(p).color;
        p.style.color='var(--${role==='nancy'?'canvas':'on-finn'})';const on=getComputedStyle(p).color;p.remove();
        return {matches:n.matches('${state}'), bg:s.backgroundColor, fg:s.color, border:s.borderTopColor, fill, on};})()`);
      assert.equal(paint.matches, true, `${role} did not reach ${state}`);
      assert.deepEqual([paint.fg,paint.bg,paint.border], [paint.on,paint.fill,paint.fill], `${theme}/${capability} ${role} ${state}: ${JSON.stringify(paint)}`);
      assert.ok(contrast(paint.fg, paint.bg)>=4.5);
    };
    await sample(':not(:hover,:focus,:active)', null);
    const point=await cdp.eval(`(()=>{const n=document.querySelector('${selector}');n.scrollIntoView({block:'center'});
      const r=n.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2};})()`);
    await cdp.call('Input.dispatchMouseEvent', {type:'mouseMoved', ...point});
    await sample(':hover', 90);
    await cdp.call('Input.dispatchMouseEvent', {type:'mousePressed', button:'left', clickCount:1, ...point});
    await sample(':active', 82);
    await cdp.call('Input.dispatchMouseEvent', {type:'mouseReleased', button:'left', clickCount:1, ...point});
    await cdp.call('Input.dispatchMouseEvent', {type:'mouseMoved', x:0, y:0});
    await key(cdp, 'Tab', 'Tab', 9);
    await key(cdp, 'Tab', 'Tab', 9, 8);
    await sample(':focus-visible:not(:hover)', 90);
    const space = {key:' ', code:'Space', windowsVirtualKeyCode:32};
    await cdp.call('Input.dispatchKeyEvent', {type:'rawKeyDown', ...space});
    await sample(':focus-visible:active:not(:hover)', 82);
    await cdp.call('Input.dispatchKeyEvent', {type:'keyUp', ...space});
  }
}

async function main() {
  const [site, profile, scenario] = process.argv.slice(2);
  const types = {'.js': 'application/javascript', '.css': 'text/css', '.png': 'image/png',
    '.webmanifest': 'application/manifest+json'};
  const server = http.createServer((request, response) => {
    const pathname = new URL(request.url, 'http://localhost').pathname;
    if (pathname === '/__bootstrap') {
      response.writeHead(200, {'Content-Type': 'text/html'});
      return response.end('<!doctype html><title>Generated first-install fixture</title>');
    }
    const filename = path.resolve(site, '.' + (pathname === '/' ? '/index.html' : pathname));
    if (!filename.startsWith(site + path.sep) || !fs.existsSync(filename) || !fs.statSync(filename).isFile()) {
      response.writeHead(404);
      return response.end();
    }
    response.writeHead(200, {'Content-Type': types[path.extname(filename)] || 'text/html',
      'Cache-Control': 'public, max-age=3600',
      ...(scenario === 'no-script' ? {'Content-Security-Policy': "script-src 'none'"} : {})});
    response.end(fs.readFileSync(filename));
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const base = `http://127.0.0.1:${server.address().port}`;
  const socket = net.createServer().listen(0, '127.0.0.1');
  await once(socket, 'listening');
  const debugPort = socket.address().port;
  await new Promise(resolve => socket.close(resolve));
  // Keep diagnostics in the generated test directory, not a shared/user profile.
  const stderrPath = profile + '.stderr.log';
  const stderrFd = fs.openSync(stderrPath, 'w', 0o600);
  let chrome;
  try {
    chrome = spawn(process.env.CHROMIUM_BIN, [
      '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
      '--disable-background-networking', '--disable-component-update',
      `--remote-debugging-port=${debugPort}`, `--user-data-dir=${profile}`, 'about:blank',
    ], {stdio: ['ignore', 'ignore', stderrFd]});
  } finally {
    fs.closeSync(stderrFd);
  }
  let spawnError;
  let closed = false;
  // Install observers immediately: exit/error may precede the first CDP poll.
  const stopped = new Promise(resolve => {
    chrome.once('error', error => {spawnError = error;});
    chrome.once('close', () => {closed = true; resolve();});
  });
  const terminated = () => closed || spawnError || chrome.exitCode !== null || chrome.signalCode !== null;
  function startupError(reason) {
    const tail = fs.readFileSync(stderrPath).subarray(-16384).toString('utf8');
    return Error(`Chromium ${reason}: ${process.env.CHROMIUM_BIN}; ` +
      `code=${chrome.exitCode}; signal=${chrome.signalCode}; ` +
      `${spawnError ? spawnError.message : ''}\nstderr (${stderrPath}):\n${tail}`);
  }
  let cdp;
  async function stopServer() {
    if (!server.listening) return;
    await new Promise(resolve => {server.close(resolve); server.closeAllConnections();});
  }
  try {
    let target;
    // Cold shared-runner browser startup is infrastructure readiness, not app performance.
    const deadline = Date.now() + 15000;
    while (Date.now() < deadline) {
      if (terminated()) throw startupError('exited before CDP became ready');
      try {
        const targets = await (await fetch(`http://127.0.0.1:${debugPort}/json/list`, {
          // Poll cadence is not a response deadline: cold Chrome may need more
          // than 50ms to enumerate its first page. Bound headers AND body by the
          // remaining aggregate startup budget, without abandoning valid replies.
          signal: AbortSignal.timeout(Math.max(1, deadline - Date.now())),
        })).json();
        target = targets.find(candidate => candidate.type === 'page');
        if (target) break;
      } catch (_) { /* Chromium has not bound its isolated CDP socket yet. */ }
      await pause(Math.max(0, Math.min(50, deadline - Date.now())));
    }
    if (!target) throw startupError(terminated() ? 'exited before CDP became ready' : 'startup deadline exceeded');
    cdp = new Cdp(target.webSocketDebuggerUrl);
    await cdp.call('Page.enable');
    await cdp.call('Runtime.enable');
    await cdp.call('Network.enable');
    if (scenario === 'first-install-offline') await firstInstallOffline(cdp, base, stopServer);
    else if (scenario === 'focus-light' || scenario === 'focus-dark') await workspaceFocus(cdp, base, scenario.slice(6));
    else if (scenario.startsWith('action-')) await actionStates(cdp, base, ...scenario.split('-').slice(1));
    else if (scenario === 'no-script') {
      await cdp.call('Page.navigate', {url: base + '/peer-roles'});
      await cdp.until("document.readyState==='complete' && !!document.querySelector('#nancy-choice')");
      assert.equal(await cdp.eval('document.documentElement.hasAttribute("data-theme")'), false);
      await tabTo(cdp, '#nancy-choice');
      assert.deepEqual(await cdp.eval(`(()=>{const s=getComputedStyle(document.activeElement);
        return [s.outlineStyle,s.outlineWidth,s.outlineOffset];})()`), ['solid','3px','3px']);
    }
    else if (scenario.startsWith('peer-')) await peerRoles(cdp, base, profile, ...scenario.split('-').slice(1));
    else throw Error(`Unknown scenario: ${scenario}`);
  } finally {
    try {
      if (cdp) cdp.ws.close();
      if (!terminated()) chrome.kill('SIGTERM');
      // Never subscribe to an exit that may already have been emitted.
      let timer;
      try {
        await Promise.race([stopped, new Promise(resolve => {timer = setTimeout(resolve, 1000);})]);
      } finally {
        clearTimeout(timer);
      }
      if (!closed) {
        chrome.kill('SIGKILL');
        await stopped;
      }
    } finally {
      await stopServer();
    }
  }
}
main().catch(error => {console.error(error); process.exitCode = 1;});