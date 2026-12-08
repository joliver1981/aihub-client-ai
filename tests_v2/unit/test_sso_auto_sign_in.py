"""Automatic single sign-on: the sign-in page is skipped when SSO is set up
(SSO_AUTO_SIGN_IN, on by default; james 2026-12-08, asked for by a client).

With one SAML provider switched on, a visitor who is not signed in used to
see the sign-in page and had to click "Sign in with ...". Now the sign-in
page sends them straight to the identity provider. Someone it already knows
lands in AI Hub without seeing a page; anyone else signs in there.

The rules that matter, each pinned below (no live services needed):

1. It happens only when it can work: exactly one SAML provider switched on,
   fully set up, the signature library present, and AI Hub on HTTPS (or
   localhost). Otherwise the sign-in page is shown as before.
2. Local accounts stay reachable: /login?local=1 always shows the page, and
   so does submitting the form.
3. Logout is not undone. The identity provider still knows the person, so
   after a Logout the page stays on screen in that browser until someone
   signs in again.
4. No loops. A browser that was sent to the identity provider automatically
   and comes back still signed out is shown the page, not sent round again;
   so is a browser with a message waiting (a sign-in that could not start).
5. A fault in any of this shows the page. It never takes the form away.

The two notes that hold it back (marker cookie, Logout note) are removed by a
successful sign-in: tests_v2/unit/test_saml_sign_in.py pins that end.

Run under pytest in the aihub2.1 env. Force-add to git (gitignore hides
test*.py).
"""
import ast
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip('flask')
pytest.importorskip('signxml')

from flask import Flask, flash, session  # noqa: E402

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from auth import saml_provider as saml  # noqa: E402
from auth import saml_routes as routes  # noqa: E402

APP_PY = _ROOT / 'app.py'
BASE = 'https://aihub.example.test'
SSO = 'https://login.example.test/tenant/saml2'
SETTING = 'SSO_AUTO_SIGN_IN'
PAGE = 'the sign-in page'


def _provider(pid=7, **config):
    base = {'idp_entity_id': 'https://sts.example.test/tenant/', 'idp_sso_url': SSO,
            'idp_certificates': ['-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----']}
    base.update(config)
    return {'id': pid, 'provider_type': 'saml', 'provider_name': 'Example Corp', 'is_enabled': True,
            'config': base, 'auto_provision': True, 'default_role': 1, 'group_role_mapping': {}}


class _Site:
    """A stand-in for the main app: its /login asks auto_sign_in_response()
    the way app.py does, and the real SAML routes are registered."""

    def __init__(self, monkeypatch, providers=None):
        self.providers = [_provider()] if providers is None else providers
        monkeypatch.delenv(SETTING, raising=False)
        monkeypatch.delenv('USE_REVERSE_PROXY', raising=False)
        monkeypatch.delenv('APP_PUBLIC_BASE_URL', raising=False)
        monkeypatch.setattr(routes, '_enabled_saml_providers', lambda: list(self.providers))
        monkeypatch.setattr(routes, 'saml_provider_config', lambda p: dict(p.get('config') or {}))

        app = Flask('sso_auto_harness')
        app.secret_key = 'unit-test-only'
        app.config.update(TESTING=True)

        @app.route('/login', methods=['GET', 'POST'])
        def login():
            return routes.auto_sign_in_response() or PAGE

        @app.route('/')
        def home():
            return 'home'

        @app.route('/log-out')
        def log_out():
            session[routes.SIGNED_OUT_FLAG] = True      # what app.py's /logout leaves
            return 'logged out'

        @app.route('/leave-a-message')
        def leave_a_message():
            flash('Single sign-on is not fully set up.', 'danger')
            return 'left'

        app.register_blueprint(routes.create_saml_blueprint(db=None, user_class=None, bcrypt_instance=None))
        self.app = app

    def browser(self):
        return self.app.test_client()


@pytest.fixture
def site(monkeypatch):
    return _Site(monkeypatch)


def _sent_to_sso(resp, provider=7, next_=None):
    if resp.status_code != 302:
        return False
    where = urlsplit(resp.headers['Location'])
    query = parse_qs(where.query)
    return (where.path == '/auth/saml/login' and query.get('provider') == [str(provider)]
            and query.get('next') == ([next_] if next_ else None))


def _shows_the_page(resp):
    return resp.status_code == 200 and resp.get_data(as_text=True) == PAGE


def _marker(resp):
    return [c for c in resp.headers.getlist('Set-Cookie') if c.startswith(routes.AUTO_COOKIE + '=')]


