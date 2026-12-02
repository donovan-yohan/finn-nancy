"""Real Chromium regressions using generated pages; no settings, DB, or providers."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader
from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app/web/static"


@pytest.fixture
def generated_theme_site(tmp_path):
    site = tmp_path / "site"
    (site / "static").mkdir(parents=True)
    # Copy only public UI assets, never configuration, databases, or financial data.
    for name in (
        "theme.js", "capture-store.js", "capture-outbox.js", "htmx.min.js",
        "manifest.webmanifest", "icon-192.png", "icon-512.png", "icon-maskable-512.png",
    ):
        shutil.copyfile(STATIC / name, site / "static" / name)
    shutil.copytree(STATIC / "foundation", site / "static" / "foundation")
    (site / "sw.js").write_text(
        (STATIC / "sw.js").read_text().replace("__CACHE_VERSION__", "generated-theme-regression")
    )
    shutil.copyfile(STATIC / "manifest.webmanifest", site / "manifest.webmanifest")
    templates = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"))
    templates.globals["pending_action_count"] = lambda: 0

    def request(path):
        return Request({"type": "http", "scheme": "http", "path": path,
                        "server": ("testserver", 80), "headers": [], "query_string": b""})

    html = templates.get_template("upload.html").render(
        sandbox_candidate=False, capture_intent="receipt", capture_mode="file",
        proof_run_id="", device_cohort_id="", server_capture_ids=[], active="upload",
        request=request("/upload"),
    )
    # These are generated shell fixtures, not copies of any user's saved pages.
    for name in ("index.html", "upload", "processing"):
        (site / name).write_text(html)
    # Exercise every selector in the two shared workspace focus rules with real
    # keyboard navigation. No accounting/report state is needed for their CSS.
    focus_html = templates.from_string('''{% extends "base.html" %}
      {% block content %}
      <header class="fn-page-head"><h1>Generated keyboard focus fixture</h1></header>
      <div class="period-statement-workspace">
        <section class="fn-section">
          <a id="period-total" class="period-total-link" href="#generated">Generated total</a>
          <a id="period-link" class="link" href="#generated">Generated evidence</a>
          <button id="period-primary" class="btn btn-primary">Generated action</button>
          <label class="form-label">Generated period<select class="form-select" id="period-select"><option>Generated month</option></select></label>
        </section>
      </div>
      <div class="close-workspace">
        <section class="fn-section">
          <button id="close-button" class="btn btn-primary">Generated close</button>
          <a id="close-link" class="link" href="#generated">Generated review</a>
          <label class="form-label">Generated reason<input id="close-input" class="form-control"></label>
          <label class="form-label">Generated decision<select class="form-select" id="close-select"><option>Generated option</option></select></label>
          <details class="fn-disclosure"><summary id="close-summary">Generated history</summary></details>
        </section>
      </div>
      {% endblock %}''').render(sandbox_candidate=False, request=request("/focus"))
    (site / "focus").write_text(focus_html)
    specimen = templates.from_string('''{% extends "base.html" %}
      {% block content %}
      <header class="fn-page-head"><h1>Peer role specimen</h1></header>
      {% for role, title, action, link, amount in [
        ('finn', 'Finn · Recorded facts', 'Confirm match', 'View statement', '−$12.34'),
        ('nancy', 'Nancy · Planning', 'Save goal', 'Review goal plan', '$120.00')
      ] %}
      <section class="fn-section fn-stack">
        <h2 class="fn-role-label" data-fn-role="{{ role }}">{{ title }}</h2>
        <p><span class="fn-money">{{ amount }}</span></p>
        <div class="fn-actions">
          <button class="btn btn-{{ role }}" id="{{ role }}-primary">{{ action }}</button>
          <button class="fn-choice" data-fn-role="{{ role }}" id="{{ role }}-choice" type="button"
                  aria-pressed="false" onclick="this.setAttribute('aria-pressed', this.getAttribute('aria-pressed') === 'false')">Include {{ role }} example</button>
          <a class="fn-link-{{ role }}" id="{{ role }}-link" href="#specimen-notes">{{ link }}</a>
        </div>
      </section>
      {% endfor %}
      <button class="btn btn-primary" id="legacy-primary">Legacy action</button>
      <section class="fn-section fn-stack" id="specimen-notes">
        <div class="fn-editor">
          <div class="fn-field"><label class="form-label" for="peer-notes">Notes</label>
            <input class="form-control" id="peer-notes" value="abcd"></div>
        </div>
        <p class="fn-status" data-kind="warning">Warning: evidence incomplete.</p>
        <p class="fn-status" data-kind="error">Error: no statement selected.</p>
      </section>
      {% endblock %}''').render(sandbox_candidate=False, request=request("/insights"))
    (site / "peer-roles").write_text(specimen)
    return site


def run_browser(site, tmp_path, scenario):
    node = shutil.which("node")
    assert node is not None, "Node is required for shared-theme browser regressions"
    chrome = os.environ.get("CHROMIUM_BIN") or shutil.which("chromium")
    if not chrome:
        mac_chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        chrome = str(mac_chrome) if mac_chrome.is_file() else None
    assert chrome, "Chromium is required; set CHROMIUM_BIN to its executable"
    # --user-data-dir does not cover Linux's launcher or fontconfig caches.
    # Supply generated XDG homes, never the caller's profile. On macOS an
    # artificial HOME breaks Chrome's native services; leave it absent there.
    environment = {"PATH": os.environ.get("PATH", ""), "TMPDIR": str(tmp_path),
                   "CHROMIUM_BIN": chrome}
    homes = [("XDG_CONFIG_HOME", "config"), ("XDG_CACHE_HOME", "cache"),
             ("XDG_DATA_HOME", "data")]
    if sys.platform != "darwin":
        homes.append(("HOME", "home"))
    for variable, name in homes:
        directory = tmp_path / "browser-environment" / name
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        environment[variable] = str(directory)
    command = [node, str(ROOT / "tests/js/test_ui_theme_browser.cjs"),
               str(site), str(tmp_path / "chrome"), scenario]
    if sys.platform == "linux":
        # Each Linux journey owns a private session, just as it owns its profile.
        # dbus-run-session(1) documents this regression-test isolation contract
        # and terminates the bus when Node exits. Never import the caller's bus.
        session = shutil.which("dbus-run-session")
        assert session is not None, "dbus-run-session is required for Linux browser regressions"
        assert shutil.which("dbus-daemon") is not None, "dbus-daemon is required for Linux browser regressions"
        command = [session, "--", *command]
        # run(timeout=...) kills only the wrapper. Own its whole process group
        # so an outer timeout cannot leave Node, Chrome or the private bus alive.
        process = subprocess.Popen(
            command, cwd=tmp_path, env=environment, start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            try:
                stdout, stderr = process.communicate(timeout=60)
            except BaseException as failure:
                try:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired) as cleanup_error:
                    failure.add_note(f"Linux browser-session cleanup failed: {cleanup_error}")
                raise
            result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        finally:
            process.stdout.close()
            process.stderr.close()
    else:
        result = subprocess.run(
            command,
            cwd=tmp_path, env=environment,
            capture_output=True, text=True, timeout=60, check=False,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_first_install_keeps_explicit_theme_and_control_offline_without_http_cache(
    generated_theme_site, tmp_path,
):
    output = run_browser(generated_theme_site, tmp_path, "first-install-offline")
    assert '"themePrecached":true' in output
    assert '"offlineTheme":"dark"' in output
    assert '"serverStopped":true' in output


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_workspace_keyboard_focus_uses_accessible_theme_color(
    generated_theme_site, tmp_path, mode,
):
    output = run_browser(generated_theme_site, tmp_path, "focus-" + mode)
    assert '"keyboardTargets":9' in output

@pytest.mark.parametrize("mode", ["light", "dark"])
@pytest.mark.parametrize("viewport", ["desktop", "phone"])
def test_peer_roles_keep_selection_focus_and_native_entry_independent(
    generated_theme_site, tmp_path, mode, viewport,
):
    output = run_browser(generated_theme_site, tmp_path, f"peer-{mode}-{viewport}")
    assert '"peerRoles":2' in output
    print(output, end="")


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("mix", ["modern", "fallback"])
def test_bootstrap_peer_action_states(generated_theme_site, tmp_path, theme, mix):
    if mix == "fallback":
        # Chromium still parses custom properties containing an unknown function.
        # Rename it in this generated adapter only: both @supports and later
        # color-property substitution then take the real unsupported path.
        adapter = generated_theme_site / "static/foundation/components.css"
        adapter.write_text(adapter.read_text().replace("color-mix(", "unsupported-color-mix("))
    run_browser(generated_theme_site, tmp_path, f"action-{theme}-{mix}")


def test_peer_keyboard_focus_without_page_scripts(generated_theme_site, tmp_path):
    run_browser(generated_theme_site, tmp_path, "no-script")