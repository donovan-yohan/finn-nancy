/* Presentation only. The action owner alone can confirm an outcome. */
(() => {
  'use strict';
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const actions = new Map(), marks = new WeakMap(), last = new WeakMap();
  const observers = new Set(), effects = new Map(), swaps = new WeakMap(), requests = new WeakMap();
  let serial = 0, layoutVersion = 0, leaving, submission;

  // A still-controlling previous worker knows the unversioned stylesheet but
  // not this new script. Revalidate just that asset on the upgrade navigation.
  const tokens = getComputedStyle(document.documentElement);
  if (!tokens.getPropertyValue('--fn-presence') && navigator.serviceWorker?.controller) {
    const sheet = document.querySelector('link[href="/static/foundation/components.css"]');
    if (sheet) sheet.href += '?motion=11';
  }

  function begin(control, scope = control) {
    const id = ++serial;
    actions.get(scope)?.clear();
    marks.get(control)?.clear();
    let node, expiry, busy;
    function clear() {
      clearTimeout(expiry);
      if (actions.get(scope) === action) actions.delete(scope);
      if (!node || marks.get(node) !== action) return;
      marks.delete(node);
      delete node.dataset.fnMotion;
      if (busy && node.getAttribute('aria-busy') === 'true') node.removeAttribute('aria-busy');
    }
    function paint(target, state) {
      node = target;
      last.set(node, id);
      marks.set(node, action);
      node.dataset.fnMotion = state;
      busy = state === 'pending' && !node.hasAttribute('aria-busy');
      if (busy) node.setAttribute('aria-busy', 'true');
    }
    const action = {clear};
    actions.set(scope, action);
    if (control?.isConnected) paint(control, 'pending');
    return {finish(outcome, destination = control) {
      if (actions.get(scope) !== action || expiry) return;
      clear();
      if (outcome !== 'accepted' || !destination?.isConnected || last.get(destination) > id) return;
      marks.get(destination)?.clear();
      actions.set(scope, action);
      paint(destination, 'accepted');
      expiry = setTimeout(clear, 1000); // Only the lifetime of the decorative check.
    }};
  }

  function stop(node) {
    effects.get(node)?.cancel();
    effects.delete(node);
    node.removeAttribute('data-fn-fold');
  }
  function settle() {
    layoutVersion++;
    effects.forEach((_, node) => stop(node));
  }
  function play(node, frames, closing = false) {
    const duration = 2 * parseFloat(tokens.getPropertyValue('--motion'));
    if (!duration || reduced.matches || !node.animate) return;
    stop(node);
    if (closing) node.dataset.fnFold = '';
    const animation = node.animate(frames, {id:'fn-presence', duration, easing: tokens.getPropertyValue('--ease').trim()});
    effects.set(node, animation);
    const done = () => { if (effects.get(node) === animation) stop(node); };
    animation.finished.then(done, done);
  }
  function resize(node, before, after, closing) {
    if (before === after) return;
    play(node, [before, after].map(h => ({height:`${h}px`, overflow:'clip', alignContent:'start'})), closing);
  }

  // Measure the local border box (including collapsed gaps) and visible children
  // in its own coordinates. Outer siblings move with height, never a second FLIP.
  function layout(region, anchor) {
    const box = region.getBoundingClientRect(), children = new Map();
    const start = anchor ? anchor.nextElementSibling : region.firstElementChild;
    for (let child = start; child; child = child.nextElementSibling) {
      const rect = child.getBoundingClientRect();
      if (!rect.height || rect.bottom < 0 || rect.top > innerHeight) continue;
      const key = child.id || child.dataset.captureId || child;
      children.set(key, {child, x:rect.x-box.x, y:rect.y-box.y});
    }
    return {height:box.height, children};
  }
  function measure(region, polling = false, anchor = null) {
    if (!region?.isConnected || reduced.matches || !region.animate) return;
    const from = layout(region, anchor), version = layoutVersion;
    return () => {
      if (!region.isConnected || reduced.matches || version !== layoutVersion) return;
      stop(region);
      for (const {child} of from.children.values()) if (effects.has(child)) stop(child);
      const to = layout(region, anchor);
      if (!region.getClientRects().length || (polling && from.height === to.height)) return;
      resize(region, from.height, to.height);
      for (const [key, {child,x,y}] of to.children) {
        const old = from.children.get(key);
        if (!old) play(child, [{opacity:0}, {}]);
        else if (old.x !== x || old.y !== y) {
          play(child, [{translate:`${old.x-x}px ${old.y-y}px`}, {translate:'0 0'}]);
        }
      }
    };
  }
  function change(region, mutate) {
    const finish = measure(region);
    const result = mutate();
    finish?.();
    return result;
  }

  // Native click activation (including Enter/Space) changes open, focus and AX.
  // Read both sides of the default action without intercepting the toggle.
  document.addEventListener('click', event => {
    // Native fragment scrolling measures the destination once. Finish upstream
    // folds first, including queued frames and repeat clicks on the same hash.
    if (event.target.closest?.('a[href^="#"]')) return settle();
    const details = event.target.closest?.('summary')?.parentElement;
    if (!(details instanceof HTMLDetailsElement) || reduced.matches || !details.animate) return;
    const open = details.open, version = layoutVersion;
    const nav = details.matches('.fn-more') && measure(details.parentElement);
    const before = details.getBoundingClientRect().height;
    const companion = details.nextElementSibling;
    const adjacent = companion?.matches('.activity-row-actions') && measure(companion);
    requestAnimationFrame(() => {
      if (event.defaultPrevented || !details.isConnected || open === details.open || version !== layoutVersion) return;
      if (nav) return nav();
      stop(details);
      resize(details, before, details.getBoundingClientRect().height, open);
      if (adjacent) adjacent();
    });
  }, true);

  function submitControl(form, button) {
    if (button?.getClientRects().length) return button;
    return form.querySelector('.tx-toolbar button[type=submit]') ||
      [...form.elements].find(n => n.type === 'submit' && n.getClientRects().length) || form;
  }
  document.addEventListener('htmx:beforeSend', ({detail}) => {
    if (!detail?.xhr || !detail.elt) return;
    const {elt, target, xhr, requestConfig} = detail;
    // A mixed read/write panel can assign progress to its admitted request.
    if (target?.hasAttribute('data-fn-request-owner')) return;
    const control = elt instanceof HTMLFormElement ? submitControl(elt, requestConfig?.triggeringEvent?.submitter) : elt;
    if (!control.matches('button, input, a, form')) return; // No progress for polls or hydration.
    const handle = begin(control, target);
    requests.set(xhr, handle);
    xhr.addEventListener('loadend', () => handle.finish('ready'), {once:true});
  });
  document.addEventListener('htmx:afterRequest', ({detail}) => {
    requests.get(detail?.xhr)?.finish('ready');
  });
  document.addEventListener('htmx:beforeSwap', ({detail}) => {
    if (!detail?.shouldSwap || !detail.xhr || !detail.requestConfig) return;
    const {xhr, target, requestConfig} = detail;
    const outer = requestConfig.elt?.getAttribute('hx-swap') === 'outerHTML';
    const polling = requestConfig.elt?.matches('[hx-trigger^=every]');
    // Pagination replaces only its tail. Don't reread earlier pages of rows.
    const anchor = outer && target.matches('.load-more') ? target.previousElementSibling : null;
    swaps.set(xhr, measure(outer ? target.parentElement : target, polling, anchor));
  });
  document.addEventListener('htmx:afterSwap', ({detail}) => {
    if (!detail?.xhr) return;
    const finish = swaps.get(detail.xhr);
    swaps.delete(detail.xhr);
    finish?.();
  });

  function cancelNavigation() {
    leaving?.finish('cancelled');
    leaving = submission = null;
  }
  // Capture also sees external submitters and forms that stop propagation.
  // A microtask can run between native event listeners, before preventDefault.
  window.addEventListener('submit', event => {
    const form = event.target, button = event.submitter;
    if (!(form instanceof HTMLFormElement) || !event.isTrusted) return;
    const admit = source => {
      if (submission !== admit) return;
      submission = null;
      if (event.defaultPrevented || !form.isConnected || (source && source !== form && source !== button)) return;
      const target = button?.getAttribute('formtarget') ?? form.getAttribute('target') ?? document.querySelector('base[target]')?.target;
      const method = button?.getAttribute('formmethod') ?? form.getAttribute('method');
      // A successful control named action or method shadows the IDL property.
      const raw = button?.getAttribute('formaction') ?? form.getAttribute('action');
      let url;
      try { url = new URL(raw || location.href, document.baseURI); } catch { return; }
      if ((target && target.toLowerCase() !== '_self') || method?.toLowerCase() === 'dialog' || url.origin !== location.origin) return;
      leaving?.finish('cancelled');
      leaving = begin(submitControl(form, button), form);
      observers.forEach(observe => observe(form, button));
    };
    submission = admit;
    // A modified activation into another browsing context never navigates here.
    if (!window.navigation) requestAnimationFrame(() => admit());
  }, true);
  window.navigation?.addEventListener('navigate', event => {
    if (event.hashChange) settle();
    if (event.hashChange || event.downloadRequest != null) return cancelNavigation();
    submission?.(event.sourceElement);
    const active = leaving;
    event.signal.addEventListener('abort', () => { if (active === leaving) cancelNavigation(); }, {once:true});
  });
  window.navigation?.addEventListener('navigateerror', cancelNavigation);
  window.addEventListener('pagehide', () => {
    cancelNavigation();
    actions.forEach(action => action.clear());
    settle();
  });
  window.addEventListener('pageshow', cancelNavigation);
  window.addEventListener('resize', settle);
  reduced.addEventListener('change', settle);
  window.fnMotion = Object.freeze({begin, change,
    success(element) { if (element?.isConnected) begin(element).finish('accepted'); },
    onNativeSubmit(callback) { observers.add(callback); return () => observers.delete(callback); },
  });
})();
