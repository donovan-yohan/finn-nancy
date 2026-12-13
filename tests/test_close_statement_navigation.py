"""Close can flag a posting without assigning it a statement closing month."""
from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi.staticfiles import StaticFiles

from app.db import engine, repo_period_policy
from app.web.routes import recon, review
from tests.test_account_groups_browser import _click
from tests.test_budget_phone_browser import _browser
from tests.test_close_page import _acknowledge_all_preclose, _signoff_data, _waive_required_matrix
from tests.test_close_policy_handoff import snapshot
from tests.test_design_close import _client, document, one
from tests.test_goal_preview_browser import _server
from tests.test_month_comparison import MONTH, PRIOR, seed_pair


@pytest.fixture
def statements(app_env, monkeypatch):
    web = _client(app_env, monkeypatch)
    web.app.include_router(recon.router)
    web.app.include_router(review.router)
    web.app.mount('/static', StaticFiles(directory=Path(__file__).parents[1] / 'app/web/static'), name='static')
    lines = {}
    with engine.write_tx(app_env) as conn:
        for name, period in [('legacy', ''), ('editable', ''), ('may', '2026-05'), ('june', '2026-06')]:
            doc = conn.execute('''INSERT INTO source_documents(kind, original_name, storage_ref, sha256,
                mime_type, status) VALUES ('statement', ?, ?, ?, 'text/csv', 'needs_review')''',
                (f'{name}.csv', f'blobs/{name}', f'fixture-{name}')).lastrowid
            line = conn.execute('''INSERT INTO statement_lines(source_document_id, account_id, posted_on,
                raw_description, norm_merchant, amount_cents, currency, statement_period, row_hash, match_status)
                VALUES (?, 1, '2026-05-11', ?, ?, -1234, 'CAD', ?, ?, 'needs_review')''',
                (doc, f'Synthetic {name}', name, period, f'row-{name}')).lastrowid
            lines[name] = (doc, line)
            if name == 'editable':
                conn.execute('''INSERT INTO statement_reviews(source_document_id, account_id, source_kind)
                                VALUES (?, 1, 'structured_rows')''', (doc,))
    _waive_required_matrix(app_env)
    return web, lines


def test_close_only_links_to_reachable_statement_evidence(statements, app_env):
    web, lines = statements
    may = document(web.get('/close?month=2026-05'))
    june = document(web.get('/close?month=2026-06'))
    for name, (doc, line) in lines.items():
        page, other = (june, may) if name == 'june' else (may, june)
        heading = f'Statement line {line} needs review'
        assert heading not in other.text
        article, = [row for row in page.find_all('article', **{'data-exception-class': 'unresolved_line'})
                    if one(row, 'h3').text == heading]
        if name in ('legacy', 'editable'):
            assert 'Statement closing period missing' in article.text
            assert not page.find_all('a', href=f'/recon?month=2026-05#line-{line}')
            assert article.find_all('form', method='post')  # still requires review
            if name == 'legacy':
                assert not article.find_all('a')
                assert web.get(f'/review/statement/{doc}').status_code == 404
            else:
                href = one(article, 'a').attrs['href']
                assert href == f'/review/statement/{doc}#statement-metadata-title'
                target = document(web.get(href))
                assert one(target, id='statement-metadata-title').text == 'Metadata'
                form = one(target, 'form', action=f'/review/statement/{doc}/metadata')
                assert one(form, 'input', name='period_end_on').attrs['value'] == ''
        else:
            month = '2026-06' if name == 'june' else '2026-05'
            href = one(article, 'a').attrs['href']
            assert href == f'/recon?month={month}#line-{line}'
            target = document(web.get(href))
            assert one(one(target, id=f'line-{line}'), 'h2').text == f'Synthetic {name}'
            one(target, id=f'statement-doc-{doc}')
            for other, (other_doc, other_line) in lines.items():
                if other != name:
                    assert not target.find_all(id=f'line-{other_line}')
                    assert not target.find_all(id=f'statement-doc-{other_doc}')
    legacy = lines['legacy'][1]
    ignored = web.post(f'/recon/line/{legacy}/ignore', data={'month': '2026-05'}, follow_redirects=False)
    assert ignored.status_code == 404 and ignored.json()['detail'] == 'statement line not found'
    refused = web.post('/close/signoff', data=_signoff_data())
    assert refused.status_code == 400 and 'acknowledge every active exception' in refused.json()['detail']
    _acknowledge_all_preclose(app_env)
    assert web.post('/close/signoff', data=_signoff_data(), follow_redirects=False).status_code == 303
    locked = document(web.get('/close?month=2026-05'))
    assert locked.text.count('Statement closing period missing') == 2
    original = f'/recon?month=2026-05#line-{legacy}'
    assert not locked.find_all('a', href=original)
    with engine.read_conn(app_env) as conn:
        saved = repo_period_policy.list_current_exceptions(conn, '2026-05')
        assert any(item['resolution_href'] == original and item['is_acknowledged'] for item in saved)
        assert [tuple(row) for row in conn.execute('''SELECT posted_on, statement_period, match_status
            FROM statement_lines WHERE row_hash LIKE 'row-%' ORDER BY id''')] == [
            ('2026-05-11', period, 'needs_review') for period in ('', '', '2026-05', '2026-06')]


