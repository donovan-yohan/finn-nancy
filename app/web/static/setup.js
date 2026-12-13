(() => {
  // History can restore the original checklist without asking the server,
  // even with no-store. Only the read-only Setup and Home GETs load this script.
  window.addEventListener('pageshow', event => {
    if (event.persisted) location.reload();
  });
  const button = document.getElementById('copy-instructions');
  if (!button) return;
  const instructions = document.getElementById('agent-instructions');
  const result = document.getElementById('copy-result');
  function show(kind) {
    for (const message of result.children) {
      message.setAttribute('aria-hidden', String(message.dataset.kind !== kind));
    }
  }
  button.disabled = false;
  button.addEventListener('click', async () => {
    if (button.getAttribute('aria-disabled') === 'true') return;
    button.setAttribute('aria-disabled', 'true');
    show('hint');
    const feedback = window.fnMotion?.begin(button);
    let copied = false;
    try {
      await navigator.clipboard.writeText(instructions.value);
      copied = true;
    } catch {
      instructions.focus();
      instructions.select();
    }
    button.removeAttribute('aria-disabled');
    show(copied ? 'success' : 'error');
    feedback?.finish(copied ? 'accepted' : 'refused');
  });
})();
