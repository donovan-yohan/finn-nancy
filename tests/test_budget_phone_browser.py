"""Exercise the actual Budget editor with an isolated generated household and Chromium."""
from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from websockets.sync.client import connect

from tools.sandbox.runner import launch_sandbox


@contextmanager
def _browser(tmp_path):
    chrome = os.environ.get('CHROMIUM_BIN') or shutil.which('chromium') or shutil.which('google-chrome')
    if not chrome:
        chrome = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
    if not Path(chrome).is_file():
        pytest.skip('Chromium required for generated Budget browser acceptance')
    profile = tmp_path / 'chrome'
    environment = {'PATH': os.defpath, 'TMPDIR': str(tmp_path)}
    for variable in ('XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME'):
        home = tmp_path / variable
        home.mkdir(mode=0o700)
        environment[variable] = str(home)
    if sys.platform != 'darwin':
        environment['HOME'] = str(tmp_path)
    process = subprocess.Popen([
        chrome, '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
        '--disable-background-networking', '--no-proxy-server',
        '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1', '--remote-debugging-port=0',
        f'--user-data-dir={profile}', 'about:blank',
    ], env=environment, cwd=tmp_path, start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = profile / 'DevToolsActivePort'
        for _ in range(200):
            assert process.poll() is None, 'Chromium exited before becoming ready'
            if port_file.exists() and port_file.stat().st_size:
                break
            time.sleep(.05)
        port = port_file.read_text().splitlines()[0]
        with httpx.Client(trust_env=False, timeout=5) as http:
            targets = http.get(f'http://127.0.0.1:{port}/json/list').raise_for_status().json()
        with connect(next(t['webSocketDebuggerUrl'] for t in targets if t['type'] == 'page'),
                     proxy=None, open_timeout=5, max_size=8 * 1024 * 1024) as socket:
            yield _Tab(socket)
    finally:
        _stop_browser(process)
        if profile.exists():
            shutil.rmtree(profile)


def _stop_browser(process):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if process.poll() is not None:
            break
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            continue
        break
    assert process.poll() is not None, 'Owned Chromium did not exit'


def test_browser_stops_signalling_after_chrome_exits(tmp_path):
    with _browser(tmp_path) as tab:
        assert tab.call('Browser.getVersion')['product']
    assert not (tmp_path / 'chrome').exists()


@pytest.mark.parametrize('outcome', ['exited', 'graceful', 'late', 'stuck'])
def test_browser_escalates_only_for_a_live_leader(monkeypatch, outcome):
    signals = []

    class Browser:
        pid = 42
        returncode = 0 if outcome == 'exited' else None

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            assert timeout == 5
            if len(signals) == 1 and outcome in ('late', 'stuck'):
                if outcome == 'late':
                    self.returncode = 0
                raise subprocess.TimeoutExpired('chrome', timeout)
            self.returncode = 0

    browser = Browser()

    def signal_group(pid, sig):
        assert pid == browser.pid and browser.returncode is None
        signals.append(sig)

    monkeypatch.setattr(os, 'killpg', signal_group)
    _stop_browser(browser)
    expected = [] if outcome == 'exited' else [signal.SIGTERM]
    if outcome == 'stuck':
        expected.append(signal.SIGKILL)
    assert signals == expected and browser.returncode == 0


class _Tab:
    def __init__(self, socket):
        self.socket = socket
        self.ordinal = 0
        self.events = []

    def call(self, method, **params):
        self.ordinal += 1
        self.socket.send(json.dumps(dict(id=self.ordinal, method=method, params=params)))
        deadline = time.monotonic() + 10
        while True:
            result = json.loads(self.socket.recv(timeout=max(0, deadline - time.monotonic())))
            if result.get('id') == self.ordinal:
                assert 'error' not in result, result
                return result['result']
            self.events.append(result)

    def evaluate(self, expression):
        result = self.call('Runtime.evaluate', expression=expression, returnByValue=True, awaitPromise=True)
        assert 'exceptionDetails' not in result, result
        return result['result'].get('value')

    def until(self, expression):
        for _ in range(150):
            if self.evaluate(expression):
                return
            time.sleep(.05)
        state = self.evaluate('({url: location.href, text: document.body?.innerText.slice(0, 200)})')
        pytest.fail(f'Browser did not reach {expression}: {state}')

    def key(self, key, code, number, *, shift=False):
        for kind in ('keyDown' if key == 'Enter' else 'rawKeyDown', 'keyUp'):
            text = {'text': '\r', 'unmodifiedText': '\r'} if key == 'Enter' and kind == 'keyDown' else {}
            self.call('Input.dispatchKeyEvent', type=kind, key=key, code=code,
                      windowsVirtualKeyCode=number, modifiers=8 if shift else 0, **text)

    def click(self, expr, *, center=False):
        self.until(f'document.readyState === "complete" && !!({expr})')
        # Drive sampling from CDP. Pages tested with scripts disabled do not
        # deliver requestAnimationFrame, even for a DevTools evaluation.
        self.evaluate(f"""(() => {{
            const locate = () => ({expr}), element = locate();
            window.sampleClickTarget = position => {{
                if (!element.isConnected || locate() !== element) throw Error('Action replaced');
                const rect = element.getBoundingClientRect();
                if (position && ({json.dumps(center)} || rect.top < 0 || rect.bottom > innerHeight))
                    element.scrollIntoView({{block:'center', behavior:'instant'}});
                const x = rect.x + rect.width/2, y = rect.y + rect.height/2;
                const hit = rect.width && rect.height && !element.matches(':disabled') &&
                    element.contains(document.elementFromPoint(x, y));
                return [x, y, rect.width, rect.height, hit];
            }};
        }})()""")
        deadline = time.monotonic() + 2

        def stable(require_hit):
            previous = None
            while time.monotonic() < deadline:
                sample = self.evaluate('sampleClickTarget(false)')
                if sample == previous and (not require_hit or sample[-1]):
                    return sample[:2]
                previous = sample
                time.sleep(.05)
            pytest.fail(f'Action is moving or obscured: {expr} {previous}')

        # A native fragment scroll can start after load. Wait for it before
        # positioning, then verify the same node owns its center before pressing.
        try:
            if self.evaluate('!!location.hash'):
                stable(False)
            self.evaluate('sampleClickTarget(true)')
            x, y = stable(True)
        finally:
            self.evaluate('delete window.sampleClickTarget')
        for event in ('mousePressed', 'mouseReleased'):
            self.call('Input.dispatchMouseEvent', type=event, x=x, y=y, button='left', clickCount=1)

    def sample(self, name):
        if destination := os.environ.get('BUDGET_BROWSER_EVIDENCE_DIR'):
            path = Path(destination)
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            frame = self.call('Page.captureScreenshot', format='png', captureBeyondViewport=False)
            (path / f'{name}.png').write_bytes(base64.b64decode(frame['data']))


_ROW_STATE = '''id => {
    const row = document.getElementById(`category-${id}`);
    const [category, owner, target, actual, leisure, action] = row.cells;
    const fields = [owner.querySelector('select'), target.querySelector('input'),
        leisure.querySelector('input'), action.querySelector('button')];
    const amount = actual.querySelector('.nancy-budget-amount') || actual;
    const textRange = node => {
        const range = document.createRange();
        range.selectNodeContents(node);
        return range;
    };
    const root = document.documentElement;
    const visible = r => r.width > 0 && r.height > 0 && r.left >= 0 && r.right <= root.clientWidth
        && r.top >= 0 && r.bottom <= root.clientHeight;
    const fits = (r, box) => r.left >= box.left && r.right <= box.right;
    const save = fields[3], saveText = textRange(save).getBoundingClientRect();
    const targetLabel = fields[1].labels[0];
    const amountRects = [...textRange(amount).getClientRects()].filter(r => r.width > 0);
    const rects = [textRange(category).getBoundingClientRect(), fields[1].getBoundingClientRect(),
        save.getBoundingClientRect(), ...amountRects];
    const region = row.closest('.fn-table-wrap');
    const mid = r => r.y + r.height / 2;
    const center = mid(row.getBoundingClientRect());
    return {
        centered: [...rects, fields[0].getBoundingClientRect(), fields[2].getBoundingClientRect()]
            .every(r => Math.abs(mid(r) - center) < 2),
        identity: category.textContent.trim(), target: fields[1].value,
        actual: amount.textContent.trim(),
        owner: fields[0].value, leisure: fields[2].checked,
        form: fields.map(control => control.form?.id),
        viewport: [root.scrollWidth, root.clientWidth, scrollX],
        region: [region.scrollWidth, region.clientWidth, region.scrollLeft],
        visible: rects.every(visible), saveHit: save.contains(document.elementFromPoint(
            rects[2].x + rects[2].width / 2, rects[2].y + rects[2].height / 2)),
        saveOneLine: saveText.height <= parseFloat(getComputedStyle(save).lineHeight),
        actualOneLine: new Set(amountRects.map(r => r.top)).size === 1,
        amountFits: amountRects.every(r => fits(r, actual.getBoundingClientRect())),
        controlsFit: fields.every(el => fits(el.getBoundingClientRect(), el.closest('td').getBoundingClientRect()))
            && fits(saveText, save.getBoundingClientRect()),
        targetFits: fields[1].scrollWidth <= fields[1].clientWidth
            && fields[1].getBoundingClientRect().right <= target.getBoundingClientRect().right,
        targetLabelVisible: targetLabel.getBoundingClientRect().width > 1,
        touch: [fields[0], fields[1], fields[2].labels[0], save].map(n => {
            const r = n.getBoundingClientRect(); return Math.min(r.width, r.height);
        }),
        cellLefts: [...row.cells].map(cell => cell.getBoundingClientRect().left),
        cellTops: [...row.cells].map(cell => cell.getBoundingClientRect().top),
    };
}'''


def test_budget_phone_identity_and_native_save(tmp_path):
    with launch_sandbox('household-v1') as run, _browser(tmp_path) as tab:
        ids = run.fixture.ids.categories
        groceries, home = ids['Groceries'], ids['Home and utilities']
        tab.call('Page.enable')
        tab.call('Runtime.enable')
        tab.call('Network.enable')
        tab.call('Network.setBypassServiceWorker', bypass=True)
        tab.call('Network.setCacheDisabled', cacheDisabled=True)

        def row(category_id):
            return tab.evaluate(f'({_ROW_STATE})({category_id})')

        def visit(width, theme, scrollbar='native'):
            # Mobile emulation uses overlay scrollbars even on a classic-scrollbar host.
            phone = scrollbar == 'overlay' or (scrollbar == 'native' and width < 848)
            tab.call('Emulation.setDeviceMetricsOverride', width=width, height=844 if width < 848 else 1000,
                     deviceScaleFactor=1, mobile=phone)
            tab.call('Emulation.setTouchEmulationEnabled', enabled=phone)
            tab.call('Emulation.setEmulatedMedia', features=[
                {'name': 'prefers-color-scheme', 'value': theme},
                {'name': 'prefers-reduced-motion', 'value': 'reduce'},
            ])
            tab.call('Page.navigate', url=f'{run.origin}/insights?month={run.fixture.month}')
            tab.until("location.pathname === '/insights' && document.readyState === 'complete'")
            tab.evaluate('''[...document.querySelectorAll('a[href^="/categories?month="]')]
                .find(link => link.textContent.trim() === 'Edit usual budget').click()''')
            tab.until("location.pathname === '/categories' && document.readyState === 'complete'")
            assert tab.evaluate('document.documentElement.dataset.bsTheme') == theme
            if scrollbar == 'classic':
                # Style only the native vertical scrollbar, never the Budget layout.
                tab.evaluate('''(() => {
                    const sheet = new CSSStyleSheet();
                    sheet.replaceSync('html::-webkit-scrollbar { width: 15px; }');
                    document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
                })()''')
                tab.until('innerWidth - document.documentElement.clientWidth === 15')

        cases = [(width, 'native') for width in (390, 320, 768, 847, 848, 849, 1440)]
        cases += [(width, scrollbar) for width in (847, 848, 849) for scrollbar in ('classic', 'overlay')]
        for width, scrollbar in cases:
            for theme in ('light', 'dark'):
                visit(width, theme, scrollbar)
                sample = f'{width}-{theme}' if scrollbar == 'native' else f'{width}-{theme}-{scrollbar}'
                tab.sample(f'{sample}-entry')
                if width < 848:
                    # Follow the same native fragment used by evidence links, not a second UI.
                    tab.evaluate(f"location.hash = 'category-{home}'")
                tab.sample(sample)
                edited, neighbor = row(home), row(groceries)
                assert (edited['identity'], edited['actual'], edited['target']) == (
                    'Home and utilities', '$1,937.45', '2000.00')
                assert (neighbor['identity'], neighbor['actual'], neighbor['target']) == (
                    'Groceries', '$192.17', '650.00')
                assert tab.evaluate(f"document.getElementById('category-{groceries}').nextElementSibling.id") == f'category-{home}'
                # The media query uses the requested viewport; the scrollport excludes a classic gutter.
                assert tab.evaluate("[innerWidth, matchMedia('(width >= 53rem)').matches]") == [width, width >= 848]
                scroll_width, client_width, scroll_x = edited['viewport']
                assert 0 < client_width <= width and scroll_width == client_width and scroll_x == 0, edited
                if scrollbar != 'native':
                    assert width - client_width == (15 if scrollbar == 'classic' else 0), (width, scrollbar, edited)
                assert edited['region'][0] == edited['region'][1] and edited['region'][2] == 0, edited
                assert edited['visible'] and edited['saveHit'] and edited['saveOneLine'], edited
                assert edited['form'] == [f'budget-{home}'] * 4, edited
                assert min(edited['touch']) >= 48, edited
                assert edited['actualOneLine'], (width, theme, edited['actual'])
                assert edited['amountFits'] and edited['controlsFit'], (width, scrollbar, edited)
                assert edited['targetFits'], (width, theme, edited['target'])
                if width < 848:
                    assert edited['targetLabelVisible'], edited
                else:
                    assert edited['centered'] and neighbor['centered'], (width, theme, edited, neighbor)
                    assert edited['cellLefts'] == neighbor['cellLefts'], edited
                    assert len(set(edited['cellLefts'])) == 6 and len(set(edited['cellTops'])) == 1, edited

        for theme in ('dark', 'light'):
            visit(390, theme)
            named = {(n['role']['value'], n.get('name', {}).get('value'))
                     for n in tab.call('Accessibility.getFullAXTree')['nodes'] if not n['ignored']}
            assert {('table', 'Monthly category budgets'), ('rowheader', 'Home and utilities'),
                    ('columnheader', 'Actual (CAD)'), ('textbox', 'Usual (CAD) for Home and utilities'),
                    ('combobox', 'Owner for Home and utilities'), ('checkbox', 'Leisure for Home and utilities'),
                    ('button', 'Save budget for Home and utilities')} <= named
            tab.evaluate(f"document.getElementById('owner-{home}').focus()")
            for expected in (f'target-{home}', f'leisure-{home}', f'budget-{home}'):
                tab.key('Tab', 'Tab', 9)
                focus = tab.evaluate('''(() => {
                    const el = document.activeElement, style = getComputedStyle(el);
                    return [el.id || el.form?.id, el.matches(':focus-visible'), style.outlineWidth, style.outlineStyle];
                })()''')
                assert focus == [expected, True, '3px', 'solid'], focus

        # Enter an exact amount with the keyboard. The adjacent row stays untouched.
        tab.key('Tab', 'Tab', 9, shift=True)
        tab.key('Tab', 'Tab', 9, shift=True)
        tab.evaluate('document.activeElement.select()')
        tab.call('Input.insertText', text='2042.09')
        assert row(home)['target'] == '2042.09'
        tab.key('Tab', 'Tab', 9)
        tab.key('Tab', 'Tab', 9)
        tab.sample('390-light-keyboard-edit')
        tab.key('Enter', 'Enter', 13)
        tab.until(f"document.readyState === 'complete' && document.getElementById('target-{home}')?.defaultValue === '2042.09'")
        tab.call('Page.reload', ignoreCache=True)
        tab.until(f"document.readyState === 'complete' && document.getElementById('target-{home}')?.defaultValue === '2042.09'")
        for category_id, target, actual in ((home, '2042.09', '$1,937.45'), (groceries, '650.00', '$192.17')):
            refreshed = row(category_id)
            assert (refreshed['target'], refreshed['actual'], refreshed['owner'], refreshed['leisure']) == (
                target, actual, 'shared', False), refreshed
        requests = [e['params'] for e in tab.events if e.get('method') == 'Network.requestWillBeSent']
        foreign = [r['request']['url'] for r in requests
                   if r['request']['url'].startswith(('http:', 'https:'))
                   and not r['request']['url'].startswith(f'{run.origin}/')]
        assert not foreign, foreign
        save_url = f'{run.origin}/categories/{home}/budget?month={run.fixture.month}'
        assert [r['request']['url'] for r in requests if r['request']['method'] == 'POST'] == [save_url]
        assert [r['redirectResponse']['status'] for r in requests
                if r.get('redirectResponse', {}).get('url') == save_url] == [303]
        assert not [e for e in tab.events if e.get('method') == 'Runtime.exceptionThrown']
        tab.evaluate(f"location.hash = 'category-{groceries}'")
        tab.sample('390-light-after-reload')
    assert run.cleanup['process_reaped'] and run.cleanup['root_removed']

def test_budget_outside_activity_and_fractional_cents(tmp_path):
    with launch_sandbox('household-v1') as run, _browser(tmp_path) as tab:
        home = run.fixture.ids.categories['Home and utilities']
        tab.call('Page.enable')
        tab.call('Emulation.setDeviceMetricsOverride', width=390, height=844, deviceScaleFactor=1, mobile=True)
        tab.call('Page.navigate', url=f'{run.origin}/categories?month=2024-02')
        tab.click("document.querySelector('main a[href=\"/insights?month=2024-02\"]')")
        tab.until("location.pathname === '/insights' && document.readyState === 'complete'")
        assert tab.evaluate("document.querySelector('#nancy-month').value") == '2024-02'
        assert not tab.evaluate("!!document.querySelector('.budget-row, .insight-card')")
        tab.click("document.querySelector('main a[href=\"/categories?month=2024-02\"]')")
        tab.click(f"document.getElementById('target-{home}')")
        tab.evaluate('document.activeElement.select()')
        tab.call('Input.insertText', text='1.235')
        tab.click(f"document.querySelector('#category-{home} button')")
        tab.until(f"location.pathname === '/categories/{home}/budget' && document.readyState === 'complete'")
        assert 'two decimal places' in tab.evaluate('document.body.innerText')
        tab.call('Page.navigate', url=f'{run.origin}/categories?month=2024-02')
        tab.until(f"!!document.getElementById('target-{home}')")
        row = tab.evaluate(f'({_ROW_STATE})({home})')
        assert (row['target'], row['actual']) == ('2000.00', '$0.00')
    assert run.cleanup['process_reaped'] and run.cleanup['root_removed']


@pytest.mark.parametrize('width,height', [(390, 844), (1440, 1000)])
def test_usual_budget_keeps_insights_month(tmp_path, width, height):
    from app.db import engine, repo_budgets, repo_category_targets

    with launch_sandbox('household-v1') as run, _browser(tmp_path) as tab:
        source, later = run.fixture.month, max('2026-07', repo_category_targets.next_month())
        db = run.manifest_path.parent / 'state/ledger.sqlite'
        home = run.fixture.ids.categories['Home and utilities']
        groceries = run.fixture.ids.categories['Groceries']
        with engine.write_tx(db) as conn:
            repo_budgets.set_category_budget(conn, category_id=home, period_month=later, amount_cents=250000)

        def budgets():
            with engine.read_conn(db) as conn:
                return {(r['category_id'], r['period_month']): (r['amount_cents'], r['owner_member_id'], r['owner'])
                        for r in conn.execute('SELECT * FROM budgets')}

        before = budgets()
        tab.call('Page.enable')
        tab.call('Network.enable')
        tab.call('Emulation.setDeviceMetricsOverride', width=width, height=height, deviceScaleFactor=1, mobile=width < 500)
        tab.call('Page.navigate', url=f'{run.origin}/')
        tab.click("document.querySelector('nav a[href=\"/insights\"]')")
        tab.until(f"document.querySelector('#nancy-month')?.value === '{source}'")

        def link(name):
            return f"[...document.querySelectorAll('main a')].find(a => a.innerText.trim() === '{name}')"

        def check_editor(month, actual, usual, stage):
            tab.until("location.pathname === '/categories' && document.readyState === 'complete'")
            tab.sample(f'usual-{width}-{stage}-entry')
            assert f'Actuals from {month} · CAD' in tab.evaluate("document.querySelector('.fn-section-head').innerText")
            assert tab.evaluate('location.search') == f'?month={month}'
            assert tab.evaluate("document.querySelector('main').innerText.includes('one-month targets')")
            tab.evaluate(f"document.querySelector('#category-{home}').scrollIntoView({{block:'center',behavior:'instant'}})")
            tab.sample(f'usual-{width}-{stage}-row')
            state = tab.evaluate(f'({_ROW_STATE})({home})')
            assert (state['identity'], state['actual'], state['target']) == ('Home and utilities', actual, usual)
            assert state['visible'] and state['saveHit'] and state['actualOneLine'] and state['controlsFit'], state
            assert state['viewport'][0] == state['viewport'][1] and state['viewport'][2] == 0, state
            assert state['region'][0] == state['region'][1] and state['region'][2] == 0, state
            assert tab.evaluate("document.querySelector('nav a.fn-nancy').search") == f'?month={month}'
            assert min(state['touch']) >= 48
            if width == 390:
                assert state['targetLabelVisible']
            else:
                assert state['cellLefts'] == tab.evaluate(f'({_ROW_STATE})({groceries}).cellLefts')
                assert len(set(state['cellTops'])) == 1
            assert tab.evaluate(f"document.querySelector('#target-{home}').labels[0].textContent.includes('Usual (CAD)')")

        tab.click(link('Edit usual budget'))
        check_editor(source, '$1,937.45', '2000.00', 'activity')
        tab.click(f"document.getElementById('target-{home}')")
        tab.evaluate('document.activeElement.select()')
        tab.call('Input.insertText', text='2042.09')
        tab.click(f"document.querySelector('#category-{home} button')")
        tab.until(f"document.getElementById('target-{home}')?.defaultValue === '2042.09'")
        check_editor(source, '$1,937.45', '2042.09', 'saved')
        assert budgets() == before | {(home, ''): (204209, None, 'shared')}
        tab.click(link('View insights'))
        tab.until(f"location.search === '?month={source}' && document.querySelector('#nancy-month')?.value === '{source}'")
        assert tab.evaluate("document.querySelector('.budget-list').innerText.includes('$1,937.45 of $2,042.09')")
        tab.sample(f'usual-{width}-return')
        # Native select popups differ across platforms. Exercise the actual onchange submit.
        tab.evaluate(f"""(() => {{const m=document.querySelector('#nancy-month');
            m.value='{later}'; m.dispatchEvent(new Event('change'))}})()""")
        tab.until(f"location.search === '?month={later}' && document.querySelector('#nancy-month')?.value === '{later}'")
        assert tab.evaluate("document.querySelector('.budget-list').innerText.includes('$0.00 of $2,500.00')")
        tab.click(link('Edit usual budget'))
        check_editor(later, '$0.00', '2042.09', 'budget-only')
        tab.click(link('View insights'))
        tab.until(f"location.search === '?month={later}' && document.querySelector('#nancy-month')?.value === '{later}'")
        assert tab.evaluate("document.querySelector('.budget-list').innerText.includes('$0.00 of $2,500.00')")
        tab.sample(f'usual-{width}-budget-only-return')
        assert budgets() == before | {(home, ''): (204209, None, 'shared')}
    assert run.cleanup['process_reaped'] and run.cleanup['root_removed']


@pytest.mark.parametrize('width', [320, 390, 1200])
def test_one_month_target_from_overrun(tmp_path, width):
    from datetime import date, timedelta
    from app.db import engine, repo_category_targets as targets
    from tests.test_goals import _account, _budget, _category, _expense

    with launch_sandbox('household-v1') as run, _browser(tmp_path) as tab:
        db = run.manifest_path.parent / 'state/ledger.sqlite'
        source = (date.today().replace(day=1) - timedelta(days=1)).strftime('%Y-%m')
        future = targets.next_month()

        def accounting():
            with engine.read_conn(db) as c:
                return {table: [tuple(row) for row in c.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                        for table in ('accounts', 'transactions', 'transaction_splits', 'budgets', 'goals', 'goal_ledger')}

        with engine.write_tx(db) as c:
            cat = _category(c, 'Garden supplies')
            account = _account(c)
            _budget(c, cat, 5000)
            _budget(c, cat, 5500, future)  # Later than the last month with spending.
            _expense(c, account_id=account, category_id=cat, posted_on=source+'-05', amount_cents=6500, external_id='garden-source')
            seeds = _category(c, 'Seed packets')
            mixed = _category(c, 'Market basket')
            foreign = c.execute("INSERT INTO accounts(name,kind,currency) VALUES ('Euro card','credit','EUR')").lastrowid
            assert foreign is not None
            for category in [seeds, mixed]:
                _budget(c, category, 5000)
                _expense(c, account_id=account, category_id=category, posted_on=source+'-05',
                         amount_cents=6500, external_id=f'cad-{category}')
            euro_txn = _expense(c, account_id=foreign, category_id=mixed, posted_on=source+'-07',
                                amount_cents=1107, external_id='basket-eur')
        baseline = accounting()
        tab.call('Page.enable')
        tab.call('Network.enable')
        tab.call('Emulation.setDeviceMetricsOverride', width=width, height=844, deviceScaleFactor=1, mobile=width < 500)
        tab.call('Page.navigate', url=f'{run.origin}/')
        card = f"document.querySelector('[data-card-key=\"budget_overrun:{cat}:{source}\"]')"

        click = tab.click

        def arrival(expr):
            # A native fragment can focus immediately but scroll smoothly for several frames.
            tab.until(f"""(() => {{ const el={expr}; if (!el || document.activeElement !== el) return false;
                const top=el.getBoundingClientRect().top;
                return Math.abs(top) <= 1 && new Promise(resolve => requestAnimationFrame(() =>
                    requestAnimationFrame(() => resolve(Math.abs(el.getBoundingClientRect().top-top)<0.5)))); }})()""")

        click("document.querySelector('nav a[href=\"/insights\"]')")
        tab.until(f'{card} != null')
        assert tab.evaluate("document.querySelector('#nancy-month').value") == source
        # Commit an explicit future choice; it must not be replaced by the entry default.
        tab.evaluate(f"(() => {{ const m=document.querySelector('#nancy-month'); m.value='{future}'; m.dispatchEvent(new Event('change')) }})()")
        tab.until(f"location.search === '?month={future}' && document.querySelector('#nancy-month')?.value === '{future}'")
        assert not tab.evaluate(f'!!{card}')
        tab.evaluate(f"(() => {{ const m=document.querySelector('#nancy-month'); m.value='{source}'; m.dispatchEvent(new Event('change')) }})()")
        tab.until(f'{card} != null')
        row = "[...document.querySelectorAll('.budget-row')].find(r => r.querySelector('.nancy-category').textContent === 'Garden supplies')"
        names = [node.get('name', {}).get('value') for node in tab.call('Accessibility.getFullAXTree')['nodes']
                 if not node['ignored'] and node['role']['value'] == 'link']
        for label in ['Garden supplies', 'Seed packets', 'Market basket']:
            assert names.count(f'Inspect spending for {label}') == 1
            assert names.count(f'Plan next month for {label}') == (2 if label != 'Market basket' else 0)
        assert 'Plan next month' not in names and 'Inspect spending' not in names
        basket = f"document.querySelector('[data-card-key=\"budget_overrun:{mixed}:{source}\"]')"
        assert not tab.evaluate(f"{basket}.innerText.includes('$')")
        basket_row = f"document.querySelector('#budget-' + {basket}.id.slice('overrun-'.length))"
        assert tab.evaluate(f"{basket_row}.innerText.includes('Check currency')")
        assert not tab.evaluate(f"!!{basket_row}.querySelector('.budget-meter')")
        assert tab.evaluate("document.querySelector('.nancy-totals').innerText.includes('not converted')")
        click(f"{basket}.querySelector('a[href$=spending]')")
        tab.until("document.querySelector('#spending[open]') != null")
        assert tab.evaluate("document.querySelector('main h1').innerText") == 'Market basket'
        assert tab.evaluate("[...document.querySelectorAll('.target-split-amount')].map(el=>el.innerText)") == ['65.00 CAD', '11.07 EUR']
        assert tab.evaluate(f"!!document.querySelector('#spending a[href=\"/txn/{euro_txn}/edit\"]') && !document.querySelector('#target-amount')")
        assert tab.evaluate("[...document.querySelectorAll('#spending a')].every(a=>a.innerText.startsWith('Edit transaction:'))")
        assert tab.evaluate("[...document.querySelectorAll('.target-split-amount')].every(a=>a.getClientRects().length===1)")
        tab.sample(f'target-{width}-currency')
        click("document.querySelector('main a[href^=\"/insights?month\"]')")
        arrival(basket)
        click(f"{card}.querySelector('a[href$=spending]')")
        tab.until("document.querySelector('#spending[open] a')?.innerText.includes('split #')")
        assert not tab.evaluate("!!document.querySelector('#target-amount')")
        click("document.querySelector('main a[href^=\"/insights?month\"]')")
        tab.until(f'{card} != null')
        arrival(card)
        tab.sample(f'target-{width}-card-return')
        tab.evaluate(f"{row}.scrollIntoView({{block:'center',behavior:'instant'}})")
        tab.sample(f'target-{width}-row')
        click(f"{row}.querySelector('a')")
        tab.until("document.querySelector('#target-amount') != null")
        cancel = "document.querySelector('form a[href^=\"/insights\"]')"
        rect = tab.evaluate(f'({cancel}).getBoundingClientRect().toJSON()')
        assert min(rect['height'], rect['width']) >= 48
        assert tab.evaluate('document.documentElement.clientWidth') == width
        assert rect['bottom'] <= 844 and rect['top'] >= 0
        assert tab.evaluate("document.querySelector('#target-amount').getBoundingClientRect().width <= 256")
        tab.sample(f'target-{width}-editor')
        click("document.querySelector('#target-amount')")
        tab.call('Input.insertText', text='70.00')
        for selector in ['button[name=month]', 'form a[href^="/insights"]']:
            tab.key('Tab', 'Tab', 9)
            assert tab.evaluate(f'document.activeElement.matches({json.dumps(selector)}) && document.activeElement.matches(":focus-visible")')
        tab.evaluate(f"{cancel}.scrollIntoView({{block:'center',behavior:'instant'}})")
        assert tab.evaluate(f"{cancel}.getBoundingClientRect().bottom <= innerHeight")
        if destination := os.environ.get('BUDGET_BROWSER_EVIDENCE_DIR'):
            (Path(destination) / f'target-{width}-actions.json').write_text(json.dumps({
                'width': width, 'cancel_px': [rect['width'], rect['height']],
                'links': [n for n in names if n.startswith(('Plan next month', 'Inspect spending'))],
            }, indent=2))
        tab.sample(f'target-{width}-cancel')
        click(cancel)
        arrival(row)
        with engine.read_conn(db) as c:
            assert not targets.list_targets(c)
        assert accounting() == baseline
        click(f"{card}.querySelector('a[href^=\"/insights/overrun\"]')")
        tab.until("document.querySelector('#target-amount')?.value === ''")
        assert tab.evaluate('document.documentElement.scrollWidth === document.documentElement.clientWidth')
        click("document.querySelector('#target-amount')")
        tab.call('Input.insertText', text='85.23')
        click("document.querySelector('button[name=month]')")
        tab.until("location.pathname.startsWith('/insights/targets/') && document.body?.innerText.includes('No qualifying category activity yet')")
        month = tab.evaluate("location.pathname.split('/').at(-1)")
        assert month == future and tab.evaluate("document.querySelector('h2[role=status]').innerText.startsWith('Target saved: Garden supplies for ')")
        assert tab.evaluate("document.querySelector('#target-saved').dataset.fnMotion") == 'accepted'
        tab.sample(f'target-{width}-receipt')
        tab.call('Page.reload', ignoreCache=True)
        tab.until("performance.getEntriesByType('navigation')[0]?.type === 'reload' && document.readyState === 'complete'")
        assert tab.evaluate("!!document.querySelector('#target-saved:not([data-fn-motion])')")
        # A redirected GET from the very same editor can carry a current
        # revision, but the household has not submitted another target.
        replay = tab.evaluate("location.pathname + '/' + location.search")
        tab.evaluate("location.assign(document.referrer)")
        tab.until("!!document.querySelector('#target-amount')")
        tab.evaluate(f"location.assign({json.dumps(replay)})")
        tab.until("performance.getEntriesByType('navigation')[0]?.redirectCount === 1 && document.readyState === 'complete'")
        assert tab.evaluate("new URL(document.referrer).pathname.startsWith('/insights/overrun/')")
        assert tab.evaluate("!!document.querySelector('#target-saved:not([data-fn-motion])')")
        assert accounting() == baseline
        with engine.read_conn(db) as c:
            plan, = targets.list_targets(c)
            assert (plan['name'], plan['target_month'], plan['revision'], plan['amount_cents']) == ('Garden supplies', future, 1, 8523)
        with engine.write_tx(db) as c:
            _expense(c, account_id=account, category_id=cat, posted_on=month+'-05', amount_cents=6500, external_id='garden-target')
            _budget(c, cat, 10000, source)  # The originating card no longer exists.
        click("document.querySelector('main a[href$=\"#one-month-targets\"]')")
        arrival("document.querySelector('#one-month-targets')")
        tab.until("location.pathname === '/insights' && document.querySelector('a[href^=\"/insights/targets/\"]') != null")
        assert not tab.evaluate(f'!!{card}')
        click("document.querySelector('a[href^=\"/insights/targets/\"]')")
        tab.until("document.body?.innerText.includes('observed spending is unchanged')")
        tab.call('Page.reload', ignoreCache=True)
        tab.until("document.readyState === 'complete' && document.body?.innerText.includes('$20.23 under target')")
        assert not tab.evaluate("document.body?.innerText.includes('Target saved:')")
        click("document.querySelector('#spending summary')")
        assert tab.evaluate("document.querySelector('#spending').open && document.querySelector('#spending li').innerText.includes('65.00 CAD')")
        assert tab.evaluate('document.documentElement.scrollWidth === document.documentElement.clientWidth')
        tab.sample(f'target-{width}-result')
        requests = [e['params']['request'] for e in tab.events if e.get('method') == 'Network.requestWillBeSent']
        assert len([r for r in requests if r['method'] == 'POST']) == 1
        assert not [r for r in requests if r['url'].startswith(('http:', 'https:')) and not r['url'].startswith(run.origin+'/')]
    assert run.cleanup['process_reaped'] and run.cleanup['root_removed']