@pytest.mark.parametrize('envelope', [False, True])
def test_unmatched_close_link_reaches_evidence_not_a_decision(statements, app_env, envelope):
    web, lines = statements
    doc, line = lines['june']  # May posting, June closing period
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE statement_lines SET match_status='unmatched' WHERE id=?", (line,))
        if envelope:
            conn.execute("""INSERT INTO statement_reviews(source_document_id, account_id, source_kind, period_month)
                            VALUES (?, 1, 'structured_rows', '2026-06')""", (doc,))
    _waive_required_matrix(app_env, '2026-06')
    before = snapshot(app_env)
    heading = f'statement line {line} is unmatched'
    assert heading not in document(web.get('/close?month=2026-05')).text
    page = document(web.get('/close?month=2026-06'))
    article, = [row for row in page.find_all('article', **{'data-exception-class': 'unresolved_line'})
                if heading in one(row, 'h3').text]
    assert article.find_all('form', method='post')
    link = one(article, 'a')
    href = link.attrs['href']
    target = document(web.get(href))
    evidence = one(target, id=href.split('#')[1])
    if envelope:
        assert href == f'/review/statement/{doc}#statement-line-{line}'
        assert link.text == 'Review statement row'
        assert 'Synthetic june' in evidence.text and '12.34' in evidence.text
    else:
        assert href == f'/recon?month=2026-06#statement-doc-{doc}'
        assert link.text == 'View statement summary'
        assert 'june.csv' in evidence.text
        assert '1 unmatched line' in target.text
        assert 'No lines need reconciliation.' not in target.text
        rerun = one(evidence, 'form', action=f'/recon/doc/{doc}/rerun')
        assert one(rerun, 'input', name='month').attrs['value'] == '2026-06'
        assert not target.find_all(id=f'statement-doc-{lines["may"][0]}')
    assert not any(f'/recon/line/{line}/' in form.attrs['action'] for form in target.find_all('form'))
    assert snapshot(app_env) == before
    data = _signoff_data(month='2026-06')
    refused = web.post('/close/signoff', data=data)
    assert refused.status_code == 400 and 'acknowledge every active exception' in refused.json()['detail']
    _acknowledge_all_preclose(app_env, month='2026-06')
    assert web.post('/close/signoff', data=data, follow_redirects=False).status_code == 303
    locked = document(web.get('/close?month=2026-06'))
    one(locked, 'a', href=href)
    original = f'/recon?month=2026-06#line-{line}'
    assert not locked.find_all('a', href=original)
    with engine.read_conn(app_env) as conn:
        saved = repo_period_policy.list_current_exceptions(conn, '2026-06')
        assert any(item['resolution_href'] == original and item['is_acknowledged'] for item in saved)


