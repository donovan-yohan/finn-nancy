'use strict';
(() => {
  const root = document.querySelector('[data-banking]');
  if (!root) return;
  let csrf = null;
  let busy = false;
  const error = document.getElementById('banking-error');
  const explain = {
    invalid_receipt_extraction: 'This receipt changed. Reload and review the original again.',
    stale_review_plan: 'This transaction changed. Reload and review it again.',
    stale_alert_review: 'This alert was reviewed elsewhere. Reload to see its current review.',
    alert_account_changed: 'The account mapping changed. Reload before confirming.',
    invalid_alert_review: 'Enter a reason for this review.',
    candidate_acknowledgement_required: 'Review the equal-amount candidates and confirm this is a separate transaction.',
    flow_requires_reviewed_relationship: 'Choose accounting meaning. Transfers, refunds and reimbursements need relationship review.',
    account_or_evidence_conflict: 'Account mapping or accepted evidence conflicts. Revoke the existing association before changing it.'
  };
  async function call(path, body) {
    if (!csrf) {
      const response = await fetch('/connections/data/overview', {cache:'no-store'});
      if (!response.ok) throw new Error('Unable to load connection settings.');
      csrf = (await response.json()).csrf;
    }
    let response, value;
    try {
      response = await fetch('/connections/data/' + path, {
        method:'POST', headers:{'Content-Type':'application/json','X-Banking-CSRF':csrf},
        body:JSON.stringify(body), credentials:'same-origin', cache:'no-store'
      });
      value = await response.json();
    } catch { throw uncertain(); }
    if (!response.ok) {
      if (response.status >= 500) throw uncertain();
      throw new Error(explain[value?.detail] || String(value?.detail || 'Unable to save.').replaceAll('_',' '));
    }
    const expected = path === 'receipt' ? 'attached' : path.startsWith('rogers-alert/') ? body.action
      : {new:'booked', match:'matched', exclude:'excluded', revoke:'revoked'}[body.action];
    const positiveId = id => Number.isSafeInteger(id) && id > 0;
    if (!expected || value?.status !== expected ||
        (path.startsWith('rogers-alert/') && !positiveId(value.review_id)) ||
        (body.transaction_id && value.transaction_id !== body.transaction_id) ||
        (['booked','matched','attached','revoked'].includes(expected) && !positiveId(value.transaction_id))) throw uncertain();
  }
  function uncertain() {
    const error = new Error('The result is not confirmed. Reload and check the bank feed before trying again.');
    error.uncertain = true;
    return error;
  }
  // A one-shot presentation receipt for the immediate successor only. Keep
  // financial data, operation keys and URLs out of browser storage.
  const marker = 'banking:accepted-from';
  const nav = window.navigation;
  if (root.dataset.banking === 'feed') {
    try {
      const from = sessionStorage.getItem(marker);
      sessionStorage.removeItem(marker);
      if (from && from === nav?.activation?.from?.id && ['push','reload'].includes(nav.activation.navigationType)) {
        window.fnMotion?.success(root.querySelector('h1'));
      }
    } catch { /* Storage can be disabled. The refreshed feed is authoritative. */ }
  }
  // Buttons unlock before the next document arrives. An edit in that gap
  // supersedes both the button check and its one-shot feed decoration.
  let confirmedForm = null;
  function edited(event) {
    if (!confirmedForm?.contains(event.target)) return;
    confirmedForm = null;
    window.fnMotion?.begin(null, root).finish('cancelled');
  }
  for (const type of ['input', 'change', 'reset']) root.addEventListener(type, edited);
  function showFeed() {
    const review = root.dataset.banking === 'review';
    const expected = review ? new URL('/bank-feed', location.href).href : location.href;
    const from = nav?.currentEntry?.id;
    if (from && confirmedForm) nav.addEventListener('navigate', event => {
      if (event.destination.url !== expected) return;
      event.signal.addEventListener('abort', () => window.removeEventListener('pagehide', save), {once:true});
      function save() {
        if (!confirmedForm) return;
        try { sessionStorage.setItem(marker, from); } catch { /* Optional decoration. */ }
      }
      window.addEventListener('pagehide', save, {once:true});
    }, {once:true});
    if (review) location.assign('/bank-feed');
    else location.reload();
  }
  const change = window.fnMotion?.change || ((region, mutate) => mutate());
  async function run(event, action) {
    if (busy) return;
    busy = true;
    confirmedForm = null;
    if (error && !error.hidden) change(root, () => { error.hidden = true; error.textContent = ''; });
    const form = event.currentTarget;
    const button = event.submitter || form.querySelector('[type=submit]');
    const motion = window.fnMotion?.begin(button, root);
    const controls = [...root.querySelectorAll('button')].map(el => [el,el.disabled]);
    controls.forEach(([el]) => {el.disabled = true;});
    try {
      const data = new FormData(form);
      await action(data);
      // Compare the fields actually sent, including unchecked/absent choices.
      if (new URLSearchParams(data).toString() === new URLSearchParams(new FormData(form)).toString()) {
        confirmedForm = form;
      }
      motion?.finish(confirmedForm ? 'accepted' : 'cancelled');
      showFeed();
    } catch (e) {
      motion?.finish(e.uncertain ? 'uncertain' : 'refused');
      if (error) {
        change(root, () => { error.textContent = e.message; error.hidden = false; });
        error.focus({preventScroll:true});
        error.scrollIntoView({block:'nearest'});
      }
    }
    finally {busy = false; controls.forEach(([el,disabled]) => {el.disabled = disabled;});}
  }
  const decision = document.getElementById('banking-decision');
  for (const form of root.querySelectorAll('.banking-alert')) {
    form.addEventListener('submit', event => {event.preventDefault();
      const action = event.submitter?.value;
      if (action !== 'confirm' && action !== 'dismiss') return;
      run(event, async data => {
        await call('rogers-alert/' + form.dataset.alert, {
          expected_review_id:Number(form.dataset.review), action,
          account_id:action === 'confirm' ? Number(form.dataset.account) : null,
          reason:String(data.get('reason'))
        });
      });
    });
  }
  for (const template of root.querySelectorAll('template[data-receipt-origin]')) {
    if (template.dataset.receiptOrigin === location.origin) {
      change(template.parentElement, () => template.parentElement.querySelector('[data-receipt-matches]').replaceWith(template.content));
    }
    template.remove();
  }
  for (const form of document.querySelectorAll('.banking-receipt')) {
    form.addEventListener('submit', event => {event.preventDefault();run(event, async data => {
      form.dataset.operationKey ||= crypto.randomUUID();
      await call('receipt',{receipt_token:form.dataset.receiptToken,
        extraction_id:Number(form.dataset.extraction),transaction_id:Number(data.get('transaction_id')),
        reason:String(data.get('reason')),operation_key:form.dataset.operationKey});
    });});
  }
  if (decision) decision.addEventListener('submit', event => {event.preventDefault();run(event, async data => {
    const selection = String(data.get('action'));
    let operationKey = decision.dataset.operationKey;
    if (!operationKey) {operationKey = crypto.randomUUID(); decision.dataset.operationKey = operationKey;}
    await call('decision/' + root.dataset.subject, {fingerprint:root.dataset.fingerprint, operation_key:operationKey,
      action:selection.startsWith('match:') ? 'match' : selection, transaction_id:selection.startsWith('match:') ? Number(selection.split(':')[1]) : null,
      flow_kind:data.get('flow_kind') || 'unknown',reason:String(data.get('reason')), acknowledge_candidates:data.has('acknowledge_candidates')});
  });});
  root.dataset.bankingReady = 'true';
})();
