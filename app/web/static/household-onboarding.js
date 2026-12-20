/* Connections-only controller. No financial drafts are stored outside this page. */
'use strict';
(function (global) {
  function hostedLink(value) {
    if (typeof value !== 'string' || value.trim() !== value || /[\u0000-\u0020\u007f]/.test(value)) throw new Error('Invalid Plaid destination.');
    let url;
    try { url = new URL(value); } catch (_) { throw new Error('Invalid Plaid destination.'); }
    if (url.origin !== 'https://secure.plaid.com' || !url.pathname.startsWith('/hl/') || url.username || url.password) {
      throw new Error('Invalid Plaid destination.');
    }
    return url.href;
  }
  function bindingPayload(context, values) {
    const positive = value => /^[1-9]\d*$/.test(String(value)) && Number.isSafeInteger(Number(value));
    if (!values.owner || (values.owner !== 'shared' && !positive(values.owner))) throw new Error('Choose a personal or shared account owner.');
    if (values.account_id !== 'new' && !positive(values.account_id)) throw new Error('Choose a ledger account or create one.');
    if (!['primary','secondary'].includes(values.role)) throw new Error('Choose a bank feed source role.');
    if (![true,false,'include','exclude'].includes(values.included)) throw new Error('Choose include or exclude for household review.');
    const creating = values.account_id === 'new';
    if (creating && !String(values.new_name || '').trim()) throw new Error('Enter the new account name.');
    return {
      connection_id:Number(context.connectionId), provider_account_id:context.providerAccount,
      expected_revision:Number(context.revision), account_id:creating ? null : Number(values.account_id),
      included:values.included === true || values.included === 'include', ownership:values.owner === 'shared' ? 'shared' : 'personal',
      owner_member_id:values.owner === 'shared' ? null : Number(values.owner), role:values.role,
      new_name:creating ? String(values.new_name) : null, new_kind:creating ? String(values.new_kind) : null
    };
  }
  function schedulePayload(data, values) {
    const pins = [data.connectionId, data.memberId, data.revision, data.accessRevision];
    if (data.consentId !== '') pins.push(data.consentId);
    if (pins.some(pin => !/^(0|[1-9]\d*)$/.test(pin) || !Number.isSafeInteger(Number(pin)))) {
      throw new Error('Cannot verify this schedule. Reload Connections before editing.');
    }
    return {
      connection_id:Number(data.connectionId), member_id:Number(data.memberId),
      enabled:values.enabled, interval_seconds:Number(values.interval_seconds),
      expected_revision:Number(data.revision), expected_access_revision:Number(data.accessRevision),
      expected_consent_id:data.consentId ? Number(data.consentId) : null
    };
  }
  // Both POST and authoritative GET belong to the same admission. A failed GET
  // leaves mutations fenced; recovery reads state without replaying the POST.
  function createOperationOwner(hooks) {
    let busy = false, blocked = false;
    async function read() {
      try {
        const next = await hooks.refresh();
        blocked = false;
        busy = false;
        hooks.unlock(next);
      } catch (error) {
        blocked = true;
        busy = false;
        hooks.fail(error, true);
      }
    }
    return {
      get busy() { return busy; }, get blocked() { return blocked; },
      async run(action) {
        if (busy || blocked) return;
        busy = true;
        hooks.lock();
        let result;
        try { result = await action(); }
        catch (error) { hooks.fail(error, false); }
        await read();
        busy = false;
        return result;
      },
      async retryRead() {
        if (busy) return;
        busy = true;
        hooks.lock();
        await read();
        busy = false;
      }
    };
  }
  function uncertainError(message = 'The result is not confirmed. Check current state before trying again.') {
    const error = new Error(message);
    error.uncertain = true;
    return error;
  }
  function retainedDrafts(drafts, clearedKey) {
    return drafts.filter(draft => draft.key !== clearedKey);
  }
  function mount(initialRoot) {
    if (!initialRoot || initialRoot.dataset.onboardingReady) return null;
    const doc = initialRoot.ownerDocument;
    const win = doc.defaultView;
    const root = initialRoot;
    const baselines = new WeakMap();
    const change = win.fnMotion?.change || ((region, mutate) => mutate());
    let csrf = null;
    let capture = null;
    const readOnlyDrafts = new Map();
    let context = null;
    let outcome = null;
    let activeLink = null;
    const messages = {
      duplicate_member_name:'That name is already used. Choose a different household name.',
      household_member_name_exists:'That name is already used. Choose a different household name.',
      invalid_member_name:'Enter a name from 1 to 100 characters without control characters.',
      member_name_required:'Enter a name for this household member.',
      member_name_exists:'That name is already used. Choose a different household name.',
      member_name_control_characters:'Enter a name without control characters or line breaks.',
      member_name_too_long:'Use a name of 100 characters or fewer.',
      household_member_name_required:'Name this household member before connecting a bank.',
      current_member_consent_required:'Current consent is required for this member.',
      stale_schedule:'Schedule changed elsewhere. Review the current settings.',
      stale_consent:'Consent changed. Review the current settings.',
      schedule_access_required:'Schedule access changed. Use the currently paired browser or client, or ask the household operator about pairing.',
      connection_not_active:'This connection is no longer active.',
      invalid_interval:'Choose an available interval.',
      member_link_unresolved_check_existing_session:'A connection for this member is unresolved. Check it in the browser that started it. Do not connect again until its outcome is resolved.',
      egress_blocked:'Bank access is unavailable. Ask the operator to check connection settings.',
      sync_in_progress:'This connection is already syncing. Wait for it to finish.',
      sync_consent_changed:'Consent changed during sync. No data was staged from that attempt.',
      read_only:'This workspace is read-only. Ask the operator to enable changes.',
      stale_binding:'This account changed. Check the current mapping before saving again.',
      stale_binding_revision:'This account changed. Check the current mapping before saving again.',
      account_or_evidence_conflict:'This mapping conflicts with existing evidence. Check the ledger account and source role.',
      explicit_owner_required:'Choose a personal or shared account owner.',
      link_outcome_uncertain_do_not_retry:'Connection outcome uncertain. Do not connect again. Verify access in Plaid or your bank.',
      revocation_uncertain_do_not_retry:'Disconnection is not confirmed. Do not retry. Check access in Plaid or your bank.',
      browser_session_required:'Your connection session expired. Check current state before trying again.',
      trusted_origin_required:'This address cannot make changes. Open the configured trusted address.',
      link_session_expired:'This connection attempt expired before Plaid finished. Connect again when ready.',
      link_session_not_found:'This connection attempt is no longer available. Check current state.',
      connection_not_repairable:'This connection no longer needs repair. Showing its current state.',
      link_already_consumed:'This connection attempt was already used. Showing its current state.',
      browser_session_mismatch:'This connection was started in another browser. It finishes automatically there or on the server.'
    };
    const all = (selector, parent = root) => [...parent.querySelectorAll(selector)];
    const findScope = key => all('[data-scope]').find(el => el.dataset.scope === key);
    const fields = form => [...form.elements].filter(el => el.name && ['INPUT','SELECT','TEXTAREA'].includes(el.tagName));
    function values(form) {
      return Object.fromEntries(fields(form).map(el => [el.name, el.type === 'checkbox' ? el.checked : el.value]));
    }
    const same = (a,b) => JSON.stringify(a) === JSON.stringify(b);
    function scheduleFence(form) {
      const data = form.dataset;
      if (data.form === 'auto-sync') return [data.memberId, data.revision, data.consentId,
        data.accessRevision, data.canEdit, data.canEnable, form.elements.enabled.disabled].join(':');
    }
    // Readback replaces markup, not the controller in an open tab. Keep a
    // usable disclosure on the wire and enhance both heading layouts here.
    function enableName(form) {
      const detail = form.closest('details');
      const title = doc.getElementById(form.dataset.draftKey + '-title');
      if (form.elements.name.disabled) {
        detail.replaceWith(title);
        return;
      }
      const button = doc.createElement('button');
      button.type = 'button';
      button.className = 'fn-edit-value';
      button.id = 'edit-' + form.dataset.draftKey;
      button.dataset.action = 'edit-name';
      form.id = 'member-editor-' + form.dataset.memberId;
      button.setAttribute('aria-controls', form.id);
      button.setAttribute('aria-label', detail.querySelector('summary').getAttribute('aria-label') || 'Edit name for ' + title.textContent);
      title.setAttribute('aria-label', title.textContent);
      const name = doc.createElement('span');
      name.className = 'fn-edit-text';
      name.textContent = title.textContent;
      button.append(name);
      title.replaceChildren(button);
      detail.replaceWith(title, form);
      setNameOpen(form, detail.open);
    }
    function initialize() {
      for (const time of all('time[datetime]')) {
        const date = new Date(time.dateTime);
        if (Number.isFinite(date.getTime())) time.textContent = date.toLocaleString(undefined, {
          year:'numeric', month:'short', day:'numeric', hour:'numeric', minute:'2-digit', second:'2-digit', timeZoneName:'short'
        });
      }
      // Native selects own focus and input, but their closed labels cannot wrap.
      for (const select of all('.household-binding select, .household-schedule select')) {
        const label = doc.createElement('span');
        label.className = 'form-select household-selection';
        label.setAttribute('aria-hidden', 'true');
        select.parentElement.classList.add('household-choice');
        select.after(label);
      }
      for (const form of all('form[data-form]')) {
        if (form.dataset.form === 'member-rename') enableName(form);
        baselines.set(form, values(form));
        if (form.dataset.revision !== undefined) form.dataset.baselineRevision = form.dataset.revision;
        updateForm(form);
      }
    }
    function showUnsaved(form, dirty) {
      const status = form.querySelector('[data-unsaved]');
      const message = dirty ? 'Unsaved changes. The current schedule still applies.' : '';
      if (status.textContent === message) return;
      status.classList.toggle('visually-hidden', !dirty);
      status.textContent = message;
    }
    function setNameOpen(form, open) {
      const button = doc.getElementById('edit-' + form.dataset.draftKey);
      form.hidden = !open;
      button.setAttribute('aria-expanded', String(open));
      return button;
    }
    function updateForm(form) {
      if (form.dataset.form === 'member-rename') {
        const input = form.elements.name;
        form.querySelector('[type=submit]').disabled = input.disabled || !input.value.trim() || input.value === baselines.get(form).name;
        return;
      }
      if (!['binding','auto-sync'].includes(form.dataset.form)) return;
      for (const label of all('.household-selection', form)) {
        label.textContent = label.previousElementSibling.selectedOptions[0]?.label ?? '';
      }
      if (form.dataset.form === 'auto-sync') {
        const enabled = form.elements.enabled;
        const locked = form.dataset.canEdit !== 'true' || owner.busy || owner.blocked;
        const canEnable = form.dataset.canEnable === 'true';
        const dirty = !same(values(form), baselines.get(form));
        form.elements.interval_seconds.disabled = locked || !enabled.checked || !canEnable;
        form.querySelector('[data-save]').disabled = locked || (enabled.checked && !canEnable)
          || (!dirty && form.dataset.revision !== '0');
        showUnsaved(form, dirty);
        return;
      }
      const creating = form.elements.account_id.value === 'new';
      const group = form.querySelector('[data-new-account]');
      group.hidden = !creating;
      const readOnly = root.dataset.readOnly === 'true' || form.dataset.readOnly === 'true';
      group.disabled = !creating || readOnly || owner.busy || owner.blocked;
      form.querySelector('[data-save]').disabled = readOnly || owner.busy || owner.blocked || same(values(form), baselines.get(form));
    }
    function rememberFocus(el = doc.activeElement) {
      if (!el || !root.contains(el)) return null;
      return {id:el.id, key:el.dataset.focusKey,
        form:el.form?.dataset.draftKey, name:el.name,
        start:typeof el.selectionStart === 'number' ? el.selectionStart : null,
        end:typeof el.selectionEnd === 'number' ? el.selectionEnd : null};
    }
    function restoreFocus(saved) {
      if (!saved || saved.external) return;
      let target = saved.id ? doc.getElementById(saved.id) : null;
      if (!target && saved.key) target = all('[data-focus-key]').find(el => el.dataset.focusKey === saved.key);
      if (!target && saved.form) {
        const form = all('form[data-draft-key]').find(el => el.dataset.draftKey === saved.form);
        target = form && (saved.name ? fields(form).find(el => el.name === saved.name) : form.querySelector('input,select,button'));
      }
      if (target?.disabled) target = null;
      if (!target && context?.memberId) target = doc.getElementById('member-' + context.memberId + '-title');
      if (!target && context?.scope) target = findScope(context.scope)?.querySelector('summary,[tabindex],input,button');
      if (target) {
        for (let parent = target.parentElement; parent && parent !== root; parent = parent.parentElement) {
          if (parent.tagName === 'DETAILS') parent.open = true;
        }
      }
      if (target && !target.disabled) {
        target.focus({preventScroll:true});
        if (outcome?.focus) target.scrollIntoView?.({block:saved.block || 'nearest'});
        if (saved.start !== null && target.setSelectionRange) {
          try { target.setSelectionRange(saved.start, saved.end); } catch (_) { /* native select */ }
        }
      }
    }
    function snapshot() {
      const drafts = all('form[data-draft-key]').filter(form => !same(values(form), baselines.get(form)))
        .map(form => ({key:form.dataset.draftKey, revision:form.dataset.revision, fence:scheduleFence(form), values:values(form)}));
      const editing = all('[data-form="member-rename"]:not([hidden])').map(form => form.dataset.draftKey);
      return {
        drafts:[...drafts, ...readOnlyDrafts.values()],
        disclosures:all('details[data-disclosure-key]').map(el => [el.dataset.disclosureKey, el.open]),
        openNames:new Set([...editing, ...readOnlyDrafts.keys()]),
        focus:rememberFocus()
      };
    }
    function disableControls() {
      for (const el of all('input,select,textarea,button,fieldset')) {
        if (el.dataset.action === 'refresh') continue;
        el.disabled = true;
      }
      root.setAttribute('aria-busy', 'true');
    }
    function feedback(scope, text, kind = 'error') {
      const host = findScope(scope) || findScope('member-' + context?.memberId);
      const region = host?.querySelector(':scope > [data-feedback]');
      if (!region) return;
      if (kind === 'error') region.classList?.remove('visually-hidden', 'invisible');
      region.textContent = text;
      region.dataset.kind = kind;
      region.hidden = false;
    }
    function renderActiveLink() {
      if (!activeLink) return;
      const member = all('[data-member]').find(el => el.dataset.member === String(activeLink.memberId));
      if (!member) return;
      const pending = findScope('session-' + activeLink.sessionId);
      // An uncertain or retired server session revokes the page-held URL and
      // callback. Never hide uncertainty behind a still-clickable check panel.
      if (!pending || pending.dataset.linkState !== 'pending' || member.dataset.linkAllowed !== 'true') {
        activeLink = null;
        return;
      }
      const panel = doc.createElement('section');
      panel.className = 'fn-state household-pending';
      panel.dataset.scope = 'active-link';
      panel.dataset.liveLink = 'true';
      const title = doc.createElement('h3');
      title.textContent = 'Continue connecting for ' + member.dataset.memberName;
      const instructions = doc.createElement('p');
      instructions.textContent = 'Select your bank and accounts in Plaid. The connection finishes here automatically when Plaid is done.';
      const anchor = doc.createElement('a');
      anchor.href = hostedLink(activeLink.url);
      anchor.target = '_blank'; anchor.rel = 'noopener noreferrer';
      anchor.className = 'btn btn-finn';
      anchor.dataset.focusKey = 'hosted-link';
      anchor.textContent = 'Open Plaid for ' + member.dataset.memberName;
      const check = doc.createElement('button');
      check.type = 'button'; check.className = 'btn btn-outline-secondary';
      check.dataset.action = 'finish'; check.dataset.sessionId = activeLink.sessionId;
      check.dataset.focusKey = 'active-link-check'; check.textContent = 'Check connection';
      check.disabled = root.dataset.networkAllowed !== 'true';
      if (root.dataset.networkAllowed !== 'true') anchor.removeAttribute('href');
      const region = doc.createElement('p');
      region.className = 'fn-feedback';
      region.dataset.feedback = ''; region.setAttribute('role','status'); region.hidden = true;
      panel.append(title,instructions,anchor,check,region);
      // The returned URL is held only in this browser page; server pending state
      // remains the recovery authority after reload. Avoid two check controls.
      pending.hidden = true;
      member.append(panel);
    }
    async function refresh() {
      const response = await win.fetch('/connections', {credentials:'same-origin', cache:'no-store'});
      if (!response.ok) throw new Error('Current connection state could not load.');
      const html = await response.text();
      const parsed = new win.DOMParser().parseFromString(html,'text/html');
      const next = parsed.querySelector('[data-household-onboarding]');
      if (!next) throw new Error('Current connection state could not load.');
      return next;
    }
    function publish(next) {
      // No scripts from the fetched page execute. Jinja escapes provider values;
      // all dynamic feedback/Hosted Link content below uses DOM textContent.
      const active = doc.activeElement;
      const focus = active && active !== doc.body && !root.contains(active)
        ? {external:true} : rememberFocus() || capture?.focus;
      root.replaceChildren(...next.childNodes);
      root.dataset.consentVersion = next.dataset.consentVersion;
      root.dataset.readOnly = next.dataset.readOnly;
      root.dataset.networkAllowed = next.dataset.networkAllowed;
      initialize();
      readOnlyDrafts.clear();
      for (const draft of retainedDrafts(capture?.drafts || [], outcome?.clearDraft)) {
        const form = all('form[data-draft-key]').find(el => el.dataset.draftKey === draft.key);
        if (!form) {
          // Read-only members no longer render a form. Keep the local draft
          // with its owner without restoring any write controls.
          const member = findScope(draft.key);
          if (member?.hasAttribute('data-member') && capture.openNames.has(draft.key)) {
            readOnlyDrafts.set(draft.key, draft);
            const note = doc.createElement('p');
            note.className = 'fn-feedback';
            note.textContent = 'Unsaved name: ' + draft.values.name;
            member.querySelector('.household-person').append(note);
          }
          continue;
        }
        if (draft.fence !== scheduleFence(form)) {
          feedback(draft.key, 'Schedule or access changed. Review the current settings.');
          continue;
        }
        // A draft must not silently acquire a newer revision after another tab
        // changed its binding. Preserve the original optimistic write fence.
        if (draft.revision !== undefined) form.dataset.revision = draft.revision;
        for (const el of fields(form)) {
          if (!(el.name in draft.values)) continue;
          if (el.type === 'checkbox') el.checked = draft.values[el.name];
          else el.value = draft.values[el.name];
        }
      }
      for (const [key, open] of capture?.disclosures || []) {
        const detail = all('details[data-disclosure-key]').find(el => el.dataset.disclosureKey === key);
        if (detail) detail.open = open;
      }
      if (outcome?.openDisclosure) {
        const detail = all('details[data-disclosure-key]').find(el => el.dataset.disclosureKey === outcome.openDisclosure);
        if (detail) detail.open = true;
      }
      renderActiveLink();
      for (const form of all('form[data-form]')) {
        const key = form.dataset.draftKey;
        if (form.dataset.form === 'member-rename' && capture?.openNames.has(key) && key !== outcome?.clearDraft) setNameOpen(form, true);
        updateForm(form);
      }
      if (outcome?.rename) {
        const member = findScope(outcome.clearDraft);
        // A corrected inactive member may no longer be listed.
        if (member && member.dataset.memberName !== outcome.rename) {
          outcome = {error:true, message:'The name changed again. Showing the current name.', focus:outcome.focus};
        }
      }
      if (outcome?.schedule) {
        const form = findScope(context.scope);
        const {revision, submitted} = outcome.schedule;
        if (!form || Number(form.dataset.revision) !== revision || !same(values(form), submitted)) {
          outcome = {error:true, message:messages.stale_schedule, focus:outcome.focus};
        }
      }
      if (context?.action === 'sync' && (outcome?.result === 'pending' || outcome?.attemptFailed)) {
        const attempt = findScope(context.scope)?.querySelector('[data-attempt]');
        if (attempt) {
          outcome.message = null;
          outcome.focus = {id:attempt.id};
        }
      }
      if (outcome?.message) feedback(outcome.scope || context?.scope, outcome.message, outcome.error ? 'error' : 'info');
      capture.focus = focus?.external ? focus : outcome?.focus || focus;
      csrf = null;
    }
    const owner = createOperationOwner({
      lock() {
        if (!capture) capture = snapshot();
        disableControls();
        const retry = root.querySelector('[data-action="refresh"]');
        if (retry) retry.disabled = true;
      },
      unlock(next) {
        change(root, () => {
          publish(next);
          root.removeAttribute('aria-busy');
          if (outcome?.uncertain) {
            const scope = findScope(context?.scope);
            for (const control of scope?.querySelectorAll('input,select,textarea,button') || []) control.disabled = true;
            const panel = root.querySelector('[data-refresh-panel]');
            panel.hidden = false;
            panel.querySelector('[data-refresh-message]').textContent = 'The result is not confirmed. Check current state before repeating this action.';
          }
          restoreFocus(capture?.focus);
          capture = null;
          root.dataset.lastOperation = 'settled';
        });
      },
      refresh,
      fail(error, readFailed) {
        if (readFailed) {
          change(root, () => {
            const panel = root.querySelector('[data-refresh-panel]');
            panel.hidden = false;
            panel.querySelector('[data-refresh-message]').textContent = 'Current state could not load. Changes are paused. Check current state before trying again.';
            const retry = panel.querySelector('button'); retry.disabled = false;
            root.removeAttribute('aria-busy');
            root.dataset.lastOperation = 'read-failed';
            if (context?.schedule) {
              const form = findScope(context.scope);
              form.querySelector('[data-schedule-state]').hidden = true;
              showUnsaved(form, false);
              form.querySelector('[data-feedback]').hidden = true;
              form.append(panel);
              panel.querySelector('[data-refresh-message]').textContent = 'Schedule unavailable. Check current state before making changes.';
              retry.focus();
            } else {
              feedback(context?.scope, 'The result is not confirmed. Check current state; do not repeat this action.');
              restoreFocus(capture?.focus);
            }
          });
        } else if (context?.schedule) {
          // Never replay or rebase a refused or unconfirmed schedule. The next
          // successful read shows the saved preference, not the submitted draft.
          outcome = {error:true, clearDraft:context.scope, focus:{id:context.scope + '-feedback'},
            result:error.uncertain ? 'uncertain' : 'refused',
            message:messages[error.code] || 'Save not confirmed. Review the current settings.'};
        } else {
          outcome = {message:error.message || 'The result is not confirmed. Check current state before trying again.', error:true, uncertain:error.uncertain === true,
            attemptFailed:['RATE_LIMIT_EXCEEDED','provider_request_failed','ITEM_LOGIN_REQUIRED','PRODUCT_NOT_READY'].includes(error.code)};
        }
      }
    });
    async function post(path, body) {
      // body is a plain immutable submission snapshot, never read from disabled
      // controls after fetching the CSRF token or awaiting another request.
      const serialized = JSON.stringify(body);
      if (!csrf) {
        const response = await win.fetch('/connections/data/overview', {credentials:'same-origin',cache:'no-store'});
        if (!response.ok) throw new Error('Connection settings could not load. Check current state.');
        const value = await response.json();
        if (typeof value.csrf !== 'string' || !value.csrf) throw new Error('Connection session could not load. Check current state.');
        csrf = value.csrf;
      }
      let response;
      try {
        response = await win.fetch('/connections/data/' + path, {
          method:'POST', headers:{'Content-Type':'application/json','X-Banking-CSRF':csrf},
          credentials:'same-origin', cache:'no-store', body:serialized
        });
      } catch (_) { throw uncertainError(); }
      let value;
      try { value = await response.json(); }
      catch (_) { throw uncertainError(); }
      if (!response.ok) {
        const message = messages[value.detail] || 'This change could not be confirmed. Check the values and current state.';
        const error = response.status >= 500 || String(value.detail).includes('uncertain') ? uncertainError(message) : new Error(message);
        error.code = value.detail;
        throw error;
      }
      return value;
    }
    function begin(el, operation, control = el) {
      if (owner.busy || owner.blocked || el.disabled || root.dataset.readOnly === 'true') return;
      context = {scope:el.closest('[data-scope]')?.dataset.scope, action:el.dataset.action, schedule:el.dataset.form === 'auto-sync',
        memberId:el.dataset.memberId || el.closest('[data-member]')?.dataset.member};
      outcome = null;
      root.dataset.lastOperation = 'pending';
      const motion = win.fnMotion?.begin(control, root);
      const region = findScope(context.scope)?.querySelector(':scope > [data-feedback]');
      if (region?.hidden) {
        region.classList?.add('visually-hidden');
        feedback(context.scope, 'Working…', 'info');
      } else {
        // Retain the old message's footprint, not its verdict, during retry.
        region?.classList?.add('invisible');
      }
      void owner.run(operation).then(() => {
        const result = owner.blocked || outcome?.uncertain ? 'uncertain' : outcome?.result || 'refused';
        const focus = outcome?.focus;
        const target = focus?.id ? doc.getElementById(focus.id) : all('[data-focus-key]').find(el => el.dataset.focusKey === focus?.key);
        motion?.finish(result, target || findScope(context.scope)?.querySelector(':scope > [data-feedback]'));
      });
    }
    // Returning from Plaid needs no click: check open sessions quietly on load,
    // when this tab becomes visible again, and every few seconds while one is open.
    // The server also completes sessions on its own; both share one exchange.
    let autoChecking = false;
    const TERMINAL_LINK_ERRORS = new Set(['link_session_expired', 'link_session_not_found',
      'connection_not_repairable', 'link_already_consumed']);
    function linkStatusMessage(status) {
      if (status === 'connected') return 'Bank connected.';
      if (status === 'exited') return 'Plaid closed before a bank was connected. Connect again when ready.';
      return 'This connection changed. Showing its current state.';
    }
    function openSessions() {
      const sessions = all('[data-link-state="pending"] [data-action="finish"]').map(button => ({
        id:button.dataset.sessionId, scope:button.closest('[data-member]')?.dataset.scope}));
      if (activeLink && !sessions.some(s => s.id === activeLink.sessionId)) {
        sessions.push({id:activeLink.sessionId, scope:'member-' + activeLink.memberId});
      }
      return sessions;
    }
    async function autoCheck() {
      if (autoChecking || owner.busy || owner.blocked || doc.hidden
          || root.dataset.readOnly === 'true' || root.dataset.networkAllowed !== 'true') return;
      const sessions = openSessions();
      if (!sessions.length) return;
      autoChecking = true;
      let settled = null;
      try {
        for (const session of sessions) {
          let result;
          try { result = await post('link/finish', {session_id:session.id}); }
          catch (error) {
            // A transient read or another browser's session: the server poller still
            // owns completion, so stay quiet. Uncertain or ended sessions re-read state.
            if (!error.uncertain && !TERMINAL_LINK_ERRORS.has(error.code)) continue;
            settled = {scope:session.scope, message:error.message, error:true};
            if (activeLink?.sessionId === session.id) activeLink = null;
            continue;
          }
          if (result.status === 'pending') continue;
          settled = {scope:session.scope, message:linkStatusMessage(result.status)};
          if (result.status === 'connected' && result.connection_id && !doc.activeElement?.form) {
            settled.focus = {key:'connection-' + result.connection_id + '-title', block:'start'};
          }
          if (activeLink?.sessionId === session.id) activeLink = null;
        }
      } finally { autoChecking = false; }
      if (settled && !owner.busy && !owner.blocked) {
        context = {scope:settled.scope};
        outcome = settled;
        void owner.retryRead();
      }
    }
    root.addEventListener('input', event => {
      const form = event.target.closest('form[data-form]');
      if (!form) return;
      if (form.dataset.form === 'auto-sync') form.querySelector('[data-feedback]').hidden = true;
      if (event.target.tagName === 'SELECT') change(form, () => updateForm(form));
      else updateForm(form);
    });
    root.addEventListener('change', event => {
      const form = event.target.closest('form[data-form]');
      if (form) updateForm(form);
    });
    root.addEventListener('keydown', event => {
      if (event.isComposing || event.keyCode === 229) return;
      const form = event.target.closest('form[data-form="member-rename"]');
      if (event.key === 'Escape' && form) {
        event.preventDefault();
        form.reset();
      } else if (event.key === 'Enter' && event.repeat && (form || event.target.matches('[data-action="edit-name"]'))) {
        event.preventDefault();
      }
    });
    root.addEventListener('reset', event => {
      const form = event.target.closest('form[data-form]');
      if (!form) return;
      event.preventDefault();
      if (owner.busy || owner.blocked || root.dataset.readOnly === 'true') return;
      const initial = baselines.get(form);
      if (form.dataset.baselineRevision !== undefined) form.dataset.revision = form.dataset.baselineRevision;
      for (const el of fields(form)) {
        if (el.type === 'checkbox') el.checked = initial[el.name]; else el.value = initial[el.name];
      }
      updateForm(form);
      if (form.dataset.form === 'member-rename') setNameOpen(form, false).focus();
      const detail = form.closest('details');
      if (detail) { change(detail, () => { detail.open = false; }); detail.querySelector('summary')?.focus(); }
      const region = form.closest('[data-scope]')?.querySelector('[data-feedback]');
      if (region) region.hidden = true;
    });
    root.addEventListener('submit', event => {
      const form = event.target.closest('form[data-form]');
      if (!form) return;
      event.preventDefault();
      if (owner.busy || owner.blocked || root.dataset.readOnly === 'true' || form.querySelector('[type="submit"]')?.disabled || !form.reportValidity()) return;
      const submitted = values(form);
      if (form.dataset.form === 'auto-sync') {
        const key = form.dataset.draftKey;
        let payload;
        try { payload = schedulePayload(form.dataset, submitted); }
        catch (error) { change(root, () => feedback(key, error.message)); return; }
        begin(form, async () => {
          const result = await post('auto-sync', payload);
          if (result?.status !== 'saved' || result.revision !== payload.expected_revision + 1) throw uncertainError();
          outcome = {result:'accepted', clearDraft:key, message:'Schedule saved.', focus:{id:key + '-feedback'},
            schedule:{revision:result.revision, submitted}};
        }, event.submitter || form.querySelector('[data-save]'));
        return;
      }
      let payload;
      try { payload = form.dataset.form === 'binding' ? bindingPayload(form.dataset, submitted) : {name:submitted.name}; }
      catch (error) { change(root, () => feedback(form.closest('[data-scope]').dataset.scope, error.message)); return; }
      const key = form.dataset.draftKey;
      const mode = form.dataset.form;
      const memberId = form.dataset.memberId;
      begin(form, async () => {
        const creating = mode === 'member-add';
        const result = await post(mode === 'binding' ? 'bind' : mode === 'member-rename' ? 'member/' + memberId : 'member', payload);
        const confirmed = mode === 'binding'
          ? result?.revision === payload.expected_revision + 1 && Number.isSafeInteger(result.account_id) && result.account_id > 0
            && (payload.account_id === null || result.account_id === payload.account_id)
          : Number.isSafeInteger(result?.member_id) && result.member_id > 0 && (creating || result.member_id === Number(memberId));
        if (!confirmed) throw uncertainError();
        outcome = {result:'accepted', clearDraft:key, message:mode === 'binding' ? 'Account saved.' : 'Name saved.'};
        if (creating) {
          context.memberId = result.member_id;
          outcome.focus = {id:'member-' + result.member_id + '-title'};
        } else if (mode === 'binding') {
          outcome.focus = {key:'edit-' + form.closest('[data-account-key]').dataset.accountKey};
        } else {
          outcome.rename = payload.name;
          outcome.focus = {id:'edit-' + key};
        }
      }, event.submitter || form.querySelector('[type=submit]'));
    });
    root.addEventListener('click', event => {
      const hosted = event.target.closest('a[data-focus-key="hosted-link"]');
      if (hosted && (owner.busy || owner.blocked)) { event.preventDefault(); return; }
      const button = event.target.closest('button[data-action]');
      if (!button || button.disabled) return;
      const action = button.dataset.action;
      if (action === 'cancel-consent') {
        if (owner.busy) return;
        const disclosure = button.closest('details');
        change(disclosure, () => { disclosure.open = false; });
        disclosure.querySelector('summary').focus();
        return;
      }
      if (action === 'refresh') {
        if (owner.busy) return;
        if (outcome?.uncertain) outcome = null;
        const motion = win.fnMotion?.begin(button, root);
        void owner.retryRead().then(() => motion?.finish(owner.blocked ? 'uncertain' : 'ready'));
        return;
      }
      if (owner.busy || owner.blocked || root.dataset.readOnly === 'true') return;
      if (action === 'edit-name') {
        const form = doc.getElementById(button.getAttribute('aria-controls'));
        setNameOpen(form, true);
        form.elements.name.focus();
        form.elements.name.select();
        return;
      }
      const memberId = Number(button.dataset.memberId);
      const connectionId = Number(button.dataset.connectionId);
      const sessionId = button.dataset.sessionId;
      const version = root.dataset.consentVersion;
      if (action === 'disconnect' && !win.confirm('Disconnect this bank for ' + button.closest('[data-member]').dataset.memberName + '? Retained bank evidence will remain.')) return;
      if (action === 'withdraw' && !win.confirm('Withdraw consent for ' + button.closest('[data-member]').dataset.memberName + '? Further bank requests will stop.')) return;
      begin(button, async () => {
        if (action === 'consent' || action === 'withdraw') {
          const result = await post('consent', {member_id:memberId, granted:action === 'consent', version});
          if (result?.status !== (action === 'consent' ? 'granted' : 'withdrawn')) throw uncertainError();
          outcome = {result:'accepted', message:action === 'consent' ? 'Consent saved. Connect a bank when ready.' : 'Consent withdrawn.',
            openDisclosure:action === 'consent' ? 'consent-' + memberId : null,
            focus:{key:action === 'consent' ? 'link-' + memberId : 'add-bank-' + memberId}};
        } else if (action === 'link' || action === 'repair') {
          const body = {member_id:memberId};
          if (action === 'repair') body.connection_id = connectionId;
          const result = await post('link/start', body);
          activeLink = {memberId, sessionId:result.session_id, url:hostedLink(result.hosted_link_url)};
          outcome = {result:'ready', focus:{key:'hosted-link'}};
        } else if (action === 'finish') {
          const result = await post('link/finish', {session_id:sessionId});
          if (result?.status === 'connected' && (!Number.isSafeInteger(result.connection_id) || result.connection_id <= 0)) throw uncertainError();
          if (result.status !== 'pending') {
            activeLink = null;
            outcome = {result:result.status === 'connected' ? 'accepted' : 'cancelled',
              scope:'member-' + context.memberId, message:linkStatusMessage(result.status),
              focus:result.status === 'connected' ? {key:'connection-' + result.connection_id + '-title', block:'start'} : {id:'member-' + context.memberId + '-title'}};
          } else outcome = {result:'pending', scope:activeLink?.sessionId === sessionId ? 'active-link' : context.scope,
            message:'Plaid has not finished yet. This page connects the bank as soon as it does.', focus:{key:button.dataset.focusKey}};
        } else if (['accounts','sync','disconnect'].includes(action)) {
          const result = await post(action, {connection_id:connectionId});
          const pending = action === 'sync' && result?.status === 'not_ready';
          if (!pending && result?.status !== {accounts:'accounts_loaded', sync:'synced', disconnect:'removed'}[action]) throw uncertainError();
          const syncMessage = pending
            ? 'Plaid isn’t ready yet. Nothing was staged. Try again later.' : 'Bank feed sync finished.';
          outcome = {result:pending ? 'pending' : 'accepted', message:action === 'accounts' ? 'Accounts loaded.' : action === 'sync' ? syncMessage : 'Bank disconnected.',
            focus:{key:action === 'disconnect' ? 'connection-' + connectionId + '-title' : button.dataset.focusKey}};
        }
      });
    });
    initialize();
    root.dataset.onboardingReady = 'true';
    if (typeof win.setInterval === 'function') {
      win.setInterval(() => { void autoCheck(); }, 4000);
      doc.addEventListener('visibilitychange', () => { if (!doc.hidden) void autoCheck(); });
      win.addEventListener('focus', () => { void autoCheck(); });
      win.setTimeout(() => { void autoCheck(); }, 0);
    }
    return owner;
  }
  const api = {hostedLink, bindingPayload, schedulePayload, createOperationOwner, uncertainError, retainedDrafts, mount};
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (global.document) {
    global.HouseholdOnboarding = api;
    mount(global.document.querySelector('[data-household-onboarding]'));
  }
}(typeof window === 'undefined' ? globalThis : window));