def test_linked_unmatched_line_keeps_its_planning_evidence(statements, app_env):
    from tests.test_close_inbox import _unmatched_line

    web, _ = statements
    with engine.write_tx(app_env) as conn:
        line = _unmatched_line(conn, account_id=1, amount_cents=-4242, posted_on='2026-06-01')
    page = document(web.get('/close?month=2026-06'))
    link = one(page, 'a', href=f'/recon?month=2026-06#line-{line}')
    assert link.text == 'View statement row'
    evidence = one(document(web.get(link.attrs['href'])), id=f'line-{line}')
    assert '42.42' in evidence.text and 'UNKNOWN VENDOR' in evidence.text
    assert not evidence.find_all('form')


@pytest.mark.parametrize('status,envelope', [('unmatched', False), ('unmatched', True), ('needs_review', True)])
def test_linked_may_debit_on_june_statement_reaches_actual_evidence(statements, app_env, status, envelope):
    from tests.test_close_inbox import _unmatched_line

    web, _ = statements
    with engine.write_tx(app_env) as conn:
        line = _unmatched_line(conn, account_id=1, amount_cents=-4242, posted_on='2026-06-01', status=status)
        doc = conn.execute("UPDATE statement_lines SET posted_on='2026-05-31' WHERE id=? RETURNING source_document_id",
                           (line,)).fetchone()[0]
        if envelope:
            conn.execute("""INSERT INTO statement_reviews(source_document_id, account_id, source_kind, period_month)
                            VALUES (?, 1, 'structured_rows', '2026-06')""", (doc,))
    before = snapshot(app_env)
    june = document(web.get('/close?month=2026-06'))
    article, = [row for row in june.find_all('article', **{'data-exception-class': 'unresolved_line'})
                if f'Statement line {line} ' in one(row, 'h3').text.capitalize()]
    href = one(article, 'a').attrs['href']
    target = document(web.get(href))
    evidence = one(target, id=href.split('#')[1])
    if status == 'needs_review':
        assert href == f'/recon?month=2026-06#line-{line}'
        one(evidence, 'form', action=f'/recon/line/{line}/ignore')
    elif envelope:
        assert href == f'/review/statement/{doc}#statement-line-{line}'
        assert 'UNKNOWN VENDOR' in evidence.text and '42.42' in evidence.text
    else:
        assert href == f'/recon?month=2026-06#statement-doc-{doc}'
        assert 'jun.pdf' in evidence.text and not target.find_all(id=f'line-{line}')
    assert snapshot(app_env) == before
    _waive_required_matrix(app_env, '2026-06')
    _acknowledge_all_preclose(app_env, month='2026-06')
    data = _signoff_data(month='2026-06')
    assert web.post('/close/signoff', data=data, follow_redirects=False).status_code == 303
    one(document(web.get('/close?month=2026-06')), 'a', href=href)
    one(document(web.get(href)), id=href.split('#')[1])
    with engine.read_conn(app_env) as conn:
        saved = repo_period_policy.list_current_exceptions(conn, '2026-06')
        assert any(e['resolution_href'] == f'/recon?month=2026-06#line-{line}' for e in saved)


@pytest.fixture
def statement_site(statements, app_env):
    web, lines = statements
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE statement_lines SET match_status='unmatched' WHERE id=?", (lines['may'][1],))
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        origin = f'http://127.0.0.1:{listener.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(web.app, lifespan='off', access_log=False, log_config=None))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started
            yield origin, lines
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


def _visible(tab, selector):
    tab.until(f'''(async () => {{
        const element = document.querySelector('{selector}');
        if (!element || document.readyState !== 'complete') return false;
        const r = element.getBoundingClientRect();
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        return r.top === element.getBoundingClientRect().top && r.top >= 0 && r.bottom <= innerHeight
            && r.left >= 0 && r.right <= innerWidth && element.contains(document.elementFromPoint(
                r.x+r.width/2, r.y+r.height/2));
    }})()''')


