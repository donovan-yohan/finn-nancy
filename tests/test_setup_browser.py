"""Real first visit and private handoff. No system clipboard or external agent."""
import pytest

from app.config import Settings, get_settings
from tests.test_budget_phone_browser import _browser
from tests.test_goal_preview_browser import _server


def open_disclosure(tab, summary):
    tab.click(summary)
    tab.until(f'({summary}).parentElement.open')
    # The native toggle runs before the first painted expansion frame.
    tab.evaluate("""new Promise(requestAnimationFrame).then(() => Promise.allSettled(
      document.getAnimations().filter(a => a.id === 'fn-presence').map(a => a.finished)
    )).then(() => true)""")


@pytest.mark.parametrize('width,height', [(390, 844), (1440, 1000)])
def test_household_switches_from_agent_to_manual(empty_db, tmp_path, monkeypatch, width, height):
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('DB_PATH', empty_db)
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    monkeypatch.setenv('READ_ONLY', 'false')
    monkeypatch.delenv('API_TOKEN', raising=False)
    monkeypatch.delenv('API_CLIENT_TOKEN_DIGESTS', raising=False)
    get_settings.cache_clear()
    try:
        with _server() as url, _browser(tmp_path) as tab:
            tab.call('Emulation.setDeviceMetricsOverride', width=width, height=height,
                     deviceScaleFactor=1, mobile=width < 500)
            tab.call('Emulation.setFocusEmulationEnabled', enabled=True)
            tab.call('Page.enable')
            tab.call('Page.addScriptToEvaluateOnNewDocument', source="""
                addEventListener('pageshow', e => {
                  if (e.persisted) sessionStorage.setItem(location.pathname + location.search, 'restored');
                });
                Object.defineProperty(navigator, 'clipboard', {value: {writeText: text => {
                  window.sent = text;
                  return new Promise((resolve, reject) => { window.answer = {resolve, reject}; });
                }}});
            """)
            tab.call('Page.navigate', url=url + '/?month=2026-06')
            tab.until('document.readyState === "complete" && !!document.querySelector("#home-setup")')
            tab.sample(f'setup-home-{width}')
            tab.click('document.querySelector(\'main a[href*="mode=agent"]\')')
            tab.until('document.querySelector("#copy-instructions")?.disabled === false')
            assert tab.evaluate('document.documentElement.scrollWidth <= innerWidth')
            tab.sample(f'setup-agent-{width}')
            tab.evaluate("""window.geometry = () => {
              const rect = document.querySelector('#copy-instructions').getBoundingClientRect();
              return [rect.x, rect.y + scrollY, rect.width, rect.height,
                      document.querySelector('#status-title').getBoundingClientRect().top + scrollY];
            }""")
            start = tab.evaluate('geometry()')
            for reply, message in [('reject', 'manually'), ('resolve', 'Copied')]:
                tab.click('document.querySelector("#copy-instructions")')
                tab.until('!!window.answer')
                assert tab.evaluate('document.querySelector("#copy-instructions").dataset.fnMotion') == 'pending'
                assert tab.evaluate('!document.querySelector("#copy-result").innerText.includes("Copied")')
                assert tab.evaluate('geometry()') == start
                assert '/api/setup?month=2026-06' in tab.evaluate('sent')
                assert tab.evaluate('sent === document.querySelector("textarea").value')
                tab.evaluate(f'answer.{reply}(); window.answer = null')
                tab.until(f'document.querySelector("#copy-result").innerText.includes("{message}")')
                if reply == 'reject':
                    assert tab.evaluate('document.activeElement.selectionEnd === sent.length')
                    assert tab.evaluate('!document.querySelector("[data-fn-motion]")')
                else:
                    assert tab.evaluate('document.querySelector("#copy-instructions").dataset.fnMotion') == 'accepted'
                assert tab.evaluate('geometry()') == start
            tab.click('document.querySelector(\'main a[href*="mode=manual"]\')')
            tab.until('location.search.includes("mode=manual") && !!document.querySelector("#status-title")')
            assert tab.evaluate('location.search.includes("month=2026-06")')
            tab.sample(f'setup-manual-{width}')
            if width >= 1000:
                assert tab.evaluate('''(() => {
                  const controls = document.querySelectorAll('form[action="/setup"] label, #setup-month, form[action="/setup"] button');
                  const midpoints = [...controls].map(el => {const r = el.getBoundingClientRect(); return r.y + r.height / 2;});
                  return midpoints.length === 3 && Math.max(...midpoints) - Math.min(...midpoints) < 2;
                })()''')
            history = tab.call('Page.getNavigationHistory')
            prior = history['entries'][history['currentIndex'] - 2:history['currentIndex'] + 1]
            tab.click('document.querySelector(\'main a[href^="/manage"][href$="#accounts"]\')')
            tab.until('!!document.querySelector("#new-account-name")')
            open_disclosure(tab, 'document.querySelector("#new-account-name").closest("details").querySelector("summary")')
            tab.click('document.querySelector("#new-account-name")')
            tab.call('Input.insertText', text='Corner wallet')
            tab.evaluate('document.querySelector("#new-account-kind").value = "cash"')
            tab.click('document.querySelector(\'form[action="/manage/accounts"] button[type="submit"]\')')
            tab.until('document.querySelector("#accounts")?.innerText.includes("Corner wallet")')
            # Restore the original Setup entry before later pages can evict it.
            saved = tab.call('Page.getNavigationHistory')
            tab.call('Page.navigateToHistoryEntry', entryId=prior[-1]['id'])
            tab.until('location.pathname === "/setup" && document.querySelector("main")?.innerText.includes("1 active account")')
            assert tab.evaluate('sessionStorage.getItem(location.pathname + location.search)') == 'restored'
            assert tab.evaluate('document.querySelector("#setup-month").value') == '2026-06'
            tab.call('Page.navigateToHistoryEntry', entryId=saved['entries'][saved['currentIndex']]['id'])
            tab.until('document.querySelector("#accounts")?.innerText.includes("Corner wallet")')
            tab.click('document.querySelector(\'#accounts a[href^="/setup?"]\')')
            tab.until('document.querySelector("#setup-month")?.value === "2026-06"')
            assert tab.evaluate('document.querySelector("main").innerText.includes("1 active account")')
            assert tab.evaluate('document.querySelector("main").innerText.includes("Statements · 2026-06")')
            tab.click('document.querySelector(\'main a[href^="/close?"]\')')
            tab.until('location.hash === "#statement-matrix" && !!document.querySelector("#statement-matrix")')
            matrix = tab.evaluate('document.querySelector("#statement-matrix").innerText')
            assert 'Corner wallet' in matrix and 'Set statement requirements' in matrix
            assert 'Requirements not yet saved' in matrix and 'No statement required' in matrix
            assert 'complete' not in matrix and 'No action needed' not in matrix

            # Older entries may be restored from memory or read from the server.
            for entry in reversed(prior[:-1]):
                tab.call('Page.navigateToHistoryEntry', entryId=entry['id'])
                tab.until(f'location.href === {entry["url"]!r} && document.readyState === "complete"')
                if '/setup?' in entry['url']:
                    tab.until('document.querySelector("main")?.innerText.includes("1 active account")')
                    assert tab.evaluate('document.querySelector("#setup-month").value') == '2026-06'
                else:
                    tab.until('!!document.querySelector("#spending") && !document.querySelector("#home-setup")')
            tab.until('location.pathname === "/" && !!document.querySelector("#spending")')
            assert tab.evaluate('!document.querySelector("#home-setup")')
            open_disclosure(tab, 'document.querySelector(".fn-more > summary")')
            tab.click('document.querySelector(\'.fn-more a[href^="/setup"]\')')
            tab.until('location.pathname === "/setup"')
            tab.until('document.querySelector("main")?.innerText.includes("1 active account")')
            tab.sample(f'setup-return-{width}')
    finally:
        get_settings.cache_clear()