# ------------------------------------------------------------- it happens by default
class TestItHappens:
    def test_a_signed_out_visitor_is_sent_to_single_sign_on(self, site):
        resp = site.browser().get('/login', base_url=BASE)
        assert _sent_to_sso(resp)
        assert resp.headers['Cache-Control'] == 'no-store'

    def test_the_page_they_were_after_is_kept(self, site):
        resp = site.browser().get('/login?next=/data_explorer', base_url=BASE)
        assert _sent_to_sso(resp, next_='/data_explorer')

    def test_it_really_reaches_the_identity_provider(self, site):
        browser = site.browser()
        first = browser.get('/login', base_url=BASE)
        second = browser.get(first.headers['Location'], base_url=BASE)
        assert second.status_code == 302
        where = urlsplit(second.headers['Location'])
        assert f'{where.scheme}://{where.netloc}{where.path}' == SSO
        assert 'SAMLRequest' in parse_qs(where.query)

    def test_a_yes_keeps_it_on(self, site, monkeypatch):
        for value in ('true', 'True', ' TRUE ', '1', 'yes', 'on'):
            monkeypatch.setenv(SETTING, value)
            assert _sent_to_sso(site.browser().get('/login', base_url=BASE)), repr(value)

    def test_localhost_over_http_counts_as_it_does_for_the_button(self, site):
        for base in ('http://localhost:5001', 'http://127.0.0.1:5001'):
            assert _sent_to_sso(site.browser().get('/login', base_url=base)), base

    def test_the_published_https_address_counts_behind_a_reverse_proxy(self, site, monkeypatch):
        monkeypatch.setenv('USE_REVERSE_PROXY', 'true')
        monkeypatch.setenv('APP_PUBLIC_BASE_URL', 'https://published.example.test')
        assert _sent_to_sso(site.browser().get('/login', base_url='http://127.0.0.1:5001'))


# ------------------------------------------------------- it can be switched off
class TestSwitchedOff:
    def test_anything_that_is_not_a_yes_shows_the_page(self, site, monkeypatch):
        for value in ('false', 'False', '0', 'no', 'off', '', 'never'):
            monkeypatch.setenv(SETTING, value)
            resp = site.browser().get('/login', base_url=BASE)
            assert _shows_the_page(resp) and not _marker(resp), repr(value)


# --------------------------------------------------- only when it can actually work
class TestOnlyWhenItCanWork:
    def test_no_provider_switched_on(self, monkeypatch):
        site = _Site(monkeypatch, providers=[])
        assert _shows_the_page(site.browser().get('/login', base_url=BASE))

    def test_two_providers_leave_the_choice_to_the_person(self, monkeypatch):
        site = _Site(monkeypatch, providers=[_provider(7), _provider(8)])
        assert _shows_the_page(site.browser().get('/login', base_url=BASE))

    def test_a_provider_that_is_not_fully_set_up(self, monkeypatch):
        for missing in ('idp_entity_id', 'idp_sso_url', 'idp_certificates'):
            site = _Site(monkeypatch, providers=[_provider(**{missing: ''})])
            assert _shows_the_page(site.browser().get('/login', base_url=BASE)), missing

    def test_a_build_without_the_signature_library(self, site, monkeypatch):
        monkeypatch.setattr(saml, 'SIGNXML_AVAILABLE', False)
        assert _shows_the_page(site.browser().get('/login', base_url=BASE))

    def test_plain_http_is_never_sent_there(self, site):
        # the answer would be refused (the attempt cookie needs HTTPS), so the
        # person would land on an error instead of the form
        for base in ('http://aihub.example.test', 'http://10.0.0.7:5001'):
            assert _shows_the_page(site.browser().get('/login', base_url=base)), base


# ------------------------------------------------------ local accounts stay reachable
class TestLocalAccounts:
    def test_local_in_the_address_always_shows_the_page(self, site):
        for query in ('?local=1', '?local', '?local=0', '?next=/x&local=1'):
            resp = site.browser().get('/login' + query, base_url=BASE)
            assert _shows_the_page(resp) and not _marker(resp), query

    def test_submitting_the_form_is_never_redirected(self, site):
        resp = site.browser().post('/login', data={'username': 'admin', 'password': 'x'}, base_url=BASE)
        assert _shows_the_page(resp)