@pytest.mark.parametrize('width', [390, 1440])
def test_statement_header_and_close_month_in_chromium(statement_site, tmp_path, width):
    origin, lines = statement_site
    with _browser(tmp_path) as tab:
        tab.call('Page.enable')
        tab.call('Emulation.setFocusEmulationEnabled', enabled=True)
        tab.call('Emulation.setDeviceMetricsOverride', width=width, height=844, deviceScaleFactor=1, mobile=width < 500)
        tab.call('Page.navigate', url=f'{origin}/statements?month=2026-05')
        tab.until("document.readyState === 'complete' && !!document.querySelector('#period-scope-title')")
        tab.evaluate("document.querySelector('#period-scope-title').scrollIntoView({block:'center', behavior:'instant'})")
        tab.sample(f'statement-header-{width}')
        assert tab.evaluate('''(() => {
            const title = document.querySelector('#period-scope-title');
            const header = title.closest('.fn-section-head');
            const actions = header.querySelector(':scope > .period-export-actions');
            if (!actions || title.parentElement.nextElementSibling !== actions || getComputedStyle(header).display !== 'flex') return false;
            const a = title.getBoundingClientRect(), b = actions.getBoundingClientRect();
            const links = [...actions.querySelectorAll('a')];
            return (innerWidth < 500 ? a.bottom <= b.top : a.right <= b.left && b.top < a.bottom)
                && links.map(link => link.innerText).join('|') === 'Export CSV|Export PDF'
                && links.every(link => {
                    const r = link.getBoundingClientRect();
                    return r.width > 0 && r.left >= 0 && r.right <= innerWidth
                        && link.contains(document.elementFromPoint(r.x+r.width/2, r.y+r.height/2));
                });
        })()''')
        for key in ('opening-liquid-position', 'closing-liquid-position'):
            assert tab.evaluate(f"document.querySelector('#total-{key} strong').innerText") == 'No verified cash total'
            _click(tab, f'#total-{key}')
            tab.until(f'''document.querySelector(':target')?.id === 'evidence-{key}' &&
                document.querySelector(':target strong')?.innerText === 'No verified cash total' ''')
            _visible(tab, ':target strong')
        tab.sample(f'statement-cash-evidence-{width}')
        _click(tab, '.period-statement-hero a[href="/close?month=2026-05"]')
        tab.until("document.querySelector('#close-month')?.value === '2026-05'")
        assert tab.evaluate(f'''(() => {{
            const row = [...document.querySelectorAll('.exception-unresolved-line')].find(
                e => e.querySelector('h3').innerText === 'Statement line {lines['legacy'][1]} needs review');
            row.scrollIntoView({{behavior:'instant'}});
            return !row.querySelector('a') && row.innerText.includes('Statement closing period missing');
        }})()''')
        tab.sample(f'close-missing-period-{width}')
        _click(tab, '#statement-matrix .fn-disclosure summary')
        _visible(tab, '#statement-matrix details[open] input[name=actor]')
        assert tab.evaluate('''(() => {
            const table = document.querySelector('#statement-matrix .fn-table-stack > table');
            const editor = table.querySelector('details[open] form');
            const headers = [...table.tHead.rows[0].cells].map(cell => cell.textContent);
            const cells = [...editor.closest('tr').cells];
            const stacked = innerWidth < 768;
            return document.documentElement.scrollWidth <= innerWidth && cells.length === 5
                && cells.every((cell, i) => cell.dataset.label === headers[i]
                    && getComputedStyle(cell).display === (stacked ? 'block' : 'table-cell')
                    && (!stacked || getComputedStyle(cell, '::before').content === JSON.stringify(headers[i])))
                && [...editor.querySelectorAll('input[required],button')].every(control => {
                    const rect = control.getBoundingClientRect();
                    return rect.height >= 48 && rect.left >= 0 && rect.right <= innerWidth;
                });
        })()''')
        tab.sample(f'close-matrix-{width}')
        doc, _ = lines['editable']
        _click(tab, f'.close-exception a[href="/review/statement/{doc}#statement-metadata-title"]')
        tab.until(f'''document.querySelector(':target')?.id === 'statement-metadata-title' &&
            !!document.querySelector('form[action="/review/statement/{doc}/metadata"] input[name=period_end_on]')''')
        _visible(tab, '.statement-metadata input[name=period_end_on]')
        tab.sample(f'close-metadata-{width}')
        tab.call('Page.navigate', url=f'{origin}/close?month=2026-05')
        doc, _ = lines['may']
        _click(tab, f'.close-exception a[href="/recon?month=2026-05#statement-doc-{doc}"]')
        tab.until(f'''document.querySelector('#recon-month')?.value === '2026-05' &&
            document.querySelector(':target')?.id === 'statement-doc-{doc}' &&
            document.querySelector(':target td')?.innerText === 'may.csv' ''')
        _visible(tab, ':target td')
        tab.sample(f'close-unmatched-{width}')
        tab.call('Page.navigate', url=f'{origin}/close?month=2026-05')
        tab.until("document.readyState === 'complete' && document.querySelector('#close-month')?.value === '2026-05'")
        if width < 500:
            tab.evaluate("document.querySelector('#close-month').focus()")
            tab.key('Home', 'Home', 36)
        else:
            # Desktop macOS delegates the popup to the OS, outside headless Chrome.
            tab.evaluate('''(() => {
                const month = document.querySelector('#close-month');
                month.value = '2026-06';
                month.dispatchEvent(new Event('change', {bubbles:true}));
            })()''')
        tab.until("location.search === '?month=2026-06' && document.querySelector('h1')?.innerText === 'Close 2026-06'")
        _, line = lines['june']
        _click(tab, f'.close-exception a[href="/recon?month=2026-06#line-{line}"]')
        tab.until(f'''document.querySelector('#recon-month')?.value === '2026-06' &&
            document.querySelector(':target')?.id === 'line-{line}' &&
            document.querySelector(':target h2')?.innerText === 'Synthetic june' ''')
        assert not tab.evaluate(f"!!document.querySelector('#line-{lines['legacy'][1]}')")
        _visible(tab, ':target h2')
        tab.sample(f'close-june-line-{width}')


