"""ODBC driver selection (config.py) — regression for the 2026-08 large-Excel
ingest failure.

The legacy 'SQL Server' ODBC driver streams big values through
WRITETEXT/SQLPutData, which SQL Server rejects on RLS-protected tables
(error 7152, surfacing to users as 7125 'partial insert' when large
DocumentPages.full_text values are written). config.py therefore resolves the
driver once at import:

* DATABASE_DRIVER from the environment wins when that driver is installed —
  tolerating the '+'-encoded form that shipped in .env.template
  ('ODBC+Driver+17+for+SQL+Server') and stray {braces};
* otherwise 'ODBC Driver 17 for SQL Server' when installed;
* otherwise the legacy 'SQL Server' driver — a wrong config value or a
  machine without Driver 17 must never lose its DB connections (the fail-safe
  rollout guard).

Every connection string in the app is built by config.build_connection_string
so the choice applies everywhere. pyodbc.drivers is monkeypatched here — no
real driver enumeration and no DB access.
"""
from __future__ import annotations

import pyodbc
import pytest

import config


MODERN = 'ODBC Driver 17 for SQL Server'
LEGACY = 'SQL Server'


def _resolve(monkeypatch, configured, installed):
    if configured is None:
        monkeypatch.delenv('DATABASE_DRIVER', raising=False)
    else:
        monkeypatch.setenv('DATABASE_DRIVER', configured)
    monkeypatch.setattr(pyodbc, 'drivers', lambda: list(installed))
    return config._resolve_db_driver()


# --- normalization -----------------------------------------------------------

@pytest.mark.parametrize('raw, expected', [
    ('ODBC Driver 17 for SQL Server', MODERN),
    ('ODBC+Driver+17+for+SQL+Server', MODERN),          # .env.template legacy form
    ('{ODBC Driver 17 for SQL Server}', MODERN),
    ('  {ODBC+Driver+17+for+SQL+Server}  ', MODERN),
    ('SQL Server', LEGACY),
    ('', ''),
    (None, ''),
])
def test_normalize_db_driver(raw, expected):
    assert config._normalize_db_driver(raw) == expected


# --- resolution --------------------------------------------------------------

def test_unset_prefers_driver_17_when_installed(monkeypatch):
    assert _resolve(monkeypatch, None, [LEGACY, MODERN]) == MODERN


def test_unset_falls_back_to_legacy_without_driver_17(monkeypatch):
    assert _resolve(monkeypatch, None, [LEGACY]) == LEGACY


def test_configured_driver_used_when_installed(monkeypatch):
    assert _resolve(monkeypatch, 'ODBC Driver 18 for SQL Server',
                    [LEGACY, MODERN, 'ODBC Driver 18 for SQL Server']) \
        == 'ODBC Driver 18 for SQL Server'


def test_plus_encoded_configured_value_resolves(monkeypatch):
    assert _resolve(monkeypatch, 'ODBC+Driver+17+for+SQL+Server',
                    [LEGACY, MODERN]) == MODERN


def test_explicit_legacy_opt_out_is_honored(monkeypatch):
    # Setting DATABASE_DRIVER=SQL Server pins the legacy driver even when 17
    # is installed — the escape hatch if Driver 17 misbehaves on a client.
    assert _resolve(monkeypatch, LEGACY, [LEGACY, MODERN]) == LEGACY


def test_bogus_configured_value_never_bricks(monkeypatch, capsys):
    # The rollout guard: an uninstalled driver name is ignored with a warning.
    assert _resolve(monkeypatch, 'Totally Bogus Driver 99',
                    [LEGACY, MODERN]) == MODERN
    assert 'not an installed' in capsys.readouterr().err


def test_bogus_configured_value_without_driver_17(monkeypatch):
    # Client machine without Driver 17 AND a bad config value: legacy driver,
    # exactly the pre-change behavior.
    assert _resolve(monkeypatch, 'Totally Bogus Driver 99', [LEGACY]) == LEGACY


