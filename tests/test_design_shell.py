"""Shared shell contracts with synthetic Jinja inputs, never application settings."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
from html.parser import HTMLParser
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.requests import Request

from tests.month_case import banking, reader, seed

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app/web/static"


class Elements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.nodes = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.nodes.append((tag, dict(attrs)))


def render(path="/connections", **context):
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"),
                      autoescape=select_autoescape(["html"]))
    env.globals["pending_action_count"] = lambda: 3
    request = Request({"type": "http", "scheme": "http", "path": path,
                       "server": ("fixture.test", 80), "headers": [], "query_string": b""})
    template = env.from_string('{% extends "foundation_base.html" %}'
                              '{% block content %}<h1>Generated workspace</h1>'
                              '<div class="fn-nancy"><p id="nancy-neutral">Generated planning facts</p></div>{% endblock %}')
    return template.render(request=request, **context)


def test_shared_shell_loads_theme_before_foundation_styles():
    html = render()
    assert "/static/app.css" not in html
    sheets = [a["href"] for tag, a in Elements(html).nodes
              if tag == "link" and a.get("rel") == "stylesheet"]
    assert sheets == ["/static/foundation/vendor/bootstrap.min.css",
                      "/static/foundation/tokens.css", "/static/foundation/components.css"]
    assert html.index("/static/theme.js") < html.index(sheets[0])


def test_shared_shell_retains_capture_navigation_and_accessibility_hooks():
    html = render()
    nodes = Elements(html).nodes
    ids = [a["id"] for _, a in nodes if "id" in a]
    assert len(ids) == len(set(ids)), "Stable hooks must have one owner"
    for identifier in ("workspace-content", "toast", "capture-announcer", "processing-nav-count",
                       "capture-camera-input", "capture-files-input", "appearance"):
        assert identifier in ids
    camera = next(a for _, a in nodes if a.get("id") == "capture-camera-input")
    files = next(a for _, a in nodes if a.get("id") == "capture-files-input")
    assert camera["capture"] == "environment"
    assert camera["data-source"] == "camera"
    assert files["data-source"] == "file" and "multiple" in files
    assert camera["data-intent"] == files["data-intent"] == "receipt"
    assert camera["name"] == files["name"] == "files"
    for endpoint in ("/connections", "/processing", "/statements", "/actions", "/close",
                     "/recon", "/review", "/backlog", "/categories", "/manage", "/goals", "/chat"):
        assert any(tag == "a" and a.get("href") == endpoint for tag, a in nodes)
    assert 'aria-current="page"' in html
    assert 'data-theme-host' in html
    assert 'class="theme-control"' in html
    assert html.count('data-theme-select') == 1
    assert 'navigator.serviceWorker.register' in html
    assert 'htmx:afterOnLoad' not in html
    assert html.index('/static/foundation/motion.js') < html.index('/static/capture-outbox.js')


def test_sandbox_keeps_separate_navigation_and_never_mounts_capture_transport():
    html = render(sandbox_candidate=True, path="/accounts", active="accounts")
    assert 'href="/accounts" aria-current="page"' in html
    for forbidden in ("capture-store.js", "capture-outbox.js", "navigator.serviceWorker.register",
                      'rel="manifest"', "data-capture-input", 'href="/upload"'):
        assert forbidden not in html
    assert 'sandbox-candidate' in html
    assert '/static/foundation/motion.js' in html


def test_offline_shell_precaches_shared_foundation_and_page_styles():
    worker = (STATIC / "sw.js").read_text()
    for asset in ("foundation/vendor/bootstrap.min.css", "foundation/tokens.css",
                  "foundation/components.css", "foundation/motion.js"):
        assert '"/static/' + asset + '"' in worker
    assert "cacheShell" in worker


def test_shared_macros_escape_content_and_allow_headers_without_actions():
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"),
                      autoescape=select_autoescape(["html"]))
    html = env.from_string('''{% import 'foundation_macros.html' as ui %}
        {{ ui.page_header(title) }}
        {% call ui.state_message('No matching activity', message) %}
          <a class="btn btn-outline-secondary" href="/activity">Clear filters</a>
        {% endcall %}''').render(title='<script>bad()</script>', message='<img src=x>')
    assert '&lt;script&gt;' in html and '<script>' not in html
    assert '&lt;img src=x&gt;' in html
    assert 'href="/activity"' in html
    assert 'class="fn-state"' in html


def test_base_children_keep_title_styles_content_and_script_blocks():
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"))
    request = Request({"type": "http", "path": "/", "headers": [], "query_string": b""})
    html = env.from_string('''{% extends 'foundation_base.html' %}
    {% block title %}Generated title{% endblock %}
    {% block styles %}{{ super() }}<link rel="stylesheet" href="/static/generated.css">{% endblock %}
    {% block content %}<h1>Generated content</h1>{% endblock %}
    {% block scripts %}<script src="/static/generated.js"></script>{% endblock %}''').render(request=request)
    for text in ("Generated title", "Generated content", "/static/generated.css", "/static/generated.js"):
        assert text in html
    assert html.count("/static/foundation/components.css") == 1


def test_generated_jinja_shell_in_real_chromium(tmp_path):
    """One owned browser covers both themes and first-install offline."""
    from tests.test_household_onboarding_ui import render as render_connections

    site = tmp_path / "site"
    site.mkdir()
    shutil.copytree(STATIC, site / "static")
    (site / "sw.js").write_text((STATIC / "sw.js").read_text().replace(
        "__CACHE_VERSION__", "generated-design-shell"))
    shutil.copyfile(STATIC / "manifest.webmanifest", site / "manifest.webmanifest")
    for route in ("index.html", "upload", "processing"):
        html = render(path="/" if route == "index.html" else "/" + route)
        (site / route).write_text(html)
    (site / "connections").write_text(render_connections())
    (site / "generated.css").write_text(".generated-offline{min-height:48px}")
    # A page-owned stylesheet was not navigated to before install. It must be
    # discovered from the cached document, not rescued by the HTTP cache.
    processing = (site / "processing").read_text().replace("</head>",
        '<link rel="stylesheet" href="/static/generated.css"></head>')
    (site / "processing").write_text(processing)
    shutil.copyfile(site / "generated.css", site / "static/generated.css")
    proof = Path(os.environ.get("DESIGN_SHELL_PROOF", str(tmp_path / "proof")))
    proof.mkdir(parents=True, exist_ok=True)
    for route in ("index.html", "upload", "processing", "connections"):
        shutil.copyfile(site / route, proof / (route + ".html"))
    chrome = os.environ.get("CHROMIUM_BIN") or shutil.which("chromium")
    if not chrome:
        candidate = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        chrome = str(candidate) if candidate.is_file() else None
    assert chrome, "Set CHROMIUM_BIN for actual shell geometry and offline checks"
    node = shutil.which("node")
    assert node
    environment = {"PATH": os.environ.get("PATH", ""), "TMPDIR": str(tmp_path),
                   "CHROMIUM_BIN": chrome}
    process = subprocess.Popen([node, str(ROOT / "tests/js/design_shell.test.cjs"),
                                str(site), str(tmp_path / "chrome"), str(proof)],
                               env=environment, text=True, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, start_new_session=True)
    try:
        stdout, stderr = process.communicate(timeout=120)
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=5)
        raise
    finally:
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()
    assert process.returncode == 0, stdout + stderr
    receipt = json.loads((proof / "browser-report.json").read_text())
    assert receipt["offline"] is True
    assert receipt["cleanup"] is True
    assert len(receipt["renders"]) == 12


def _activity_journey(tmp_path, mode):
    environment = {key: os.environ[key] for key in ("PATH", "CHROMIUM_BIN") if key in os.environ}
    environment.update(TMPDIR=str(tmp_path), WORKSPACE_TIMEOUT_MS="120000")
    result = subprocess.run(
        ["node", "tests/browser/workspace_ui.cjs", mode], cwd=ROOT,
        env=environment, capture_output=True, text=True, timeout=150,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    proof, = tmp_path.glob("workspace-ui-*/artifacts")
    cleanup = json.loads((proof / "cleanup.json").read_text())
    assert cleanup["serverGroupGone"] and cleanup["chromeGroupGone"] and not cleanup["timedOut"]
    journey, = json.loads((proof / "workspace-interactions.json").read_text())
    assert {(case["width"], case["appearance"]) for case in journey["results"]} == {
        (390, "light"), (1440, "dark"),
    }
    return journey


def test_activity_motion_and_recovery_in_chromium(tmp_path):
    """Real controls, neighboring rows, held requests, history and reduced motion."""
    journey = _activity_journey(tmp_path, "--motion-only")
    assert journey["restored"] and journey["noScript"]


def test_activity_private_review_and_replay_in_chromium(tmp_path):
    journey = _activity_journey(tmp_path, "--transaction-first-only")
    review = journey["privateView"]
    assert review["apply"] and review["undo"] and review["noQueryInRequests"]


def test_activity_detail_belongs_to_its_row_in_chromium(tmp_path):
    from tests.test_budget_phone_browser import _browser
    from tools.sandbox.runner import launch_sandbox

    with launch_sandbox('household-v1') as run, _browser(tmp_path) as tab:
        month = run.fixture.month
        market = f"#transaction-{run.fixture.ids.transactions['market']}"
        tab.call('Emulation.setDeviceMetricsOverride', width=1200, height=900, deviceScaleFactor=1, mobile=False)
        tab.call('Page.navigate', url=f'{run.origin}/recon?month={month}')
        tab.until("document.readyState === 'complete' && !!document.querySelector('.evidence-candidates button')")
        assert tab.evaluate('''(() => {
            const button = document.querySelector('.evidence-candidates button');
            const row = button.closest('tr');
            const rect = button.getBoundingClientRect();
            const range = document.createRange();
            range.selectNodeContents(row.querySelector('[data-label="Description"]'));
            const text = range.getBoundingClientRect();
            return Math.abs(text.y + text.height/2 - rect.y - rect.height/2) < 2 &&
                Math.abs(row.getBoundingClientRect().right - rect.right) < 1;
        })()''')
        tab.call('Page.navigate', url=f'{run.origin}/activity?month={month}')
        tab.until(f"document.readyState === 'complete' && !!document.querySelector('{market}')")
        tab.click(f"document.querySelector('{market} summary')")
        tab.until(f"document.querySelector('{market}').open")
        for width in (1200, 320, 390, 768, 1099, 1100, 1101, 1440):
            tab.call('Emulation.setDeviceMetricsOverride', width=width, height=900, deviceScaleFactor=1, mobile=width < 600)
            for theme in ('dark', 'light'):
                tab.call('Emulation.setEmulatedMedia', features=[{'name': 'prefers-color-scheme', 'value': theme}])
                tab.until(f"document.documentElement.dataset.bsTheme === '{theme}'")
                tab.until('''new Promise(resolve => requestAnimationFrame(() => resolve(
                    !document.querySelector('.tx-row[open]').getAnimations({subtree:true})
                        .some(a => a.effect.getTiming().iterations !== Infinity)
                )))''')
                issues = tab.evaluate('''(() => {
                    const row = document.querySelector('.tx-row[open]');
                    const summary = row.querySelector('summary'), detail = row.querySelector('.tx-evidence');
                    const rect = n => n.getBoundingClientRect(), style = n => getComputedStyle(n);
                    const bg = n => style(n).backgroundColor;
                    const failures = [];
                    if (bg(detail) === bg(summary) || bg(detail) === bg(document.body)) failures.push('disclosure surface');
                    const quick = row.nextElementSibling.querySelector('button');
                    if (innerWidth < 1100 && (rect(quick).y < rect(summary).bottom || rect(quick).bottom > rect(detail).y))
                        failures.push('review outside summary');
                    for (const chevron of document.querySelectorAll('.tx-chevron')) {
                        const icon = rect(chevron), amount = rect(chevron.previousElementSibling);
                        if (icon.height > 16 || Math.abs(icon.y + icon.height/2 - amount.y - amount.height/2) > 1)
                            failures.push('chevron');
                    }
                    if (document.documentElement.scrollWidth > innerWidth) failures.push('overflow');
                    const wrong = detail.querySelector('button[value="wrong"]');
                    const danger = style(document.documentElement).getPropertyValue('--danger').trim();
                    const red = `rgb(${danger.slice(1).match(/../g).map(x=>parseInt(x,16)).join(', ')})`;
                    if (bg(wrong) !== red || style(wrong).color !== bg(document.body)) failures.push('danger fill');
                    for (const n of [...detail.querySelectorAll('.fn-actions :is(a,button)'),
                                     ...row.nextElementSibling.querySelectorAll('button'),
                                     document.querySelector('.activity-modes [aria-current]')]) {
                        if (style(n).textDecorationLine !== 'none' || !parseFloat(style(n).borderWidth) ||
                            rect(n).height < 48 || rect(n).width < 48) failures.push(n.innerText);
                    }
                    const original = detail.querySelector('.tx-originals a');
                    if (style(original).textDecorationLine !== 'underline') failures.push('file link');
                    if (innerWidth >= 1100) {
                        const filters = rect(document.querySelector('.tx-filter-details summary'));
                        const saved = rect(document.querySelector('#saved-views summary'));
                        if (Math.abs(filters.y-saved.y) > 1 || saved.x-filters.right !== 8) failures.push('filter grouping');
                        const cols = [...document.querySelector('.tx-head').children].map(rect);
                        const near = (a,b) => Math.abs(a-b) < 1;
                        const mid = n => rect(n).y + rect(n).height/2;
                        const checked = new Set();
                        for (const n of document.querySelectorAll('.tx-summary')) {
                            if (![...n.children].every((cell,i) => near(rect(cell).x,cols[i].x))) failures.push('summary');
                            const actions = n.closest('details').nextElementSibling;
                            if (!actions?.matches('.activity-row-actions')) continue;
                            for (const button of actions.querySelectorAll('button')) {
                                checked.add(n.closest('details').open);
                                if (rect(button).x < rect(n).right || Math.abs(mid(button)-mid(n)) >= 2)
                                    failures.push('off-row ' + button.innerText);
                            }
                        }
                        if (checked.size !== 2) failures.push('missing open or closed review controls');
                        for (const n of detail.querySelectorAll('dt')) {
                            if (!cols.some(c => near(c.x,rect(n).x))) failures.push(n.innerText);
                        }
                        for (const n of [original, detail.querySelector('h3'), detail.querySelector('.fn-actions a')]) {
                            if (!near(rect(n).x,cols[1].x)) failures.push('inset: ' + n.innerText);
                        }
                    }
                    return failures;
                })()''')
                assert not issues, (width, theme, issues)


def test_household_month_from_home_through_recovery_and_cash_selection(seed, reader, tmp_path):
    from tests.test_budget_phone_browser import _browser
    from tests.test_goal_preview_browser import _server
    from tests.test_upload_ack_browser import _press

    seed.january_sources()
    seed.finish_january()
    seed.february_sources()
    seed.payment_arrives()
    aid = seed.accounts['A']
    with _server() as origin, _browser(tmp_path) as tab, reader() as client:
        tab.call('Network.enable')
        tab.call('Runtime.enable')
        tab.call('Emulation.setDeviceMetricsOverride', width=390, height=844, deviceScaleFactor=1, mobile=True)
        tab.call('Emulation.setTouchEmulationEnabled', enabled=True)

        def touch(selector):
            tab.evaluate(f'document.querySelector({selector!r}).scrollIntoView({{block:"center",behavior:"instant"}})')
            _press(tab, selector, True)

        def check_rows(month, metric, **scope):
            data = client.get('/api/finance/month', params={'month':month, 'metric':metric, **scope})
            assert data.status_code == 200
            expected = data.json()
            tab.until(f'location.search.includes({expected["revision"]!r}) && document.readyState==="complete" && '
                      'document.querySelectorAll("[data-month-row]").length>0')
            actual = tab.evaluate('Array.from(document.querySelectorAll("[data-month-row]"), n=>Number(n.dataset.monthRow))')
            assert actual == [row['id'] for row in expected['rows']]
            assert sum(row['contribution_cents'] for row in expected['rows']) == expected['figures'][metric]['cents']
            assert tab.evaluate('document.documentElement.scrollWidth <= innerWidth')

        entry = '#spending a[href^="/month?"]'
        tab.call('Page.navigate', url=origin+'/?month=2026-02')
        tab.until(f'document.readyState==="complete" && !!document.querySelector({entry!r})')
        touch(entry)
        tab.until('document.readyState==="complete" && !!document.querySelector(".month-gap")')
        assert '$1,292.00' in tab.evaluate('document.body.innerText')
        seed.finish_february()
        touch('[data-figure=net_spending]')
        tab.until('document.querySelector("[role=alert]")?.innerText.includes("changed")')
        touch('[role=alert] + a')
        tab.until('document.readyState==="complete" && !!document.querySelector(".month-overview")')
        assert '$1,232.00' in tab.evaluate('document.body.innerText') and not tab.evaluate('!!document.querySelector(".month-gap")')
        touch('[data-figure=bridge]')
        check_rows('2026-02','bridge')
        touch('.month-entry > summary')
        tab.until('document.querySelector(".month-entry[open]")?.innerText.includes("Source details")')
        assert tab.evaluate('!!document.querySelector(".month-entry[open] a[href*=original]")')
        tab.evaluate('document.getElementById("home-month").focus()')
        for kind in ('keyDown', 'keyUp'):
            tab.call('Input.dispatchKeyEvent',type=kind,key='ArrowDown',code='ArrowDown',windowsVirtualKeyCode=40)
        tab.until('document.getElementById("home-month").value==="2026-01" && !document.querySelector(".home-month button").hidden')
        touch('.home-month button')
        tab.until('location.search==="?month=2026-01" && document.readyState==="complete"')
        touch('#balances > summary')
        touch(f'#balances input[value="{seed.accounts["S"]}"]')
        touch('#balances button[type=submit]')
        tab.until('location.hash==="#balances" && document.readyState==="complete" && document.querySelector("#balances")?.open')
        assert '$1,715.00' in tab.evaluate('document.body.innerText')
        selector = f'[data-figure=cash_out_{aid}]'
        tab.evaluate(f'document.querySelector({selector!r}).focus()')
        assert tab.evaluate(f'document.activeElement.matches({selector!r})')
        for kind in ('keyDown', 'keyUp'):
            tab.call('Input.dispatchKeyEvent',type=kind,key='Enter',code='Enter',windowsVirtualKeyCode=13)
        check_rows('2026-01', f'cash_out_{aid}', cash_account=aid)
        tab.evaluate('document.getElementById("home-month").focus()')
        for kind in ('keyDown', 'keyUp'):
            tab.call('Input.dispatchKeyEvent', type=kind, key='ArrowUp', code='ArrowUp', windowsVirtualKeyCode=38)
        tab.until('document.getElementById("home-month").value==="2026-02" && !document.querySelector(".home-month button").hidden')
        for kind in ('keyDown', 'keyUp'):
            tab.call('Input.dispatchKeyEvent', type=kind, key='Enter', code='Enter', windowsVirtualKeyCode=13)
        tab.until('location.search.includes("month=2026-02") && document.readyState==="complete"')
        assert tab.evaluate('location.search') == f'?month=2026-02&cash_account={aid}'
        assert '$1,230.00' in tab.evaluate('document.body.innerText')
        requests = [e['params']['request'] for e in tab.events if e['method']=='Network.requestWillBeSent']
        assert all(r['method']=='GET' and r['url'].startswith(origin+'/') for r in requests if r['url'].startswith(('http:', 'https:')))
        assert not any(e['method']=='Runtime.exceptionThrown' for e in tab.events)