@pytest.mark.parametrize('width,theme', [(390, 'dark'), (1440, 'light')])
def test_comparison_links_to_the_selected_frozen_month_in_chromium(empty_db, monkeypatch, tmp_path, width, theme):
    from app.config import Settings, get_settings

    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('DB_PATH', empty_db)
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    get_settings.cache_clear()
    pins = seed_pair(empty_db)
    with _server() as origin, _browser(tmp_path) as tab:
        tab.call('Emulation.setDeviceMetricsOverride', width=width, height=844, deviceScaleFactor=1, mobile=width < 500)
        tab.call('Emulation.setEmulatedMedia', features=[{'name': 'prefers-color-scheme', 'value': theme}])
        tab.call('Page.navigate', url=f'{origin}/statements?month={MONTH}')
        _click(tab, f'a[href="/statements/compare?month={MONTH}"]')
        tab.until("document.readyState === 'complete' && !!document.querySelector('#compare-net-money-out')")
        assert tab.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert tab.evaluate("document.querySelector('main h1').innerText") == 'Household month comparison'
        assert tab.evaluate('''[...document.querySelectorAll('#compare-income a .fn-money')].map(el => {
            const range = document.createRange();
            range.selectNodeContents(el);
            return [el.innerText, range.getClientRects().length, el.closest('a').offsetHeight >= 48];
        })''') == [['$1.23 CAD', 1, True], ['$5,018.40 CAD', 1, True]]
        tab.sample(f'comparison-{width}')
        _click(tab, f'a[href="{pins[PRIOR]}#evidence-income"]')
        _visible(tab, '#evidence-income strong')
        assert tab.evaluate('location.pathname + location.hash') == pins[PRIOR] + '#evidence-income'
        assert tab.evaluate("document.querySelector(':target strong').innerText") == '$1.23 CAD'
        assert not tab.evaluate("!!document.querySelector('.period-export-actions')")
