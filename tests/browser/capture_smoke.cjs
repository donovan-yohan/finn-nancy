const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");

const baseUrl = process.argv[2] || "http://127.0.0.1:8776";
const uploadPath = process.argv[3] || "app/web/static/icon-192.png";
const uploadFile = path.resolve(process.cwd(), uploadPath);
const chromiumBin = process.env.CHROMIUM_BIN || "chromium";

function pause(milliseconds) {
  return new Promise(function (resolve) {
    setTimeout(resolve, milliseconds);
  });
}

async function freePort() {
  const server = net.createServer();
  await new Promise(function (resolve, reject) {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  const port = server.address().port;
  await new Promise(function (resolve) {
    server.close(resolve);
  });
  return port;
}

async function waitForJson(url, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  let lastError = null;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(url);
      if (response.ok) return response.json();
    } catch (error) {
      lastError = error;
    }
    await pause(50);
  }
  throw lastError || new Error("timed out waiting for " + url);
}

class Cdp {
  constructor(url) {
    this.nextId = 1;
    this.pending = new Map();
    this.waiters = new Map();
    this.socket = new WebSocket(url);
    this.ready = new Promise((resolve, reject) => {
      this.socket.addEventListener("open", resolve, { once: true });
      this.socket.addEventListener("error", reject, { once: true });
    });
    this.socket.addEventListener("message", (event) => {
      const message = JSON.parse(String(event.data));
      if (message.id) {
        const pending = this.pending.get(message.id);
        if (!pending) return;
        this.pending.delete(message.id);
        if (message.error) {
          pending.reject(
            new Error(message.error.message || JSON.stringify(message.error))
          );
        } else {
          pending.resolve(message.result || {});
        }
        return;
      }
      const listeners = this.waiters.get(message.method) || [];
      this.waiters.delete(message.method);
      for (const listener of listeners) listener.resolve(message.params || {});
    });
  }

  async call(method, params) {
    await this.ready;
    const id = this.nextId++;
    const result = new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
    });
    this.socket.send(JSON.stringify({ id, method, params: params || {} }));
    return result;
  }

  event(method, timeoutMs) {
    const timeout = timeoutMs || 10_000;
    return new Promise((resolve, reject) => {
      const listeners = this.waiters.get(method) || [];
      const waiter = {
        resolve: (value) => {
          clearTimeout(timer);
          resolve(value);
        },
      };
      listeners.push(waiter);
      this.waiters.set(method, listeners);
      const timer = setTimeout(() => {
        const current = this.waiters.get(method) || [];
        this.waiters.set(
          method,
          current.filter((item) => item !== waiter)
        );
        reject(new Error("timed out waiting for CDP event " + method));
      }, timeout);
    });
  }

  close() {
    this.socket.close();
  }
}

async function evaluate(cdp, body) {
  const response = await cdp.call("Runtime.evaluate", {
    expression: "(async function () {" + body + "})()",
    awaitPromise: true,
    returnByValue: true,
  });
  if (response.exceptionDetails) {
    throw new Error(
      response.exceptionDetails.text ||
        JSON.stringify(response.exceptionDetails.exception)
    );
  }
  return response.result && response.result.value;
}

async function navigate(cdp, url, reload) {
  const loaded = cdp.event("Page.loadEventFired", 15_000);
  if (reload) {
    await cdp.call("Page.reload", { ignoreCache: false });
  } else {
    await cdp.call("Page.navigate", { url });
  }
  await loaded;
  // Capture initialization reads IndexedDB before binding inputs. Page load
  // alone does not prove that a programmatic selection can be handled yet.
  const deadline = Date.now() + 10_000;
  while (Date.now() < deadline) {
    const input = await cdp.call("Runtime.evaluate", {
      expression: "document.querySelector('#capture-files-input')",
    });
    const objectId = input.result && input.result.objectId;
    if (objectId) {
      const bound = await cdp.call("DOMDebugger.getEventListeners", { objectId });
      await cdp.call("Runtime.releaseObject", { objectId });
      if (bound.listeners.some(listener => listener.type === "change")) return;
    }
    await pause(50);
  }
  throw new Error("capture input did not become ready after navigation");
}

