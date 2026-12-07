"""Generated browser journey for native account-group forms and balance readback."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import pytest

from app.db import engine
from tests.test_budget_phone_browser import _browser
from tools.sandbox.runner import launch_sandbox


def _capture(tab, name):
    if output := os.environ.get('ACCOUNT_GROUPS_EVIDENCE_DIR'):
        path = Path(output)
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        png = tab.call('Page.captureScreenshot', format='png')['data']
        (path / f'{name}.png').write_bytes(base64.b64decode(png))


def _click(tab, selector):
    selector = json.dumps(selector)
    tab.until(f'!!document.querySelector({selector})')
    x, y = tab.evaluate(f'''(() => {{
        const element = document.querySelector({selector});
        element.scrollIntoView({{block:'center', behavior:'instant'}});
        const rect = element.getBoundingClientRect();
        const x = rect.x + rect.width/2, y = rect.y + rect.height/2;
        if (!element.contains(document.elementFromPoint(x,y))) throw Error('Action is obscured');
        return [x,y];
    }})()''')
    for event in ('mousePressed', 'mouseReleased'):
        tab.call('Input.dispatchMouseEvent', type=event, x=x, y=y, button='left', clickCount=1)


@pytest.mark.parametrize('width,theme', [(390, 'dark'), (1200, 'light')])
def test_account_groups_from_statements_in_real_chromium(tmp_path, width, theme):
    with launch_sandbox('empty-v1') as sandbox, _browser(tmp_path) as tab:
        database = sandbox.manifest_path.parent / 'state/ledger.sqlite'
        with engine.write_tx(database) as conn:
            for ref in ('generated-external-alpha', 'generated-external-bravo'):
                conn.execute('INSERT INTO accounts(name,institution,kind,external_ref) VALUES (?,?,?,?)',
                             ('Everyday', 'North Bank', 'chequing', ref))
        with engine.read_conn(database) as conn:
            entries = conn.execute('''SELECT accounts.id, incarnation FROM activity_reference_incarnations
                JOIN accounts ON accounts.id=activity_reference_incarnations.account_id ORDER BY accounts.id''').fetchall()
        assert len(entries) == 2
        ids, keys = zip(*entries, strict=True)
        tab.call('Page.enable')
        tab.call('Network.enable')
        tab.call('Emulation.setFocusEmulationEnabled', enabled=True)
        tab.call('Emulation.setDeviceMetricsOverride', width=width, height=844, deviceScaleFactor=1, mobile=width < 500)
        tab.call('Emulation.setEmulatedMedia', features=[{'name': 'prefers-color-scheme', 'value': theme}])
        tab.call('Page.navigate', url=f'{sandbox.origin}/statements')
        _click(tab, 'a[href="/statements/account-groups"]')
        tab.until("document.querySelector('main h1')?.innerText === 'Account groups'")
        _click(tab, 'a[href="/statements/account-groups/new"]')
        _click(tab, 'input[name="name"]')
        tab.call('Input.insertText', text='Everyday cash')
        for account_id, key in entries:
            label = tab.evaluate(f'document.querySelector(\'input[value="{key}"]\').labels[0].innerText')
            assert 'Everyday' in label and f'Ledger #{account_id}' in label
            _click(tab, f'input[name="member"][value="{key}"]')
        _capture(tab, f'{width}-{theme}-account-picker')
        _click(tab, 'main button[type="submit"]')
        tab.until("document.querySelector('main h1')?.innerText === 'Everyday cash'")
        url = tab.evaluate('location.href')
        assert url.startswith(f'{sandbox.origin}/statements/account-groups/')
        text = tab.evaluate('document.querySelector("main").innerText')
        assert 'No balance available' in text and all(f'Ledger #{account_id}' in text for account_id in ids)
        assert tab.evaluate('document.documentElement.scrollWidth <= innerWidth')
        _capture(tab, f'{width}-{theme}-account-group')
        tab.call('Page.reload', ignoreCache=True)
        tab.until("document.readyState === 'complete' && document.querySelector('h1')?.innerText === 'Everyday cash'")
        _click(tab, f'a[href="{url.removeprefix(sandbox.origin)}/edit"]')
        tab.until("document.querySelector('input[name=name]')?.value === 'Everyday cash'")
        assert sorted(tab.evaluate("Array.from(document.querySelectorAll('input[name=member]:checked'), e=>e.value)")) == sorted(keys)
        _click(tab, f'input[name="member"][value="{keys[0]}"]')
        _click(tab, 'main button[type="submit"]')
        tab.until(f'location.href === {json.dumps(url)} && !!document.querySelector("main h1")')
        text = tab.evaluate('document.querySelector("main").innerText')
        assert f'Ledger #{ids[1]}' in text and f'Ledger #{ids[0]}' not in text
        remove_path = url.removeprefix(sandbox.origin) + '/remove'
        _click(tab, f'a[href="{remove_path}"]')
        tab.until(f'location.pathname === {json.dumps(remove_path)}')
        _click(tab, 'main button[type="submit"]')
        tab.until("document.querySelector('main h1')?.innerText === 'Account groups'")
        assert 'Everyday cash' not in tab.evaluate('document.querySelector("main").innerText')
        posts = [event['params']['request']['url'] for event in tab.events
                 if event.get('method') == 'Network.requestWillBeSent' and event['params']['request']['method'] == 'POST']
        assert posts == [f'{sandbox.origin}/statements/account-groups', url, url + '/remove']
    assert sandbox.cleanup['process_reaped'] and sandbox.cleanup['root_removed']
