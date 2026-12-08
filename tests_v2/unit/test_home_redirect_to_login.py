"""The site's address opens on the sign-in page (HOME_REDIRECT_TO_LOGIN).

Before 2.4.3, / showed the public landing page to a visitor who is not signed
in. A client asked for the sign-in page there instead. From 2.4.3 that is the
default (james, 2026-12-08); HOME_REDIRECT_TO_LOGIN=false brings the landing
page back. It only changes what a signed-out visitor gets.

What is pinned here (no live services needed):

1. Absent, or set to a yes: a signed-out visitor is redirected to sign-in.
2. Set to anything that is not a yes: the landing page, as before 2.4.3.
3. Either way, a signed-in user goes where they always did (dashboard, or The
   Agent when Agent Mode sends them there). This is what a redirect rule in
   the web server could not do, and why the setting lives in the app.
4. Logout lands on the sign-in page, so that page carries the same hidden
   frame as the landing page: a classic Logout still ends The Agent in that
   browser.

Runs standalone (python test_home_redirect_to_login.py) or under pytest, in
either env. Force-add to git (gitignore hides test*.py).
"""
import ast
import os
import sys
from unittest import mock

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
APP_PY = os.path.join(APP_ROOT, "app.py")
LOGIN_HTML = os.path.join(APP_ROOT, "templates", "login.html")
LANDING_HTML = os.path.join(APP_ROOT, "templates", "landing.html")

SETTING = "HOME_REDIRECT_TO_LOGIN"


def _home(env=None, signed_in=False, role=1, args=None, session=None):
    """Run the main app's home() and home_goes_to_login() (lifted from app.py,
    the route decorator dropped) against fakes: app.py itself cannot be
    imported here. Returns what the route answers with: 'redirect:/<endpoint>'
    or 'page:<template>'."""
    with open(APP_PY, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    wanted = ("home_goes_to_login", "home")
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    assert [f.name for f in fns] == list(wanted), "both functions must exist, helper first"
    for fn in fns:
        fn.decorator_list = []

    environ = {k: v for k, v in os.environ.items() if k != SETTING
               and not k.startswith(("THE_AGENT_", "AGENT_ALLOW_"))}
    environ.update(env or {})
    fake_os = mock.Mock()
    fake_os.getenv = lambda key, default=None: environ.get(key, default)

    ns = {
        "os": fake_os,
        "uuid": mock.Mock(uuid4=lambda: "sid"),
        "session": {} if session is None else session,
        "request": mock.Mock(args=args or {}),
        "current_user": mock.Mock(is_authenticated=signed_in, role=role),
        "redirect": lambda url: "redirect:" + url,
        "url_for": lambda name, **kw: "/" + name,
        "render_template": lambda name, **kw: "page:" + name,
        "app": mock.Mock(),
        "logger": mock.Mock(),
        "print": lambda *a, **k: None,
    }
    exec(compile(ast.Module(body=fns, type_ignores=[]), APP_PY, "exec"), ns)
    return ns["home"]()


# ------------------------------------------------------------------- on by default
def test_without_the_setting_a_signed_out_visitor_goes_to_the_sign_in_page():
    assert _home() == "redirect:/login"


def test_a_yes_keeps_it_on():
    for value in ("true", "True", "TRUE", " true ", "1", "yes", "on"):
        assert _home({SETTING: value}) == "redirect:/login", repr(value)


def test_the_classic_link_still_goes_to_sign_in_and_keeps_the_choice():
    session = {}
    assert _home(args={"classic": "1"}, session=session) == "redirect:/login"
    assert session.get("classic_mode") is True


# ------------------------------------------------------------------- switched off
def test_switched_off_a_signed_out_visitor_gets_the_landing_page():
    for value in ("false", "False", " FALSE ", "0", "no", "off"):
        assert _home({SETTING: value}) == "page:landing.html", repr(value)


def test_anything_that_is_not_a_yes_counts_as_off():
    # An empty or mistyped value is someone trying to turn it off, and the
    # landing page is the behaviour every earlier version had.
    for value in ("", "  ", "login", "/login", "disabled"):
        assert _home({SETTING: value}) == "page:landing.html", repr(value)


# ------------------------------------------------- signed-in users are not affected
def test_a_signed_in_user_goes_to_the_dashboard_either_way():
    for env in ({}, {SETTING: "false"}, {SETTING: "true"}):
        assert _home(env, signed_in=True) == "redirect:/dashboard", env


def test_agent_mode_still_takes_a_developer_to_the_agent_either_way():
    agent_mode = {"THE_AGENT_MODE": "true", "THE_AGENT_ENABLED": "true"}
    for extra in ({}, {SETTING: "false"}, {SETTING: "true"}):
        env = dict(agent_mode, **extra)
        assert _home(env, signed_in=True, role=2) == "redirect:/the_agent_redirect", env
        # a regular user is not taken there unless The Agent is open to everyone
        assert _home(env, signed_in=True, role=1) == "redirect:/dashboard", env


def test_no_loop_between_home_and_sign_in():
    """/login sends a signed-in person to home; home must never send a
    signed-in person back to /login, or the browser goes round forever."""
    for role in (1, 2, 3):
        for agent in ("false", "true"):
            for extra in ({}, {SETTING: "true"}):
                env = dict({"THE_AGENT_MODE": agent, "THE_AGENT_ENABLED": agent}, **extra)
                assert _home(env, signed_in=True, role=role) != "redirect:/login", (role, agent)


# --------------------------------------- Logout still ends The Agent from this page
def _frame_block(path):
    """The hidden frame, from its {% if %} to its {% endif %}."""
    with open(path, encoding="utf-8") as f:
        page = f.read()
    assert page.count("agent_sign_out_page()") == 1, path     # the note is read once per page
    start = page.index("{% if agent_page %}", page.index("{% set agent_page = agent_sign_out_page()"))
    return page[start:page.index("{% endif %}", start)]


def test_the_sign_in_page_carries_the_agent_sign_out_frame():
    block = _frame_block(LOGIN_HTML)
    assert block.index("{% if agent_page %}") < block.index("<iframe")
    assert 'src="{{ agent_page }}"' in block
    assert "display:none" in block and 'aria-hidden="true"' in block
    assert 'sandbox="allow-scripts allow-same-origin"' in block


def test_it_is_the_same_frame_as_the_landing_page():
    def tidy(block):
        return " ".join(block.split())
    assert tidy(_frame_block(LOGIN_HTML)) == tidy(_frame_block(LANDING_HTML))


def test_the_frame_is_inside_the_page_body_block():
    with open(LOGIN_HTML, encoding="utf-8") as f:
        page = f.read()
    assert page.index("agent_sign_out_page()") < page.rindex("{% endblock %}")
    assert page.index("{% block content %}") < page.index("agent_sign_out_page()")


def test_the_sign_in_page_still_renders_where_the_helper_is_not_registered():
    # The sign-in page must never fail over this (it did in a test rendering
    # of the page between 3 and 8 December 2026).
    with open(LOGIN_HTML, encoding="utf-8") as f:
        assert "agent_sign_out_page() if agent_sign_out_page is defined else ''" in f.read()


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print("FAIL", name, "-", repr(e))
    print("failed:", failed)
    sys.exit(1 if failed else 0)