# ----------------------------------------------------------------- Logout is not undone
class TestLogout:
    def test_after_a_logout_the_page_stays_on_screen(self, site):
        browser = site.browser()
        browser.get('/log-out', base_url=BASE)
        for _ in range(3):                               # and on every reload
            resp = browser.get('/login', base_url=BASE)
            assert _shows_the_page(resp) and not _marker(resp)

    def test_another_browser_is_not_held_back_by_it(self, site):
        site.browser().get('/log-out', base_url=BASE)
        assert _sent_to_sso(site.browser().get('/login', base_url=BASE))

    def test_the_main_apps_logout_leaves_that_note_on_both_of_its_ways_out(self):
        tree = ast.parse(APP_PY.read_text(encoding='utf-8'))
        logout = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'logout')
        body = [ast.unparse(stmt) for stmt in logout.body]
        note = next(i for i, line in enumerate(body) if line == f"session['{routes.SIGNED_OUT_FLAG}'] = True")
        first_return = next(i for i, stmt in enumerate(logout.body)
                            if any(isinstance(n, ast.Return) for n in ast.walk(stmt)))
        assert note < first_return

    def test_a_password_sign_in_ends_the_note(self):
        tree = ast.parse(APP_PY.read_text(encoding='utf-8'))
        login = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'login')
        body = ast.unparse(login)
        pop = f"session.pop('{routes.SIGNED_OUT_FLAG}', None)"
        # once on each of the two places a password sign-in succeeds, each before login_user
        assert body.count(pop) == 2 == body.count('login_user(user, remember=form.remember.data)')
        for chunk in body.split('login_user(user, remember=form.remember.data)')[:2]:
            assert pop in chunk[-200:]


# ------------------------------------------------------------------------- no loops
class TestNoLoops:
    def test_the_marker_is_set_for_one_attempt_and_readable_without_https(self, site):
        resp = site.browser().get('/login', base_url=BASE)
        (cookie,) = _marker(resp)
        lowered = cookie.lower()
        assert 'httponly' in lowered and 'samesite=lax' in lowered and 'path=/login' in lowered
        assert f'max-age={routes.STATE_LIFETIME_SECONDS}' in lowered
        # it must survive where a Secure cookie would be dropped, or it could
        # not stop a loop caused by exactly that
        assert 'secure' not in lowered

    def test_coming_back_still_signed_out_shows_the_page(self, site):
        browser = site.browser()
        assert _sent_to_sso(browser.get('/login', base_url=BASE))
        for _ in range(3):
            resp = browser.get('/login', base_url=BASE)
            assert _shows_the_page(resp) and not _marker(resp)

    def test_a_sign_in_that_cannot_start_ends_on_the_page_not_in_a_circle(self, site, monkeypatch):
        def cannot_start(*a, **k):
            raise saml.SamlError('', 'made to fail')
        monkeypatch.setattr(saml, 'build_authn_request', cannot_start)
        browser = site.browser()
        resp = browser.get('/login', base_url=BASE)
        hops = 0
        while resp.status_code == 302:
            hops += 1
            assert hops <= 3, 'redirect loop'
            resp = browser.get(resp.headers['Location'], base_url=BASE)
        assert _shows_the_page(resp) and hops == 2      # /login -> SSO start -> /login

    def test_a_waiting_message_shows_the_page_even_without_the_marker(self, site):
        browser = site.browser()
        browser.get('/leave-a-message', base_url=BASE)
        resp = browser.get('/login', base_url=BASE)
        assert _shows_the_page(resp) and not _marker(resp)


# ------------------------------------------------------------- wiring in the main app
class TestWiring:
    def _functions(self):
        tree = ast.parse(APP_PY.read_text(encoding='utf-8'))
        return {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

    def test_the_sign_in_page_asks_after_the_signed_in_check_and_before_the_form(self):
        body = ast.unparse(self._functions()['login'])
        signed_in = body.index('current_user.is_authenticated')
        ask = body.index('sso_auto_sign_in()')
        form = body.index('LoginForm()')
        assert signed_in < ask < form
        # first-time setup still comes before everything
        assert body.index('needs_initial_setup()') < signed_in

    def test_a_fault_shows_the_page(self):
        fn = self._functions()['sso_auto_sign_in']
        fn.decorator_list = []

        class Boom:
            def __getattr__(self, name):
                raise RuntimeError('single sign-on is broken')

        warnings = []
        ns = {'logger': type('L', (), {'warning': lambda self, m: warnings.append(m)})()}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(APP_PY), 'exec'), ns)
        real = sys.modules['auth.saml_routes']
        sys.modules['auth.saml_routes'] = Boom()
        try:
            assert ns['sso_auto_sign_in']() is None
        finally:
            sys.modules['auth.saml_routes'] = real
        assert warnings

    def test_the_setting_is_on_unless_set_otherwise(self, monkeypatch):
        monkeypatch.delenv(SETTING, raising=False)
        assert routes.auto_sign_in_enabled() is True
        monkeypatch.setenv(SETTING, 'false')
        assert routes.auto_sign_in_enabled() is False
