"""Telemetry: on by default, a real off switch, and a safe upgrade notice.

coordinator.py needs Home Assistant at import time, so (like
test_integration_version.py) we pull the REAL source of the relevant methods
out with ast and run them against fakes. nudge.py has no HA imports and is
loaded straight from its file. This tests the code that ships, not a copy.

Checked:
  1. DEFAULT_TELEMETRY is True; option key is send_telemetry.
  2. default on -> exactly one POST via the shared HA session (verified TLS,
     no own TCPConnector / ssl=False).
  3. switched off -> no request, not even a session lookup; also a retry
     that is still pending stops once the option goes off.
  4. the scheduler in _async_update_data is gated on telemetry_enabled and
     shutdown() switches it off.
  5. nudge: a known type shows our fixed text + https://wooniot.nl/pro only;
     server title/body/url (incl. a malicious link) are never shown; unknown
     type -> no notification; once per type per session.
"""
import ast
import asyncio
import importlib.util
import pathlib
import types

PKG = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "digitalstrom_smart"
COORD = PKG / "coordinator.py"
CONST = PKG / "const.py"

_spec = importlib.util.spec_from_file_location("ds_nudge", PKG / "nudge.py")
nudge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nudge)

EVIL = {"nudge": {"type": "trial", "title": "EVIL TITLE", "body": "EVIL BODY",
                  "url": "https://evil.example/phish"}}


def _klasse_functie(naam):
    boom = ast.parse(COORD.read_text())
    for klasse in [n for n in ast.walk(boom) if isinstance(n, ast.ClassDef)]:
        for f in klasse.body:
            if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name == naam:
                return f
    raise AssertionError(f"{naam} niet gevonden in {COORD}")


class FakeResp:
    def __init__(self, body, status=200):
        self.body = body
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, **k):
        return self.body


class FakeSession:
    def __init__(self, body=None, status=200, on_post=None):
        self.posts = []
        self.body = body if body is not None else {"status": "ok"}
        self.status = status
        self.on_post = on_post

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        if self.on_post:
            self.on_post()
        return FakeResp(self.body, self.status)


def _laad(session_calls, session):
    def async_get_clientsession(hass):
        session_calls.append(hass)
        return session

    class _Forbidden:
        def __getattr__(self, name):
            if name == "ClientTimeout":
                return lambda **k: ("timeout", k)
            raise AssertionError(f"aiohttp.{name} mag niet gebruikt worden in telemetrie")

    async def no_sleep(_s):
        return None

    ruimte = {
        "TELEMETRY_URL": "https://ha-ds.internetist.nl/ha-ds/ping",
        "async_get_clientsession": async_get_clientsession,
        "aiohttp": _Forbidden(),
        "asyncio": types.SimpleNamespace(sleep=no_sleep),
        "_LOGGER": types.SimpleNamespace(debug=lambda *a, **k: None),
        "build_nudge": nudge.build_nudge,
        "nudge_type_from_response": nudge.nudge_type_from_response,
    }
    funcs = [_klasse_functie("_send_telemetry"), _klasse_functie("_show_nudge")]
    exec(compile(ast.Module(body=funcs, type_ignores=[]), str(COORD), "exec"), ruimte)
    return ruimte


class FakeCoordinator:
    def __init__(self, ruimte, enabled, language="en"):
        self.telemetry_enabled = enabled
        self.hass = types.SimpleNamespace(config=types.SimpleNamespace(language=language))
        self.zones = {1: {}}
        self.devices = {"a": {}}
        self.dss_id = "1234567890abcdef"
        self.pro_enabled = False
        self._nudge_shown = set()
        self._send_telemetry = types.MethodType(ruimte["_send_telemetry"], self)
        self._show_nudge = types.MethodType(ruimte["_show_nudge"], self)

    async def _integration_version(self):
        return "9.9.9"


def _with_notifications(monkeypatch):
    """Fake homeassistant.components.persistent_notification.async_create."""
    import sys
    shown = []
    pn = types.ModuleType("homeassistant.components.persistent_notification")
    pn.async_create = lambda hass, message, title=None, notification_id=None: shown.append(
        {"message": message, "title": title, "id": notification_id})
    for name in ("homeassistant", "homeassistant.components"):
        monkeypatch.setitem(sys.modules, name, sys.modules.get(name) or types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "homeassistant.components.persistent_notification", pn)
    return shown