async function waitForValue(cdp, body, predicate, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  let latest;
  while (Date.now() < deadline) {
    latest = await evaluate(cdp, body);
    if (predicate(latest)) return latest;
    await pause(50);
  }
  throw new Error("browser condition timed out; latest=" + JSON.stringify(latest));
}

async function captureTouchTargets(cdp, selector) {
  const controls = await evaluate(cdp, [
    "return Array.from(document.querySelectorAll(" + JSON.stringify(selector) + ")).map(function (control) {",
    "  const rect = control.getBoundingClientRect();",
    "  return {name: control.labels?.[0]?.innerText.trim() || control.innerText.trim(),",
    "    tag: control.tagName, width: rect.width, height: rect.height,",
    "    visible: control.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})};",
    "});",
  ].join("\n"));
  const visible = controls.filter(control => control.visible);
  assert.ok(visible.length > 0, selector + " must expose capture controls");
  for (const control of visible) {
    assert.ok(control.height >= 44, control.name + " touch target is too short: " + control.height);
    assert.ok(control.width >= 44, control.name + " touch target is too narrow: " + control.width);
  }
  return visible;
}

async function main() {
  assert.equal(fs.existsSync(uploadFile), true, "upload fixture does not exist");
  const port = await freePort();
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "fn145-chromium-"));
  const browser = spawn(
    chromiumBin,
    [
      "--headless=new",
      "--no-sandbox",
      "--disable-gpu",
      "--no-first-run",
      "--no-default-browser-check",
      "--remote-debugging-address=127.0.0.1",
      "--remote-debugging-port=" + port,
      "--user-data-dir=" + profile,
      "about:blank",
    ],
    { stdio: ["ignore", "ignore", "pipe"] }
  );
  let browserErrors = "";
  browser.stderr.on("data", function (chunk) {
    browserErrors += String(chunk);
  });

  let cdp;
  try {
    const pages = await waitForJson(
      "http://127.0.0.1:" + port + "/json/list",
      10_000
    );
    const page = pages.find(function (candidate) {
      return candidate.type === "page";
    });
    assert.ok(page && page.webSocketDebuggerUrl, "Chromium page target missing");
    cdp = new Cdp(page.webSocketDebuggerUrl);
    await Promise.all([
      cdp.call("Page.enable"),
      cdp.call("Runtime.enable"),
      cdp.call("DOM.enable"),
      cdp.call("Network.enable"),
      cdp.call("Accessibility.enable"),
    ]);
    await cdp.call("Emulation.setDeviceMetricsOverride", {
      width: 390,
      height: 844,
      deviceScaleFactor: 3,
      mobile: true,
    });
    await cdp.call("Emulation.setTouchEmulationEnabled", {
      enabled: true,
      maxTouchPoints: 5,
    });
    await cdp.call("Page.addScriptToEvaluateOnNewDocument", {
      source: [
        "try {",
        "  Object.defineProperty(ServiceWorkerRegistration.prototype, 'sync', {",
        "    configurable: true,",
        "    get: function () { return undefined; }",
        "  });",
        "} catch (_error) {}",
      ].join("\n"),
    });

    // Enter via Home's primary Upload link; never open More or scroll to a picker.
    await navigate(cdp, baseUrl + "/", false);
    const loaded = cdp.event("Page.loadEventFired");
    await evaluate(cdp, `document.querySelector('.fn-nav > a[href="/upload"]').click();`);
    await loaded;
    const photoPoint = await waitForValue(cdp, `
      const button = document.querySelector('main [data-capture-picker]');
      if (!button || button.hidden) return null;
      const r = button.getBoundingClientRect(), x = r.x + r.width/2, y = r.y + r.height/2;
      return {x, y, fits: !scrollY && r.top >= 0 && r.bottom <= innerHeight &&
        r.left >= 0 && r.right <= innerWidth && r.height >= 44 &&
        document.elementFromPoint(x, y) === button && !document.querySelector('.fn-more').open};
    `, Boolean, 5_000);
    assert.ok(photoPoint.fits, "Take photo must be tappable in the first viewport");
    const uploadAx = await cdp.call("Accessibility.getFullAXTree");
    assert.ok(uploadAx.nodes.some(n => n.role?.value === "button" && n.name?.value === "Take photo"));
    await evaluate(cdp, `
      document.querySelector('#capture-camera-input').addEventListener('cancel', e => {
        window.cameraCancelled = e.isTrusted;
      }, {once: true});
    `);
    await cdp.call("Page.setInterceptFileChooserDialog", {enabled: true, cancel: true});
    const opened = cdp.event("Page.fileChooserOpened");
    await cdp.call("Input.dispatchTouchEvent", {type: "touchStart", touchPoints: [{x: photoPoint.x, y: photoPoint.y}]});
    await cdp.call("Input.dispatchTouchEvent", {type: "touchEnd", touchPoints: []});
    assert.equal((await opened).mode, "selectSingle");
    await waitForValue(cdp, "return window.cameraCancelled;", Boolean, 5_000);
    assert.equal(await evaluate(cdp, "return (await FinnCaptureStore.listCaptures()).length;"), 0);
    await cdp.call("Page.setInterceptFileChooserDialog", {enabled: false});

    const url = baseUrl + "/upload?mode=camera&intent=receipt";
    await navigate(cdp, url, false);
    const uploadTargets = await captureTouchTargets(cdp, '[data-capture-form] input[type="file"], [data-capture-form] button');
    assert.deepEqual(uploadTargets.map(control => control.tag), ["INPUT", "BUTTON"]);
    assert.deepEqual(uploadTargets.map(control => control.name), ["Receipt, invoice, or statement", "Upload"]);
    await evaluate(
      cdp,
      "await navigator.serviceWorker.ready; return true;"
    );
    await navigate(cdp, url, true);
    const controlled = await waitForValue(
      cdp,
      "return Boolean(navigator.serviceWorker.controller);",
      Boolean,
      5_000
    );
    assert.equal(controlled, true, "offline reload requires an active controller");

    const disabledBackgroundSync = await evaluate(
      cdp,
      [
        "try {",
        "  Object.defineProperty(ServiceWorkerRegistration.prototype, 'sync', {",
        "    configurable: true,",
        "    get: function () { return undefined; }",
        "  });",
        "  return true;",
        "} catch (_error) { return false; }",
      ].join("\n")
    );
    assert.equal(disabledBackgroundSync, true);

    await cdp.call("Network.emulateNetworkConditions", {
      offline: true,
      latency: 0,
      downloadThroughput: 0,
      uploadThroughput: 0,
      connectionType: "none",
    });
    await evaluate(
      cdp,
      "window.dispatchEvent(new Event('offline')); return navigator.onLine;"
    );

    const selectedBatchSize = await evaluate(
      cdp,
      [
        "const transfer = new DataTransfer();",
        "for (let index = 0; index < 21; index += 1) {",
        "  transfer.items.add(new File(",
        "    [new Uint8Array([index, 21, 145, 1])],",
        "    'batch-' + index + '.jpg',",
        "    { type: 'image/jpeg' }",
        "  ));",
        "}",
        "const input = document.querySelector('#capture-files-input');",
        "input.files = transfer.files;",
        "input.dispatchEvent(new Event('change', { bubbles: true }));",
        "return input.files.length;",
      ].join("\n")
    );
    assert.equal(selectedBatchSize, 21);

    // Uploads acknowledge once without mounting a permanent overlay. The
    // linked queue is precached, so the same action works offline.
    await waitForValue(cdp,
      "return document.querySelector('.capture-toast-link')?.textContent;",
      value => value && value.includes("21 files queued"), 10_000);
    assert.equal(await evaluate(cdp, "return document.querySelector('#capture-center') === null;"), true);
    const toastGeometry = await evaluate(cdp, [
      "const toast = document.querySelector('.capture-toast').getBoundingClientRect();",
      "const nav = document.querySelector('.fn-nav').getBoundingClientRect();",
      "return {left:toast.left,right:toast.right,top:toast.top,bottom:toast.bottom,",
      "  navTop:nav.top,navBottom:nav.bottom,navLeft:nav.left,navRight:nav.right,width:innerWidth};",
    ].join("\n"));
    assert.ok(toastGeometry.left >= 0 && toastGeometry.right <= toastGeometry.width);
    assert.ok(toastGeometry.bottom <= toastGeometry.navTop || toastGeometry.top >= toastGeometry.navBottom ||
      toastGeometry.right <= toastGeometry.navLeft || toastGeometry.left >= toastGeometry.navRight,
      "toast must not cover the in-flow navigation");
    const queueLoaded = cdp.event("Page.loadEventFired", 15_000);
    await evaluate(cdp, "document.querySelector('.capture-toast-link').click(); return true;");
    await queueLoaded;
    assert.equal(await evaluate(cdp, "return location.pathname;"), "/processing");

    const pendingBatch = await waitForValue(
      cdp,
      [
        "const records = await FinnCaptureStore.listCaptures();",
        "return {",
        "  records: records.length,",
        "  deviceOwned: records.filter(function (record) { return Boolean(record.file); }).length,",
        "  uniqueIds: new Set(records.map(function (record) { return record.id; })).size,",
        "  rendered: document.querySelectorAll('.capture-status-item').length,",
        "  visibleCount: document.querySelector('#capture-count').innerText",
        "};",
      ].join("\n"),
      function (value) {
        return (
          value &&
          value.records === 21 &&
          value.deviceOwned === 21 &&
          value.uniqueIds === 21 &&
          value.rendered === 21 &&
          value.visibleCount === "21"
        );
      },
      10_000
    );
    assert.equal(pendingBatch.records, 21);

    await cdp.call("Network.emulateNetworkConditions", {
      offline: false,
      latency: 0,
      downloadThroughput: -1,
      uploadThroughput: -1,
      connectionType: "wifi",
    });
    await evaluate(
      cdp,
      "window.dispatchEvent(new Event('online')); return navigator.onLine;"
    );

    const durableBatch = await waitForValue(
      cdp,
      [
        "const records = await FinnCaptureStore.listCaptures();",
        "return {",
        "  records: records.length,",
        "  durable: records.filter(function (record) { return Boolean(record.durableAt) && !record.file; }).length,",
        "  documentIds: new Set(records.map(function (record) { return record.serverDocumentId; })).size",
        "};",
      ].join("\n"),
      function (value) {
        return (
          value &&
          value.records === 21 &&
          value.durable === 21 &&
          value.documentIds === 21
        );
      },
      30_000
    );
    assert.equal(durableBatch.durable, 21);

    const batchServerStatuses = await evaluate(
      cdp,
      [
        "const records = await FinnCaptureStore.listCaptures();",
        "const statuses = await Promise.all(records.map(async function (record) {",
        "  const response = await fetch('/captures/' + encodeURIComponent(record.id));",
        "  return response.ok ? response.json() : null;",
        "}));",
        "return {",
        "  count: statuses.length,",
        "  durable: statuses.filter(function (status) { return status && status.durable === true; }).length",
        "};",
      ].join("\n")
    );
    assert.deepEqual(batchServerStatuses, { count: 21, durable: 21 });

    const separatedReliability = await waitForValue(
      cdp,
      [
        "const records = await FinnCaptureStore.listCaptures();",
        "const response = await fetch('/capture/metrics');",
        "const metrics = await response.json();",
        "return {",
        "  online: records.filter(function (record) { return record.onlineDurableAckMs !== null && Number.isFinite(Number(record.onlineDurableAckMs)); }).length,",
        "  offline: records.filter(function (record) { return record.offlineRecoveryMs !== null && Number.isFinite(Number(record.offlineRecoveryMs)); }).length,",
        "  onlineRecorded: records.filter(function (record) { return record.onlineAckTelemetryRecorded === true; }).length,",
        "  offlineRecorded: records.filter(function (record) { return record.offlineTelemetryRecorded === true; }).length,",
        "  metricOnline: metrics.online_durable_ack.count,",
        "  metricOffline: metrics.offline_recovery.count",
        "};",
      ].join("\n"),
      function (value) {
        return (
          value &&
          value.online === 21 &&
          value.offline === 21 &&
          value.onlineRecorded === 21 &&
          value.offlineRecorded === 21 &&
          value.metricOnline === 21 &&
          value.metricOffline === 21
        );
      },
      10_000
    );
    assert.equal(separatedReliability.metricOnline, 21);
    assert.equal(separatedReliability.metricOffline, 21);

    await evaluate(
      cdp,
      [
        "const records = await FinnCaptureStore.listCaptures();",
        "for (const record of records) await FinnCaptureStore.deleteCapture(record.id);",
        "return (await FinnCaptureStore.listCaptures()).length;",
      ].join("\n")
    );
    await navigate(cdp, url, false);
    await cdp.call("Network.emulateNetworkConditions", {
      offline: true,
      latency: 0,
      downloadThroughput: 0,
      uploadThroughput: 0,
      connectionType: "none",
    });
    await evaluate(
      cdp,
      "window.dispatchEvent(new Event('offline')); return navigator.onLine;"
    );

    const documentNode = await cdp.call("DOM.getDocument", {
      depth: -1,
      pierce: true,
    });
    const inputNode = await cdp.call("DOM.querySelector", {
      nodeId: documentNode.root.nodeId,
      selector: "#capture-page-files",
    });
    assert.ok(inputNode.nodeId, "capture file input missing");
    await cdp.call("DOM.setFileInputFiles", {
      nodeId: inputNode.nodeId,
      files: [uploadFile],
    });
    await evaluate(
      cdp,
      "document.querySelector('[data-capture-form]').requestSubmit(); return true;"
    );
    await waitForValue(cdp,
      "return document.querySelector('.capture-toast-link')?.textContent;",
      value => value && value.includes("1 file queued"), 5_000);
    await navigate(cdp, baseUrl + "/processing", false);

    const pending = await waitForValue(
      cdp,
      [
        "const records = await FinnCaptureStore.listCaptures();",
        "if (records.length !== 1) return null;",
        "const record = records[0];",
        "return {",
        "  id: record.id,",
        "  state: record.state,",
        "  fileSize: record.file && record.file.size,",
        "  persistence: record.storagePersistence,",
        "  statusText: document.querySelector('#capture-center').innerText,",
        "  retryCount: document.querySelectorAll('.capture-status-actions button').length",
        "};",
      ].join("\n"),
      function (value) {
        return (
          value &&
          ["pending", "retry"].includes(value.state) &&
          value.fileSize > 0 &&
          /Pending/.test(value.statusText) &&
          value.retryCount >= 1
        );
      },
      5_000
    );
    assert.match(
      pending.id,
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/
    );
    assert.match(pending.statusText, /Pending/);
    assert.match(pending.statusText, /Background retry is unavailable/);
    assert.ok(pending.retryCount >= 1, "manual Retry must remain visible");
    assert.ok(
      ["persistent", "best_effort", "unsupported"].includes(pending.persistence)
    );
    if (pending.persistence !== "persistent") {
      assert.match(pending.statusText, /not protected from eviction/);
    }

    await navigate(cdp, baseUrl + "/processing", true);
    const afterReload = await waitForValue(
      cdp,
      [
        "const records = await FinnCaptureStore.listCaptures();",
        "if (records.length !== 1) return null;",
        "return {",
        "  id: records[0].id,",
        "  state: records[0].state,",
        "  fileSize: records[0].file && records[0].file.size,",
        "  controlled: Boolean(navigator.serviceWorker.controller),",
        "  heading: document.querySelector('h1') && document.querySelector('h1').innerText",
        "};",
      ].join("\n"),
      function (value) {
        // A wakeup already running when connectivity changes may attempt once;
        // retry is still device-pending, never a durable server acknowledgement.
        return value && ["pending", "retry"].includes(value.state);
      },
      5_000
    );
    assert.equal(afterReload.id, pending.id);
    assert.equal(afterReload.fileSize, pending.fileSize);
    assert.equal(afterReload.controlled, true);
    assert.equal(afterReload.heading, "Processing");
    // IndexedDB recovery precedes the asynchronous queue render after reload.
    await waitForValue(cdp,
      `if (document.getAnimations().some(a => a.id === 'fn-presence')) return 0;
       return Array.from(document.querySelectorAll('.capture-status-actions button'))
         .filter(button => button.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})).length;`,
      count => count === 2, 5_000);
    const pendingTargets = await captureTouchTargets(cdp, '.capture-status-actions button');
    assert.equal(pendingTargets.length, 2);
    assert.ok(pendingTargets.some(control => control.name.startsWith("Retry ")));
    assert.ok(pendingTargets.some(control => control.name === "Remove"));
    const pendingAx = await cdp.call("Accessibility.getFullAXTree");
    const pendingButtonNames = pendingAx.nodes
      .filter(node => !node.ignored && node.role?.value === "button")
      .map(node => node.name?.value);
    for (const control of pendingTargets) assert.ok(pendingButtonNames.includes(control.name));

    await evaluate(
      cdp,
      [
        "Object.defineProperty(ServiceWorkerRegistration.prototype, 'sync', {",
        "  configurable: true,",
        "  get: function () { return undefined; }",
        "});",
        "window.__capturePostIds = []; window.__ackEventStatus = [];",
        "window.__dropFirstCaptureAck = true;",
        "const originalFetch = window.fetch.bind(window);",
        "window.fetch = async function (input, init) {",
        "  const method = String((init && init.method) || 'GET').toUpperCase();",
        "  const target = new URL(typeof input === 'string' ? input : input.url, location.href);",
        "  if (method === 'POST' && target.pathname === '/captures') {",
        "    const captureId = init.body.get('client_capture_id');",
        "    window.__capturePostIds.push(captureId);",
        "    const committed = await originalFetch(input, init);",
        "    if (committed.ok && window.__dropFirstCaptureAck) {",
        "      window.__dropFirstCaptureAck = false;",
        "      await committed.clone().json();",
        "      throw new DOMException('simulated acknowledgement loss', 'AbortError');",
        "    }",
        "    return committed;",
        "  }",
        "  const response = await originalFetch(input, init);",
        "  if (target.pathname.endsWith('/client-event')) window.__ackEventStatus.push(response.status);",
        "  return response;",
        "};",
        "return true;",
      ].join("\n")
    );
    const readOnlyMarker = process.argv[4]; // wrapper-owned temp dir, not an HTTP switch
    fs.writeFileSync(readOnlyMarker, "", {flag: "wx"});
    const reconnectedAt = Date.now();
    await cdp.call("Network.emulateNetworkConditions", {
      offline: false,
      latency: 0,
      downloadThroughput: -1,
      uploadThroughput: -1,
      connectionType: "wifi",
    });
    await evaluate(
      cdp,
      "window.dispatchEvent(new Event('online')); return navigator.onLine;"
    );

    const retained = await waitForValue(cdp, `
      const r = await FinnCaptureStore.getCapture(${JSON.stringify(pending.id)});
      return {state:r.state, automatic:r.autoRetry, bytes:r.file?.size, detail:r.lastError};
    `, r => r.state === "retry" && r.detail.includes("read-only"), 5_000);
    assert.equal(retained.automatic, true);
    assert.equal(retained.bytes, pending.fileSize);
    fs.unlinkSync(readOnlyMarker); // the page's scheduled retry may now commit
    const lostAcknowledgement = await waitForValue(
      cdp,
      [
        "const record = (await FinnCaptureStore.listCaptures())[0];",
        "return {",
        "  state: record && record.state,",
        "  fileSize: record && record.file && record.file.size,",
        "  error: record && record.lastError,",
        "  postIds: window.__capturePostIds.slice()",
        "};",
      ].join("\n"),
      function (value) {
        return value && value.state === "retry" && value.postIds.length === 2 && /timed out/.test(value.error);
      },
      5_000
    );
    assert.equal(lostAcknowledgement.fileSize, pending.fileSize);
    assert.match(lostAcknowledgement.error, /timed out/);
    assert.deepEqual(lostAcknowledgement.postIds, [pending.id, pending.id]);
    fs.writeFileSync(readOnlyMarker, "", {flag: "wx"}); // replay must not need a write

    const acknowledged = await waitForValue(
      cdp,
      [
        "const record = (await FinnCaptureStore.listCaptures())[0];",
        "return {",
        "  id: record && record.id,",
        "  state: record && record.state,",
        "  hasFile: Boolean(record && record.file),",
        "  durableAt: record && record.durableAt,",
        "  documentId: record && record.serverDocumentId,",
        "  postIds: window.__capturePostIds.slice(),",
        "  statusText: document.querySelector('#capture-center').innerText",
        "};",
      ].join("\n"),
      function (value) {
        return value && value.durableAt && !value.hasFile;
      },
      12_000
    );
    const acknowledgementMs = Date.now() - reconnectedAt;
    assert.equal(acknowledged.id, pending.id);
    assert.ok(acknowledged.documentId > 0);
    assert.deepEqual(acknowledged.postIds, [pending.id, pending.id, pending.id]);
    await waitForValue(cdp, "return window.__ackEventStatus;", statuses => statuses.includes(403), 5_000);
    assert.equal(await evaluate(cdp, `return (await FinnCaptureStore.getCapture(${JSON.stringify(pending.id)})).onlineAckTelemetryRecorded;`), false);
    fs.unlinkSync(readOnlyMarker);
    assert.ok(
      acknowledgementMs <= 10_000,
      "durable acknowledgement exceeded 10 seconds"
    );

    const serverStatus = await evaluate(
      cdp,
      [
        "const response = await fetch('/captures/" + pending.id + "');",
        "return response.json();",
      ].join("\n")
    );
    assert.equal(serverStatus.client_capture_id, pending.id);
    assert.equal(serverStatus.durable, true);
    assert.equal(serverStatus.source_document_id, acknowledged.documentId);

    const mobileUx = await evaluate(
      cdp,
      [
        // Upload remains primary. Quick pickers are subordinate to native More;
        // opening the child disclosure alone must not expose them.
        "document.querySelector('details.fab').open = true;",
        "const hiddenPickers = Array.from(document.querySelectorAll('[data-capture-picker]')).map(function (button) {",
        "  const rect = button.getBoundingClientRect();",
        "  return {name: button.textContent.trim(), width: rect.width, height: rect.height,",
        "    visible: button.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}),",
        "    hittable: button.contains(document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2)),",
        "    parentOpen: button.closest('.fn-more').open};",
        "});",
        "const panel = document.querySelector('#capture-center').getBoundingClientRect();",

        "return {",
        "  hiddenPickers: hiddenPickers,",
        "  uploadHref: document.querySelector('.fn-nav>a[href=\"/upload\"]').getAttribute('href'),",
        "  panel: { left: panel.left, right: panel.right, top: panel.top, bottom: panel.bottom },",
        "  position: getComputedStyle(document.querySelector('#capture-center')).position,",
        "  overflow: document.documentElement.scrollWidth - window.innerWidth,",
        "  liveRole: document.querySelector('#capture-announcer').getAttribute('role'),",
        "  liveMode: document.querySelector('#capture-announcer').getAttribute('aria-live')",
        "};",
      ].join("\n")
    );
    assert.equal(mobileUx.overflow <= 0, true);
    assert.equal(mobileUx.liveRole, "status");
    assert.equal(mobileUx.liveMode, "polite");
    assert.ok(!["fixed", "sticky", "absolute"].includes(mobileUx.position));
    assert.equal(mobileUx.uploadHref, "/upload");
    assert.equal(mobileUx.hiddenPickers.length, 2);
    for (const control of mobileUx.hiddenPickers) {
      assert.equal(control.parentOpen, false);
      assert.equal(control.visible, false);
      // Native closed details may retain descendant layout rectangles. Its
      // hidden controls must instead be absent from hit testing and AX.
      assert.equal(control.hittable, false);
    }
    assert.equal(await evaluate(cdp, "return document.querySelector('#capture-toggle') === null;"), true);

    const ax = await cdp.call("Accessibility.getFullAXTree");
    const accessibleButtons = ax.nodes
      .filter(function (node) {
        return !node.ignored && node.role && node.role.value === "button";
      })
      .map(function (node) {
        return node.name && node.name.value;
      });
    assert.ok(!accessibleButtons.includes("Take photo"));
    assert.ok(!accessibleButtons.includes("Upload files"));
    const disclosedPickers = await evaluate(cdp, [
      "const more = document.querySelector('.fn-more'); more.open = true;",
      "const controls = Array.from(document.querySelectorAll('[data-capture-picker]')).map(button => {",
      "  const rect = button.getBoundingClientRect();",
      "  return {visible:button.checkVisibility(),height:rect.height,width:rect.width}; });",
      "more.open = false; return controls;",
    ].join("\n"));
    assert.equal(disclosedPickers.length, 2);
    assert.ok(disclosedPickers.every(control => control.visible && control.height >= 48 && control.width >= 48));
    await navigate(cdp, baseUrl + "/", false);
    assert.equal(await evaluate(cdp, "return document.querySelector('#capture-center') === null;"), true);
    assert.equal(await evaluate(cdp, "return document.querySelector('#toast').childElementCount;"), 0);

    // Isolate the worker from page timers: no page submission or manual Retry.
    // A real share POST takes device custody even though the server is paused.
    const inertLoaded = cdp.event("Page.loadEventFired");
    await cdp.call("Page.navigate", {url: baseUrl + "/static/capture-store.js"});
    await inertLoaded;
    // The readback client has IndexedDB access but no page outbox drainer.
    await evaluate(cdp, `await new Promise((resolve, reject) => {
      const script = document.createElement('script'); script.src = '/static/capture-store.js';
      script.onload = resolve; script.onerror = reject; document.head.append(script);
    });`);
    fs.writeFileSync(readOnlyMarker, "", {flag: "wx"});
    const registrationEvent = cdp.event("ServiceWorker.workerRegistrationUpdated");
    await cdp.call("ServiceWorker.enable");
    const registrations = (await registrationEvent).registrations;
    const registrationId = registrations.find(r => r.scopeURL === baseUrl + "/").registrationId;
    const wakeWorker = () => cdp.call("ServiceWorker.dispatchSyncEvent", {
      origin: baseUrl, registrationId, tag: "finn-capture-outbox", lastChance: false,
    });
    await evaluate(cdp, `
      window.workerCasePagePosts = 0;
      const originalFetch = window.fetch.bind(window);
      window.fetch = (input, init) => {
        if (input === '/captures' && init?.method === 'POST') window.workerCasePagePosts++;
        return originalFetch(input, init);
      };
      const form = new FormData();
      form.append('files', new File(['generated worker original'], 'worker.txt'));
      const response = await fetch('/share-target', {method:'POST',body:form});
      if (!response.ok || new URL(response.url).searchParams.get('shared') !== '1') throw Error('share not queued');
    `);
    await wakeWorker();
    const workerRecord = `const r = (await FinnCaptureStore.listCaptures()).find(r => r.name === 'worker.txt');`;
    const waiting = await waitForValue(cdp, workerRecord + `
      return r && {id:r.id,state:r.state,automatic:r.autoRetry,original:await r.file?.text(),error:r.lastError};
    `, r => r?.state === 'retry', 5_000);
    assert.equal(waiting.automatic, true);
    assert.equal(waiting.original, 'generated worker original');
    assert.match(waiting.error, /read-only/);
    fs.unlinkSync(readOnlyMarker);
    await wakeWorker();
    const recovered = await waitForValue(cdp, workerRecord + `
      return r && {id:r.id, released:r.file === null, doc:r.serverDocumentId, durable:r.durableAt};
    `, r => r?.released, 5_000);
    assert.equal(recovered.id, waiting.id);
    assert.ok(recovered.doc && recovered.durable);
    const receipt = await (await fetch(baseUrl + '/captures/' + waiting.id)).json();
    assert.equal(receipt.source_document_id, recovered.doc);
    assert.equal(receipt.channel, 'share');
    assert.equal(await evaluate(cdp, 'return window.workerCasePagePosts;'), 0);

    console.log(
      JSON.stringify(
        {
          result: "pass",
          read_only_page_retry_and_lost_ack: true,
          read_only_worker_share_recovered: true,
          page_batch_records: pendingBatch.records,
          page_batch_durable_statuses: batchServerStatuses.durable,
          client_capture_id: pending.id,
          source_document_id: acknowledged.documentId,
          offline_reload_preserved_bytes: pending.fileSize,
          post_capture_ids: acknowledged.postIds,
          acknowledgement_ms: acknowledgementMs,
          terminal_device_state: acknowledged.state,
          terminal_server_state: serverStatus.server_state,
          storage_persistence: pending.persistence,
          background_sync_fallback: "manual retry visible",
          mobile_viewport: "390x844x3 touch",
          upload_touch_targets: uploadTargets,
          pending_touch_targets: pendingTargets,
          hidden_legacy_pickers: mobileUx.hiddenPickers,
          accessible_pending_buttons: pendingButtonNames.filter(Boolean),
        },
        null,
        2
      )
    );
  } catch (error) {
    if (browserErrors) {
      error.message += "\nChromium stderr:\n" + browserErrors.slice(-4_000);
    }
    throw error;
  } finally {
    if (cdp) cdp.close();
    browser.kill("SIGTERM");
    await pause(100);
    fs.rmSync(profile, { recursive: true, force: true });
  }
}

main().catch(function (error) {
  console.error(error.stack || error);
  process.exitCode = 1;
});