def test_driver_enumeration_failure_keeps_configured_value(monkeypatch):
    def boom():
        raise RuntimeError('driver enumeration failed')
    monkeypatch.setenv('DATABASE_DRIVER', MODERN)
    monkeypatch.setattr(pyodbc, 'drivers', boom)
    assert config._resolve_db_driver() == MODERN


def test_driver_enumeration_failure_defaults_to_legacy(monkeypatch):
    def boom():
        raise RuntimeError('driver enumeration failed')
    monkeypatch.delenv('DATABASE_DRIVER', raising=False)
    monkeypatch.setattr(pyodbc, 'drivers', boom)
    assert config._resolve_db_driver() == LEGACY


def test_case_insensitive_match_returns_installed_casing(monkeypatch):
    assert _resolve(monkeypatch, 'odbc driver 17 for sql server',
                    [LEGACY, MODERN]) == MODERN


# --- the single builder ------------------------------------------------------

def test_build_connection_string_uses_resolved_driver():
    s = config.build_connection_string('srv', 'db', 'user', 'pw')
    assert s == f"DRIVER={{{config.DB_DRIVER}}};SERVER=srv;DATABASE=db;UID=user;PWD=pw"


def test_module_connection_string_matches_builder():
    assert config.CONNECTION_STRING == config.build_connection_string(
        config.DB_SERVER, config.DB_NAME, config.DB_USER, config.DB_PWD)

# --- the driver check after settings load (2026-11-30) ------------------------
# A client's servers had Driver 17 installed but unable to connect from our
# programs; the legacy driver could. Every service chose Driver 17 and died
# with "The driver did not supply an error!". The check opens one connection
# with the chosen driver and moves to the other only when that one connects.

NO_MESSAGE = pyodbc.Error('HY000', 'The driver did not supply an error!')


def _check(monkeypatch, capsys, chosen, installed, working, error=NO_MESSAGE,
           env=None, uid='app_user'):
    """Run config._verify_db_driver with a fake pyodbc. Returns
    (note, drivers tried in order, stderr text)."""
    tried = []

    class _Conn:
        def close(self):
            pass

    def fake_connect(conn_str, timeout=None):
        driver = conn_str.split(';')[0][len('DRIVER={'):-1]
        tried.append(driver)
        assert 'PWD=pw-1' in conn_str and timeout
        if driver in working:
            return _Conn()
        raise error

    monkeypatch.delenv('DB_DRIVER_CHECK', raising=False)
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(pyodbc, 'drivers', lambda: list(installed))
    monkeypatch.setattr(pyodbc, 'connect', fake_connect)
    monkeypatch.setattr(config, 'DB_DRIVER', chosen)
    monkeypatch.setattr(config, 'DB_DRIVER_NOTE', '')
    monkeypatch.setattr(config, 'DATABASE_SERVER', 'SRV01')
    monkeypatch.setattr(config, 'DATABASE_NAME', 'APPDB')
    monkeypatch.setattr(config, 'DATABASE_UID', uid)
    monkeypatch.setattr(config, 'DATABASE_PWD', 'pw-1')
    monkeypatch.setattr(config, 'CONNECTION_STRING',
                        f"DRIVER={{{chosen}}};SERVER=SRV01;DATABASE=APPDB;UID=u;PWD=pw-1")
    note = config._verify_db_driver()
    return note, tried, capsys.readouterr().err


def test_check_is_silent_when_the_chosen_driver_connects(monkeypatch, capsys):
    note, tried, err = _check(monkeypatch, capsys, MODERN, [LEGACY, MODERN],
                              working={MODERN, LEGACY})
    assert (note, tried, err) == ('', [MODERN], '')
    assert config.DB_DRIVER == MODERN


