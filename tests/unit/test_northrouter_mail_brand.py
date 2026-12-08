"""Customer email carries the North Router brand, never Otari's or Mozilla's.

A fork-only check: upstream's templates and subjects say "Otari", so an upstream
sync that adds or rewords a customer email would otherwise ship that brand
without failing anything. Operator-only mail (health alerts, the Settings test
message) is deliberately left in upstream's words.
"""

import ast
import re
from importlib import resources
from pathlib import Path

import pytest

import gateway
from gateway.services.mail.templates import MARK_PATH

# Sent to deployment operators only, so they keep upstream's wording.
_OPERATOR_TEMPLATES = frozenset({"health_alert", "model_unavailable", "mail_test"})
_OPERATOR_MODULES = frozenset({"services/health_checks/_alerts.py", "api/routes/mail.py"})

# The licensed typefaces' family and file names are CSS identifiers, not visible text.
_FONT_NAMES = re.compile(r"Mozilla ?(Text|Headline)(Italic)?( Fallback)?")
_UPSTREAM_BRAND = re.compile(r"otari|mozilla", re.IGNORECASE)
# Every teal in upstream's dashboard theme (web/src/styles/globals.css), light and dark.
_UPSTREAM_ACCENTS = re.compile(
    r"#(00808a|0098a4|00747e|00848f|00717a|005b63|006d76|005b62|00626a|00acba|00c1d0)",
    re.IGNORECASE,
)

_GATEWAY_ROOT = Path(gateway.__file__).parent

# What the scans find today. A sync may add to either set, but one that moves a
# message out of reach of the scan fails here instead of passing unchecked.
_KNOWN_TEMPLATES = frozenset(
    {
        "_layout",
        "account_exists",
        "invitation",
        "mcp_server_request",
        "mcp_server_request_decided",
        "organization_invitation",
        "password_reset",
        "password_reset_with_hint",
        "sign_in_changed",
        "verify_email",
    }
)
_KNOWN_MODULES = frozenset(
    {
        "services/identity/_sign_in_notices.py",
        "services/mail/mailer.py",
        "services/mail/templates.py",
        "services/organizations/_invitation_email.py",
        "services/tenancy/invitation_email.py",
        "services/tenancy/password_reset_email.py",
        "services/tenancy/verification_email.py",
        "services/tools/_mcp_server_requests.py",
    }
)


def _customer_templates() -> list[str]:
    folder = resources.files("gateway").joinpath("templates/email")
    names = sorted(entry.name for entry in folder.iterdir() if entry.name.endswith((".html", ".txt")))
    return [name for name in names if name.rsplit(".", 1)[0] not in _OPERATOR_TEMPLATES]


def _email_modules() -> list[str]:
    """Every module that renders or sends a templated message, operator-only ones aside."""
    found = []
    for path in sorted(_GATEWAY_ROOT.rglob("*.py")):
        relative = path.relative_to(_GATEWAY_ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        if relative not in _OPERATOR_MODULES and ("render_email(" in source or "send_template(" in source):
            found.append(relative)
    return found


def _strings_outside_docstrings(source: str) -> list[tuple[int, str]]:
    tree = ast.parse(source)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
    ]


def test_the_customer_templates_are_all_found() -> None:
    names = {name.rsplit(".", 1)[0] for name in _customer_templates()}
    assert names >= _KNOWN_TEMPLATES


@pytest.mark.parametrize("name", _customer_templates())
def test_a_customer_template_names_no_upstream_brand(name: str) -> None:
    text = resources.files("gateway").joinpath(f"templates/email/{name}").read_text(encoding="utf-8")
    visible = _FONT_NAMES.sub("", text)
    assert _UPSTREAM_BRAND.findall(visible) == [], f"{name} still names Otari or Mozilla"
    assert _UPSTREAM_ACCENTS.findall(text) == [], f"{name} still uses an Otari accent color"


@pytest.mark.parametrize("name", ["_layout.html", "_layout.txt"])
def test_every_customer_message_is_signed_north_router(name: str) -> None:
    text = resources.files("gateway").joinpath(f"templates/email/{name}").read_text(encoding="utf-8")
    assert "North Router" in text


def test_the_email_modules_are_all_found() -> None:
    assert set(_email_modules()) >= _KNOWN_MODULES


@pytest.mark.parametrize("module", _email_modules())
def test_a_customer_email_subject_or_wording_names_no_upstream_brand(module: str) -> None:
    source = (_GATEWAY_ROOT / module).read_text(encoding="utf-8")
    offending = [
        (line, value)
        for line, value in _strings_outside_docstrings(source)
        if _UPSTREAM_BRAND.search(_FONT_NAMES.sub("", value)) or _UPSTREAM_ACCENTS.search(value)
    ]
    assert offending == [], f"{module} still names Otari or Mozilla, or uses an Otari accent color: {offending}"


def test_the_email_mark_is_north_router_s() -> None:
    # Upstream's value, pwa/icon-192.png, still exists, so a sync that restores
    # it would put Otari's icon on every message without failing anything else.
    assert MARK_PATH == "email-mark.png"
