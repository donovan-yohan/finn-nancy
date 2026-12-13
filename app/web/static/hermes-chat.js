/* Same-origin transport only. Sessions, credentials and model routing stay on
 * the server. Drafts live in this page; reconnect never replays a submission. */
(function () {
  'use strict';
  const shell = document.querySelector('.hermes-chat');
  if (!shell) return;
  const byId = id => document.getElementById(id);
  const form = byId('chat-form');
  const input = byId('chat-input');
  const list = byId('chat-list');
  const transcript = byId('chat-transcript');
  const send = byId('chat-send');
  const stop = byId('chat-stop');
  const status = byId('chat-status');
  const error = byId('chat-error');
  const uncertain = byId('chat-uncertain');
  const reconnect = byId('chat-reconnect');
  const requestList = byId('chat-requests');
  const empty = byId('chat-empty');
  const enabled = shell.dataset.chatEnabled === 'true';
  const retryDelays = [500, 1000, 2000, 4000, 8000];
  const uncertainDelivery = 'Delivery is uncertain. Your draft is kept; check the restored conversation before sending it again. Nothing is resent automatically.';
  const requests = new Map();
  let questionSequence = 0;
  let socket;
  let ready = false;
  let running = false;
  let stopping = false;
  let stopMotion;
  let reconnectMotion;
  let streamFrame;
  let streamText = '';
  let pinnedTop = 0;
  let pending = null;
  let turn = null;
  let retry = 0;
  let retryTimer;
  let connectTimer;
  let leaving = false;
  let threadInUse = false;

  function node(tag, className, text) {
    const element = document.createElement(tag);
    element.className = className || '';
    if (text !== undefined) element.textContent = text;
    return element;
  }

  function finishStop(outcome) {
    stopMotion?.finish(outcome);
    stopMotion = null;
  }

  function change(region, mutate) {
    return window.fnMotion ? window.fnMotion.change(region, mutate) : mutate();
  }

  // During animated growth the previous scroll position may be more than a
  // line behind the new bottom before the next resize notification. Keep
  // following only if the reader hasn't scrolled away from our last position.
  function nearBottom() {
    if (list.scrollTop === pinnedTop) return true;
    if (list.scrollHeight - list.scrollTop - list.clientHeight >= 80) return false;
    // While an earlier disclosure expands, a later one can still fit inside
    // the clip. Don't re-pin until every open disclosure's last row fits.
    const steps = transcript.querySelectorAll('.chat-steps[open] > :last-child');
    if (!steps.length) return true;
    const bottom = list.getBoundingClientRect().bottom;
    for (const step of steps) {
      if (step.getBoundingClientRect().bottom > bottom) return false;
    }
    return true;
  }

  function followBottom() {
    list.scrollTop = list.scrollHeight;
    pinnedTop = list.scrollTop;
  }

  list.addEventListener('scroll', () => {
    if (list.scrollTop !== pinnedTop) pinnedTop = null;
  });
  // Native summary activation (including Enter/Space) precedes the first
  // resize. Only incoming updates can start following again, not the first
  // few pixels of a disclosure animation still within the bottom threshold.
  transcript.addEventListener('click', event => {
    if (event.target.closest('.chat-steps > summary')) pinnedTop = null;
  });
  if (window.ResizeObserver) {
    new window.ResizeObserver(() => {
      if (list.scrollTop === pinnedTop) followBottom();
    }).observe(transcript);
  }

  function flushStream() {
    if (streamFrame != null) window.cancelAnimationFrame(streamFrame);
    streamFrame = null;
    if (!streamText) return;
    const following = nearBottom();
    const current = assistant();
    change(current.bubble, () => { current.body.textContent += streamText; });
    streamText = '';
    if (following) followBottom();
  }

  function notice(element, text) {
    if (element.hidden === !text && element.textContent === text) return;
    change(element.parentElement, () => {
      element.textContent = text;
      element.hidden = !text;
    });
  }

  function finishReconnect(outcome) {
    reconnectMotion?.finish(outcome);
    reconnectMotion = null;
    reconnect.disabled = false;
    const hidden = outcome === 'ready';
    if (hidden !== reconnect.hidden) {
      change(reconnect.parentElement, () => { reconnect.hidden = hidden; });
    }
  }

  function controls() {
    send.disabled = !ready || running || !!pending || !input.value.trim();
    stop.disabled = !ready || !running || stopping;
    input.disabled = !enabled;
    empty.hidden = transcript.children.length > 0;
    list.setAttribute('aria-busy', running ? 'true' : 'false');
    for (const request of requests.values()) {
      for (const control of request.card.querySelectorAll('button, input, textarea')) {
        control.disabled = !ready || !request.fresh || request.sent;
      }
    }
  }

  function message(role, text) {
    const article = node('article', 'chat-message ' + role);
    const bubble = node('div', 'chat-bubble');
    const body = node('div', 'chat-text', text || '');
    bubble.append(node('p', 'chat-speaker', role === 'user' ? 'You' : 'Namako'), body);
    article.append(bubble);
    transcript.append(article);
    return { article, bubble, body };
  }

  function assistant() {
    if (turn) return turn;
    turn = message('assistant', '');
    turn.progress = node('details', 'fn-disclosure chat-steps');
    turn.progress.hidden = true;
    turn.progress.append(node('summary', '', 'Progress'));
    turn.steps = new Map();
    turn.outcome = node('p', 'chat-outcome');
    turn.bubble.append(turn.progress, turn.outcome);
    return turn;
  }

  function interim(text) {
    const current = assistant();
    if (text) {
      current.progress.append(node('p', 'chat-text', text));
      current.progress.hidden = false;
    }
    current.body.textContent = '';
  }

  function step(event) {
    const current = assistant();
    let item = current.steps.get(event.id);
    if (!item) {
      const section = node('section', 'chat-step');
      item = { title: node('div', 'chat-step-title'), input: node('pre'), output: node('pre') };
      section.append(item.title, item.input, item.output);
      current.progress.append(section);
      current.progress.hidden = false;
      current.steps.set(event.id, item);
    }
    item.title.textContent = (event.tool || 'Tool') + (event.type === 'step_start' ? ' · Working…' : ' · Finished');
    const format = value => typeof value === 'string' ? value : JSON.stringify(value ?? {}, null, 2);
    if (event.type === 'step_start') item.input.textContent = format(event.input);
    else item.output.textContent = format(event.output);
  }

  function answerRequest(request, answer, control) {
    if (!request.fresh || request.sent) return;
    if (write({ type: 'answer', id: request.id, answer })) {
      request.sent = true;
      // Disabling the active button moves focus to the document before the reply.
      request.restoreFocus = request.card.contains(document.activeElement);
      request.motion = window.fnMotion?.begin(control, request.card);
      request.note.textContent = 'Sending answer…';
      controls();
    }
  }

  function questionField(question, initial) {
    const field = node('fieldset', 'chat-question');
    field.append(node('legend', '', question.question || 'Your answer'));
    const choices = Array.isArray(question.choices) ? question.choices : [];
    const name = 'chat-question-' + (++questionSequence);
    const options = [];
    for (const choice of choices) {
      const value = typeof choice === 'string' ? choice : String(choice.value ?? choice.label ?? choice.id ?? '');
      const label = node('label', 'fn-check');
      const option = node('input', 'form-check-input');
      option.type = question.multi_select ? 'checkbox' : 'radio';
      option.name = name;
      option.value = value;
      option.checked = typeof initial === 'string' && (question.multi_select ? initial.split(', ').includes(value) : initial === value);
      label.append(option, node('span', '', typeof choice === 'string' ? choice : choice.label || value));
      field.append(label);
      options.push(option);
    }
    const label = node('label', 'fn-field');
    label.append(node('span', '', choices.length ? 'Other answer (optional; replaces selected choices)' : 'Answer'));
    const text = node('textarea', 'form-control');
    text.rows = 2;
    if (typeof initial === 'string' && !options.some(option => option.checked)) text.value = initial;
    label.append(text);
    field.append(label);
    return { field, value: () => text.value.trim() || options.filter(option => option.checked).map(option => option.value).join(', ') };
  }

  function showRequest(event) {
    if (!event.id || !['approval', 'clarify'].includes(event.kind)) return;
    const previous = requests.get(event.id);
    // Replays re-enable this exact request, preserving any unsent answer draft.
    if (previous) {
      if (previous.fresh) return;
      previous.fresh = true;
      previous.sent = false;
      previous.restoreFocus = false;
      previous.note.textContent = 'Waiting for your answer.';
      return;
    }
    const params = event.params || {};
    const card = node('section', 'fn-section fn-stack chat-request');
    const heading = node('h2', '', event.kind === 'approval' ? 'Permission requested' : 'Namako has a question');
    const note = node('p', 'fn-muted', 'Waiting for your answer.');
    note.setAttribute('role', 'status');
    const request = { id: event.id, card, note, fresh: true, sent: false };
    card.append(heading);
    if (event.kind === 'approval') {
      card.append(node('p', 'chat-text', params.description || 'Review this command before allowing it to run.'), node('pre', 'chat-command', params.command || 'No command supplied.'));
      const actions = node('div', 'fn-actions');
      for (const choice of ['once', 'deny']) {
        // Never offer a persistent grant, including if an upstream adds one.
        if (choice === 'once' && (!params.command || !(params.choices || []).includes('once'))) continue;
        const button = node('button', 'btn btn-outline-secondary', choice === 'once' ? 'Allow once' : 'Deny');
        button.type = 'button';
        button.addEventListener('click', () => answerRequest(request, { choice }, button));
        actions.append(button);
      }
      card.append(actions);
    } else {
      const answerForm = node('form', 'fn-editor');
      const multiple = Array.isArray(params.questions) && params.questions.length > 0;
      const questions = multiple ? params.questions : [params];
      const fields = questions.map(question => {
        const entry = questionField(question, params.answers && params.answers[question.qid]);
        answerForm.append(entry.field);
        return { qid: question.qid, ...entry };
      });
      const button = node('button', 'btn btn-nancy', 'Send answer');
      button.type = 'submit';
      answerForm.append(button);
      answerForm.addEventListener('submit', function (submitEvent) {
        submitEvent.preventDefault();
        if (fields.some(field => !field.value())) {
          note.textContent = 'Please answer each question.';
          return;
        }
        const answer = multiple ? { answers: Object.fromEntries(fields.map(field => [field.qid, field.value()])) } : { answer: fields[0].value() };
        answerRequest(request, answer, button);
      });
      card.append(answerForm);
    }
    card.append(note);
    requests.set(event.id, request);
    change(requestList, () => requestList.append(card));
    status.textContent = 'Waiting for your answer.';
  }

  function cancelRequest(id) {
    const request = requests.get(id);
    if (!request) return;
    const hadFocus = request.card.contains(document.activeElement) ||
      (request.restoreFocus && document.activeElement === document.body);
    request.motion?.finish('cancelled');
    change(requestList, () => request.card.remove());
    requests.delete(id);
    if (hadFocus) input.focus();
    if (!requests.size) status.textContent = running ? 'Namako is working…' : 'Connected';
  }

  function receive(event) {
    if (!event || typeof event.type !== 'string') return;
    if (event.type === 'token') {
      if (!running) {
        running = true;
        controls();
      }
      streamText += event.text || '';
      if (!window.requestAnimationFrame) flushStream();
      else if (streamFrame == null) streamFrame = window.requestAnimationFrame(flushStream);
      return;
    }
    // Never allow queued text to cross an interim, completion or snapshot.
    flushStream();
    const following = nearBottom();
    switch (event.type) {
      case 'snapshot': {
        if (Array.isArray(event.open_request_ids)) {
          const open = new Set(event.open_request_ids);
          for (const id of requests.keys()) if (!open.has(id)) cancelRequest(id);
        }
        transcript.replaceChildren();
        const historyWindow = event.history_window;
        if (historyWindow) {
          const disclosure = node('p', 'chat-outcome', historyWindow.status === 'recent'
            ? `Showing chat messages from a recent saved-history window (up to ${historyWindow.limit} stored entries). Older history remains in Hermes; this is not the full conversation.`
            : 'Saved history is unavailable in this view. History has not been deleted from Hermes; reconnect to retry.');
          disclosure.setAttribute('role', 'status');
          transcript.append(disclosure);
        }
        turn = null;
        const history = Array.isArray(event.messages) ? event.messages : [];
        for (const item of history) {
          if (item.role === 'user' || item.role === 'assistant') message(item.role, item.content);
        }
        if (event.inflight) {
          const live = event.inflight;
          const last = history[history.length - 1];
          if (live.user && !(last && last.role === 'user' && last.content === live.user)) message('user', live.user);
          const current = assistant();
          if (live.display_kind === 'interim') interim(live.assistant);
          else current.body.textContent = live.assistant || '';
          if (live.error) current.outcome.textContent = live.error;
        }
        running = !!event.running;
        finishStop('cancelled');
        stopping = false;
        pending?.motion?.finish('uncertain');
        pending = null;
        ready = true;
        retry = 0;
        window.clearTimeout(connectTimer);
        finishReconnect('ready');
        notice(error, '');
        status.textContent = running ? 'Namako is working…' : 'Connected';
        break;
      }
      case 'accepted':
        if (pending && event.id === pending.id) {
          pending.motion?.finish('accepted');
          change(empty.hidden ? transcript : list.parentElement, () => {
            empty.hidden = true;
            message('user', pending.text);
            turn = null;
            assistant();
          });
          if (input.value === pending.draft) input.value = '';
          pending = null;
          running = true;
          notice(error, '');
          notice(uncertain, '');
          status.textContent = 'Namako is working…';
        }
        break;
      case 'interim':
        // Already-streamed text moves into progress; it is not appended twice.
        change(assistant().bubble, () => interim(event.text || (event.already_streamed && turn.body.textContent) || ''));
        break;
      case 'step_start':
      case 'step_end':
        change(assistant().bubble, () => step(event));
        break;
      case 'done': {
        if (!turn && !running) break;
        const current = assistant();
        change(current.bubble, () => {
          if (event.message || event.status === 'complete') current.body.textContent = event.message || '';
          current.outcome.textContent = event.status === 'complete' ? '' : event.status === 'interrupted' ? 'Interrupted.' : 'Response failed.';
        });
        finishStop('cancelled');
        running = false;
        stopping = false;
        status.textContent = event.status === 'complete' ? 'Connected' : current.outcome.textContent;
        turn = null;
        break;
      }
      case 'request':
        showRequest(event);
        break;
      case 'request_cancel':
        cancelRequest(event.id);
        break;
      case 'error':
        if (event.code === 'thread_in_use') {
          threadInUse = true;
          socket.close();
          break;
        }
        notice(error, event.message || 'Chat request failed.');
        if (event.terminal) {
          running = false;
          if (turn) turn.outcome.textContent = 'Response failed.';
          turn = null;
        }
        if (pending) {
          // An RPC failure is not proof of rejection. Keep this notice through
          // close and snapshot recovery, which cannot confirm a submission UUID.
          if (['gateway_request_failed', 'gateway_disconnected', 'uncertain_send'].includes(event.code)) {
            notice(uncertain, uncertainDelivery);
            pending.motion?.finish('uncertain');
          } else {
            pending.motion?.finish('refused');
          }
          pending = null; // The draft remains; no error automatically resends it.
        }
        finishStop('refused');
        for (const request of requests.values()) {
          request.motion?.finish('uncertain');
          request.motion = null;
        }
        stopping = false;
        status.textContent = running ? 'Namako is working…' : 'Request failed.';
        break;
      default:
        break;
    }
    controls();
    if (following) followBottom();
  }

  function write(frame) {
    if (!ready || !socket || socket.readyState !== 1) return false;
    try {
      socket.send(JSON.stringify(frame));
      return true;
    } catch (_) {
      notice(error, 'Connection lost. Your draft has not been cleared.');
      socket.close();
      return false;
    }
  }

  function submit(event) {
    event.preventDefault();
    const text = input.value.trim();
    if (!ready || running || pending || !text) return;
    if (!window.crypto || !window.crypto.randomUUID) {
      notice(error, 'Sending requires a secure browser connection. Open this page over HTTPS or localhost.');
      return;
    }
    const submission = { id: window.crypto.randomUUID(), text, draft: input.value };
    if (write({ type: 'submit', id: submission.id, message: text })) {
      submission.motion = window.fnMotion?.begin(send);
      pending = submission;
      status.textContent = 'Waiting for acceptance…';
      controls();
    }
  }

  function disconnected(event = {}) {
    window.clearTimeout(connectTimer);
    window.clearTimeout(retryTimer);
    if (event.code === 4409) threadInUse = true;
    ready = false;
    finishStop('uncertain');
    for (const request of requests.values()) {
      request.motion?.finish('uncertain');
      request.motion = null;
      request.fresh = false;
      request.note.textContent = 'Disconnected. Waiting for the server to confirm this request is still pending.';
    }
    if (pending) {
      pending.motion?.finish('uncertain');
      pending = null;
      notice(uncertain, uncertainDelivery);
    }
    controls();
    if (leaving) return;
    if (threadInUse) {
      notice(error, 'Another tab is using this conversation. Close the other tab, then reconnect, or start a new chat.');
      status.textContent = 'Conversation already open.';
      finishReconnect('refused');
      return;
    }
    if (retry < retryDelays.length) {
      status.textContent = 'Disconnected · Reconnecting…';
      retryTimer = window.setTimeout(connect, retryDelays[retry++]);
    } else {
      status.textContent = 'Disconnected. Reconnect when you are ready.';
      finishReconnect('refused');
    }
  }

  function connect() {
    ready = false;
    if (!reconnect.disabled) reconnect.hidden = true;
    status.textContent = 'Connecting…';
    controls();
    let connection;
    try {
      connection = new window.WebSocket((window.location.protocol === 'https:' ? 'wss://' : 'ws://') + window.location.host + '/chat/socket');
    } catch (_) {
      disconnected();
      return;
    }
    socket = connection;
    connectTimer = window.setTimeout(() => connection.close(), 15000);
    connection.onopen = () => { status.textContent = 'Restoring conversation…'; };
    connection.onmessage = function (event) {
      if (connection !== socket) return;
      try { receive(JSON.parse(event.data)); }
      catch (_) { notice(error, 'Could not read the chat update. Reconnect to restore the conversation.'); connection.close(); }
    };
    connection.onerror = () => connection.close();
    connection.onclose = event => { if (connection === socket) disconnected(event); };
  }

  form.addEventListener('submit', submit);
  input.addEventListener('input', controls);
  input.addEventListener('keydown', function (event) {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) submit(event);
  });
  stop.addEventListener('click', function () {
    if (running && !stopping && write({ type: 'stop' })) {
      stopMotion = window.fnMotion?.begin(stop);
      stopping = true;
      status.textContent = 'Stopping…';
      controls();
    }
  });
  reconnect.addEventListener('click', function () {
    reconnectMotion = window.fnMotion?.begin(reconnect);
    reconnect.disabled = true;
    window.clearTimeout(retryTimer);
    threadInUse = false;
    retry = 0;
    connect();
  });
  window.addEventListener('pagehide', function () {
    leaving = true;
    window.clearTimeout(retryTimer);
    window.clearTimeout(connectTimer);
    if (socket) socket.close();
  });
  window.addEventListener('pageshow', function (event) {
    if (event.persisted && enabled) {
      leaving = false;
      retry = 0;
      connect();
    }
  });
  input.value = shell.dataset.seedMessage || '';
  controls();
  if (enabled) connect();
})();
