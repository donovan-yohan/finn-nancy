(() => {
  const cards = document.getElementById('cardholders');
  const registration = cards.querySelector('form.fn-editor');
  const links = new Map([...cards.querySelectorAll('tbody a')].map(a => [a, a.href]));

  // A rejected POST renders Manage directly. Reload must not replay that write.
  if (cards.querySelector('[role=alert]')) {
    history.replaceState(history.state, '', '/manage?section=cardholders');
  }

  function bindEditor(form, checkURL) {
    const input = form.elements.display_name;
    const save = form.querySelector('button[type=submit]');
    const back = form.querySelector('a');
    const cancelURL = back.href;

    // A second click or repeated Enter can land on the newly opened editor.
    save.disabled = true;
    input.addEventListener('input', () => { save.disabled = false; }, { once: true });

    // Foundation marks the submitter only once navigation is admitted and
    // clears it on cancellation or history restore. Don't accept lost edits.
    new MutationObserver(() => {
      input.readOnly = save.getAttribute('aria-busy') === 'true';
      // Without navigation abort events, Stop leaves the outcome unknown.
      // Use the native editor GET to read it back, not a fragment-only jump.
      if (!window.navigation) {
        back.textContent = input.readOnly ? 'Check name' : 'Cancel';
        back.href = input.readOnly ? checkURL : cancelURL;
      }
    }).observe(save, {attributes:true, attributeFilter:['aria-busy']});
    form.addEventListener('keydown', event => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === 'Enter' && event.repeat) event.preventDefault();
      if (event.key === 'Escape' && !input.readOnly) {
        event.preventDefault();
        back.click();
      }
    });
    form.addEventListener('submit', event => {
      if (save.disabled || save.getAttribute('aria-busy') === 'true') return event.preventDefault();
      if (registration && [...new FormData(registration).values()].some(Boolean) &&
          !window.confirm('Save this name and discard the unfinished card registration?')) {
        event.preventDefault();
      }
    });
    return {input, back};
  }

  const selected = cards.querySelector('form.manage-cardholder');
  if (selected) bindEditor(selected, location.pathname + location.search);
  if (!('inert' in HTMLElement.prototype)) return;

  function plainClick(event) {
    return !event.defaultPrevented && event.button === 0 && !event.metaKey &&
      !event.ctrlKey && !event.altKey && !event.shiftKey;
  }

  for (const link of cards.querySelectorAll('.manage-name-link')) {
    link.addEventListener('click', event => {
      if (!link.hasAttribute('href') || !plainClick(event)) return;
      const form = link.nextElementSibling.content.querySelector('form').cloneNode(true);
      const {input, back} = bindEditor(form, links.get(link));
      event.preventDefault();

      // Only one draft can survive a full-page form submission.
      for (const other of links.keys()) other.removeAttribute('href');
      if (registration) registration.inert = true;
      form.querySelector('label').classList.add('visually-hidden');
      link.replaceWith(form);
      input.focus();
      input.select();
      back.addEventListener('click', event => {
        if (!plainClick(event) || (!window.navigation && input.readOnly)) return;
        event.preventDefault();
        if (form.querySelector('[aria-busy=true]')) return;
        form.replaceWith(link);
        for (const [other, href] of links) other.href = href;
        if (registration) registration.inert = false;
        link.focus();
      });
    });
  }
})();
