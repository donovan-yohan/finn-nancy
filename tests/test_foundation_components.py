"""Render the shared contracts with the same autoescaping and filters as product pages."""
from __future__ import annotations

import pytest

from app.web.templating import templates


def render(source, **values):
    return templates.env.from_string(
        '{% import "foundation_macros.html" as ui %}' + source
    ).render(**values).strip()


def test_heading_slots_keep_native_actions_and_escape_values():
    html = render("""
        {% call ui.page_header(value, value, 'nancy', attrs, 'fixture', value) %}
          <button name="decision" value="{{ value }}">Apply</button>
        {% endcall %}""", value='"><img>', attrs={
            'id': 'selected-file', 'tabindex': '-1', 'data-month': 'a"b',
            'aria-describedby': 'period', 'onclick': 'bad()',
        })
    assert 'class="fn-page-head fixture"' in html
    assert 'class="fn-role-label" data-fn-role="nancy"' in html
    assert 'id="selected-file"' in html and 'tabindex="-1"' in html
    assert 'data-month="a&#34;b"' in html and 'aria-describedby="period"' in html
    assert 'onclick' not in html and '<img>' not in html
    assert html.count('&lt;img&gt;') == 4
    assert html.index('&lt;img&gt;') < html.index('<h1') < html.index('</h1>')
    assert html.index('</h1>') < html.rindex('&lt;img&gt;', 0, html.index('fn-actions'))
    assert html.index('fn-actions') < html.index('<button')
    plain = render("{{ ui.page_header('History', role='other') }}")
    assert '<h1>History</h1>' in plain and 'fn-actions' not in plain and 'data-fn-role' not in plain


@pytest.mark.parametrize('mode', ['scroll', 'stack'])
def test_table_region_keeps_the_callers_native_table_and_form_owner(mode):
    html = render("""
        {% call ui.table_region(label, mode, 'fixture') %}
          <table class="table"><tbody><tr><td data-label="Amount">
            <input form="review" name="amount">
          </td></tr></tbody></table>
        {% endcall %}""", mode=mode, label='Evidence <rows>')
    assert 'fn-table-wrap' in html and ('fn-table-stack' in html) == (mode == 'stack')
    assert 'fixture' in html and 'role="region"' in html and 'aria-label="Evidence &lt;rows&gt;"' in html
    assert 'tabindex="0"' in html
    assert html.count('<table') == 1 and '<input form="review" name="amount">' in html


def test_field_preserves_the_native_input_and_names_help_and_errors():
    html = render("""
        {% call ui.field('entry', 'Reason', help=value, error=value) %}
          <input id="entry" name="reason" required aria-invalid="true"
                 aria-describedby="entry-help entry-error">
        {% endcall %}
        {{ ui.feedback('result') }}""", value='<note>')
    assert '<label class="form-label" for="entry">Reason</label>' in html
    assert 'id="entry" name="reason" required' in html
    assert 'id="entry-help">&lt;note&gt;' in html
    assert 'id="entry-error" role="alert">&lt;note&gt;' in html
    assert 'data-feedback id="result" role="status" aria-live="polite" tabindex="-1" hidden' in html


def test_exact_money_preserves_cents_and_only_breaks_at_group_boundaries():
    source = '{{ ui.exact_money(cents, currency) }}'
    assert render(source, cents=0, currency='') == '$0.00'
    assert render(source, cents=-123456, currency='CAD') == '-$1,234.56 CAD'
    assert render(source, cents=9007199254740993, currency='<img>') == (
        '$90,<wbr>071,<wbr>992,<wbr>547,<wbr>409.93 &lt;img&gt;'
    )
    assert render('{{ ui.exact_money(123456, wrap=9) }}') == '$1,234.56'
    assert render('{{ ui.exact_money(123456, wrap=8) }}') == '$1,<wbr>234.56'
    assert render('{{ ui.exact_money(none) }}') == '—'