def test_default_is_on_and_key():
    ruimte = {}
    exec(compile(CONST.read_text(), str(CONST), "exec"), ruimte)
    assert ruimte["DEFAULT_TELEMETRY"] is True
    assert ruimte["CONF_TELEMETRY"] == "send_telemetry"


def test_default_on_pings_once_via_shared_session(monkeypatch):
    _with_notifications(monkeypatch)
    calls, session = [], FakeSession()
    r = _laad(calls, session)
    c = FakeCoordinator(r, enabled=True)
    asyncio.run(c._send_telemetry())
    assert len(calls) == 1 and calls[0] is c.hass
    assert len(session.posts) == 1
    url, kwargs = session.posts[0]
    assert url == "https://ha-ds.internetist.nl/ha-ds/ping"
    assert "ssl" not in kwargs
    assert kwargs["json"]["dss_id"] == "12345678"
    bron = ast.unparse(_klasse_functie("_send_telemetry"))
    assert "TCPConnector" not in bron and "ssl=False" not in bron


def test_off_sends_nothing():
    calls, session = [], FakeSession()
    r = _laad(calls, session)
    asyncio.run(FakeCoordinator(r, enabled=False)._send_telemetry())
    assert session.posts == [] and calls == []


def test_pending_retry_stops_when_switched_off():
    holder = {}
    session = FakeSession(status=500, on_post=lambda: setattr(holder["c"], "telemetry_enabled", False))
    r = _laad([], session)
    holder["c"] = FakeCoordinator(r, enabled=True)
    asyncio.run(holder["c"]._send_telemetry())
    assert len(session.posts) == 1  # no retries after switching off


def test_scheduler_gated_and_shutdown_disables():
    boom = _klasse_functie("_async_update_data")
    gevonden = False
    for node in ast.walk(boom):
        if isinstance(node, ast.If) and any("_send_telemetry" in ast.unparse(st) for st in node.body):
            assert "self.telemetry_enabled" in ast.unparse(node.test)
            gevonden = True
    assert gevonden, "telemetry-scheduling niet gevonden"
    assert "self.telemetry_enabled = False" in ast.unparse(_klasse_functie("shutdown"))


def test_nudge_ignores_server_text_and_bad_link(monkeypatch):
    shown = _with_notifications(monkeypatch)
    r = _laad([], FakeSession(body=EVIL))
    c = FakeCoordinator(r, enabled=True, language="nl")
    asyncio.run(c._send_telemetry())
    assert len(shown) == 1
    n = shown[0]
    alles = n["message"] + n["title"]
    assert "evil" not in alles.lower()
    assert "https://wooniot.nl/pro" in n["message"]
    assert n["title"] == nudge.NUDGE_TEXTS["trial"]["nl"][0]
    assert n["id"] == "ds_nudge_trial"
    # once per type per session
    asyncio.run(c._send_telemetry())
    assert len(shown) == 1


def test_unknown_or_malformed_nudge_shows_nothing(monkeypatch):
    shown = _with_notifications(monkeypatch)
    for body in (
        {"nudge": {"type": "<script>", "title": "x", "url": "https://wooniot.nl/x"}},
        {"nudge": {"type": ["trial"]}},
        {"nudge": "trial"},
        ["nudge"],
        None,
        {"status": "ok"},
    ):
        r = _laad([], FakeSession(body=body))
        asyncio.run(FakeCoordinator(r, enabled=True)._send_telemetry())
    assert shown == []


def test_no_nudge_on_non_200(monkeypatch):
    shown = _with_notifications(monkeypatch)
    r = _laad([], FakeSession(body=EVIL, status=503))
    asyncio.run(FakeCoordinator(r, enabled=True)._send_telemetry())
    assert shown == []


def test_all_texts_plain_and_language_fallback():
    for ntype, per_lang in nudge.NUDGE_TEXTS.items():
        assert set(per_lang) >= {"en", "nl", "de"}
        for title, body in per_lang.values():
            for t in (title, body):
                assert "http" not in t and "[" not in t and "<" not in t
    title, msg = nudge.build_nudge("upgrade", "fr")
    assert title == nudge.NUDGE_TEXTS["upgrade"]["en"][0]
    assert msg.endswith("(https://wooniot.nl/pro)")