def test_check_moves_to_the_driver_that_connects_and_says_why(monkeypatch, capsys):
    note, tried, err = _check(monkeypatch, capsys, MODERN, [LEGACY, MODERN],
                              working={LEGACY})
    assert tried == [MODERN, LEGACY]
    assert config.DB_DRIVER == LEGACY
    # every later connection string follows, including the prebuilt one
    assert config.build_connection_string('s', 'd', 'u', 'p').startswith(
        f"DRIVER={{{LEGACY}}};")
    assert config.CONNECTION_STRING.startswith(f"DRIVER={{{LEGACY}}};")
    assert 'DATABASE DRIVER CHANGED' in err
    assert f"'{MODERN}': the driver gave no error message at all" in err
    assert f"The driver '{LEGACY}' connects" in err
    assert "server 'SRV01', database 'APPDB', user 'app_user'" in err
    assert 'pw-1' not in err, 'the password must never be printed'
    assert f"DATABASE_DRIVER={LEGACY}" in err
    assert MODERN in note and LEGACY in note
    assert config.DB_DRIVER_NOTE == note


def test_check_moves_from_a_pinned_legacy_driver_to_driver_17(monkeypatch, capsys):
    real = pyodbc.Error('08001', '[08001] SSL Security error (18)')
    note, tried, err = _check(monkeypatch, capsys, LEGACY, [LEGACY, MODERN],
                              working={MODERN}, error=real)
    assert tried == [LEGACY, MODERN]
    assert config.DB_DRIVER == MODERN
    assert 'SSL Security error' in err, "the driver's own words are shown"
    assert 'very large text' not in err


def test_check_changes_nothing_when_no_driver_connects(monkeypatch, capsys):
    real = pyodbc.Error('28000', "[28000] Login failed for user 'app_user'. (18456)")
    note, tried, err = _check(monkeypatch, capsys, MODERN, [LEGACY, MODERN],
                              working=set(), error=real)
    assert tried == [MODERN, LEGACY]
    assert config.DB_DRIVER == MODERN
    assert config.CONNECTION_STRING.startswith(f"DRIVER={{{MODERN}}};")
    assert 'CANNOT CONNECT TO THE DATABASE' in err
    assert err.count('Login failed for user') == 2
    assert 'Nothing was changed' in err and 'pw-1' not in err
    assert note.startswith('no driver could connect')


def test_check_with_only_one_driver_installed_tries_only_that(monkeypatch, capsys):
    note, tried, err = _check(monkeypatch, capsys, LEGACY, [LEGACY], working=set())
    assert tried == [LEGACY]
    assert 'CANNOT CONNECT' in err


def test_check_can_be_switched_off(monkeypatch, capsys):
    note, tried, err = _check(monkeypatch, capsys, MODERN, [LEGACY, MODERN],
                              working={LEGACY}, env={'DB_DRIVER_CHECK': 'false'})
    assert (note, tried, err) == ('', [], '')
    assert config.DB_DRIVER == MODERN


def test_check_is_skipped_without_database_settings(monkeypatch, capsys):
    note, tried, err = _check(monkeypatch, capsys, MODERN, [LEGACY, MODERN],
                              working={LEGACY}, uid='')
    assert (note, tried, err) == ('', [], '')


# --- 'Override applied' must not print secrets --------------------------------

@pytest.mark.parametrize('key, value, shown', [
    ('DATABASE_PWD', 'S3cret!', '***'),
    ('DB_PWD', 'S3cret!', '***'),
    ('OPENAI_API_KEY', 'sk-abc', '***'),
    ('SMTP_PASSWORD', 'x', '***'),
    ('CC_JWT_SECRET', 'x', '***'),
    ('DATABASE_PWD', '', ''),
    ('DATABASE_SERVER', 'SRV01', 'SRV01'),
    ('MAX_CONVERSATION_LENGTH', 10, 10),
    ('CONNECTION_STRING',
     'DRIVER={SQL Server};SERVER=SRV01;DATABASE=APPDB;UID=sa;PWD=S3cret!',
     'DRIVER={SQL Server};SERVER=SRV01;DATABASE=APPDB;UID=sa;PWD=***'),
    ('CONNECTION_STRING', 'Server=s;Password={a;b};Database=d',
     'Server=s;Password=***;Database=d'),
])
def test_override_line_hides_secrets(key, value, shown):
    assert config._override_for_display(key, value) == shown
