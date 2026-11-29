"""
Static guard for the dashboard's HTML building.

Catalog, recommendation, review-queue and agent-stream fields come from imported or collected listings,
so app.js must not put any of them into markup unescaped. These tests read the source (no JavaScript
runtime needed). `tests/browser/dashboard_xss_check.js` proves the behaviour in a real browser.
"""

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SOURCE = (Path(__file__).parents[2] / "src/frontend/static/js/app.js").read_text(encoding="utf-8")


def _skip_quoted(src, i):
    quote = src[i]
    i += 1
    while src[i] != quote:
        i += 2 if src[i] == "\\" else 1
    return i + 1


def _skip_regex(src, i):
    i += 1
    in_class = False
    while src[i] != "/" or in_class:
        if src[i] == "\\":
            i += 1
        elif src[i] in "[]":
            in_class = src[i] == "["
        i += 1
    return i + 1


def _scan_code(src, i, templates, closing=None):
    """Walk code from i, collecting template literals. Stops at the unmatched `closing` brace."""
    depth = 0
    last = ""  # last significant character, to tell a regex from a division
    while i < len(src):
        c = src[i]
        if src.startswith("//", i):
            i = src.find("\n", i) % (len(src) + 1)
            continue
        if src.startswith("/*", i):
            i = src.index("*/", i) + 2
            continue
        if c in "'\"":
            i, last = _skip_quoted(src, i), c
            continue
        if c == "`":
            i, last = _scan_template(src, i, templates), c
            continue
        if c == "/" and (not last or last in "(,=:[!&|?{};"):
            i, last = _skip_regex(src, i), "/"
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            if closing and depth == 0:
                return i
            depth -= 1
        if not c.isspace():
            last = c
        i += 1
    return i


def _scan_template(src, i, templates):
    """Parse the template literal starting at i; record (line, literal text, interpolations)."""
    line = src.count("\n", 0, i) + 1
    text, expressions = [], []
    i += 1
    while src[i] != "`":
        if src[i] == "\\":
            i += 2
        elif src.startswith("${", i):
            end = _scan_code(src, i + 2, templates, closing="}")
            expressions.append(src[i + 2 : end].strip())
            i = end + 1
        else:
            text.append(src[i])
            i += 1
    templates.append((line, "".join(text), expressions))
    return i + 1


def _blank_literals(expr):
    """Replace string and template literals (checked separately) with the placeholder S."""
    out, i = [], 0
    while i < len(expr):
        if expr[i] in "'\"":
            i = _skip_quoted(expr, i)
            out.append("S")
        elif expr[i] == "`":
            i = _scan_template(expr, i, [])
            out.append("S")
        else:
            out.append(expr[i])
            i += 1
    return "".join(out)


def _blank_calls(expr, name):
    """Replace every `name(...)` call with S."""
    while (start := expr.find(name + "(")) != -1:
        depth, i = 0, start + len(name)
        while True:
            depth += {"(": 1, ")": -1}.get(expr[i], 0)
            i += 1
            if depth == 0:
                break
        expr = expr[:start] + "S" + expr[i:]
    return expr


# Helpers in app.js that return escaped values or markup. Names ending in Html are covered too.
SAFE_CALLS = (
    "escapeHtml",
    "formatStreamDetails",
    "formatMoney",
    "deliveryText",
    "renderEstimate",
    "renderPriceBreakdown",
)


def is_safe(expr):
    """Safe: escaped values, literals, *Html markup, or a choice/concatenation of only those."""
    reduced = _blank_literals(expr)
    for call in sorted(set(SAFE_CALLS) | set(re.findall(r"\b(\w+Html)\(", reduced)), key=len, reverse=True):
        reduced = _blank_calls(reduced, call)
    reduced = re.sub(r"[\w.]+\.map\(escapeHtml\)\.join\(S\)", "S", reduced)
    term = r"(?:S|\w+Html)"
    value = rf"{term}(?:\s*(?:\+|\|\|)\s*{term})*"
    # The condition of a ternary is never inserted, so it may be any expression.
    return re.fullmatch(rf"(?:[^?]+\?\s*{value}\s*:\s*)?{value}", reduced, re.S) is not None


def html_templates():
    templates = []
    _scan_code(SOURCE, 0, templates)
    return [t for t in templates if re.search(r"</?[a-zA-Z]", t[1])]


def test_checker_rejects_unescaped_values():
    for expr in [
        "item.title",
        "a.title || 'x'",
        "ok ? item.title : ''",
        "'<b>' + item.title",
        "escapeHtml(a) + b",
        "list.map(x => `<li>${x}</li>`).join('')",
        "list.join(', ')",
        "list.map(String).join(', ')",
    ]:
        assert not is_safe(expr), expr
    for expr in [
        "escapeHtml(item.title)",
        "stepsHtml",
        "linksHtml || '<p></p>'",
        "ok ? `<h3>${escapeHtml(a)}</h3>` : ''",
        "formatStreamDetails(step.details)",
        "e.items.map(escapeHtml).join(', ')",
        "rowsHtml(s.history, p => `${escapeHtml(p.at)}`)",
    ]:
        assert is_safe(expr), expr


def test_scanner_finds_the_dashboard_templates():
    assert len(html_templates()) >= 20


def test_every_value_in_an_html_template_is_escaped():
    unsafe = [
        f"line {line}: ${{{expr}}}"
        for line, _, expressions in html_templates()
        for expr in expressions
        if not is_safe(expr)
    ]
    assert not unsafe, "\n".join(unsafe)


def test_html_variables_are_built_from_markup():
    declarations = re.findall(
        r"\b(?:const|let|var)\s+(\w+Html)\s*=\s*([^\n]*\.map\(.*?\.join\(|.*?;[ \t]*\n)", SOURCE, re.S
    )
    assert declarations
    for name, value in declarations:
        # A template (its values are checked above) or fixed strings, never a bare data field.
        assert "`" in value or "'" in value or "escapeHtml" in value, f"{name} = {value}"


def test_inner_html_only_receives_literals():
    assigned = re.findall(r"\.(?:inner|outer)HTML\s*\+?=\s*(\S)", SOURCE)
    assert assigned and set(assigned) <= {"'", "`"}
    assert "insertAdjacentHTML" not in SOURCE
    assert "document.write" not in SOURCE


def test_no_inline_event_handlers_in_generated_markup():
    found = [line for line, text, _ in html_templates() if re.search(r"\son[a-z]+\s*=", text)]
    assert not found, f"inline handlers in templates at lines {found}"


def test_a_failed_analysis_is_shown_to_the_user():
    body = SOURCE[SOURCE.index("async function analyzeSingleSku(") :]
    body = body[: body.index("\n}")]
    assert "if (!res.ok) return" not in body
    assert "renderAnalysisError(sku, err.message)" in body


def test_escape_helper_covers_html_metacharacters():
    body = SOURCE[SOURCE.index("function escapeHtml(") :]
    body = body[: body.index("\n}")]
    for entity in ("&amp;", "&lt;", "&gt;", "&quot;", "&#39;"):
        assert entity in body
