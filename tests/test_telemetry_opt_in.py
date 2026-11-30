"""Telemetry is opt-in: without an explicit opt-in no request may leave HA.

HACS review hacs/default#6126 (frenck). coordinator.py needs Home Assistant at
import time, so (like test_integration_version.py) we pull the REAL source of
the relevant code out with ast and run it against fakes. This tests the code
that ships, not a copy of it.

Checked:
  1. DEFAULT_TELEMETRY in const.py is False and the option key is new.
  2. _send_telemetry with telemetry_enabled=False makes no HTTP request and
     does not even fetch a client session.
  3. _send_telemetry with telemetry_enabled=True posts once via the shared
     HA client session (no own TCPConnector / ssl=False) and ignores the body
     (no persistent notification).
  4. The scheduler in _async_update_data only creates the telemetry task
     when telemetry_enabled is set.
  5. The coordinator starts with telemetry_enabled = False.
"""
import ast
import asyncio
import pathlib
import types

PKG = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "digitalstrom_smart"
COORD = PKG / "coordinator.py"
CONST = PKG / "const.py"


def _klasse_functie(naam):
    boom = ast.parse(COORD.read_text())
    for klasse in [n for n in ast.walk(boom) if isinstance(n, ast.ClassDef)]:
        for f in klasse.body:
            if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name == naam:
                return f
    raise AssertionError(f"{naam} niet gevonden in {COORD}")


class FakeResp:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, **k):
        return {"nudge": {"type": "x", "title": "evil", "body": "evil", "url": "http://evil"}}


class FakeSession:
    def __init__(self):
        self.posts = []

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        return FakeResp()


def _laad_send_telemetry(session_calls, session):
    def async_get_clientsession(hass):
        session_calls.append(hass)
        return session

    class _Forbidden:
        def __getattr__(self, name):
            if name == "ClientTimeout":
                return lambda **k: ("timeout", k)
            raise AssertionError(f"aiohttp.{name} mag niet gebruikt worden in telemetrie")

    ruimte = {
        "TELEMETRY_URL": "https://ha-ds.internetist.nl/ha-ds/ping",
        "async_get_clientsession": async_get_clientsession,
        "aiohttp": _Forbidden(),
        "asyncio": asyncio,
        "_LOGGER": types.SimpleNamespace(debug=lambda *a, **k: None),
    }
    module = ast.Module(body=[_klasse_functie("_send_telemetry")], type_ignores=[])
    exec(compile(module, str(COORD), "exec"), ruimte)
    return ruimte["_send_telemetry"]


class FakeCoordinator:
    def __init__(self, enabled):
        self.telemetry_enabled = enabled
        self.hass = object()
        self.zones = {1: {}}
        self.devices = {"a": {}}
        self.dss_id = "1234567890abcdef"
        self.pro_enabled = False

    async def _integration_version(self):
        return "9.9.9"


def test_default_is_off_and_key_is_new():
    ruimte = {}
    exec(compile(CONST.read_text(), str(CONST), "exec"), ruimte)
    assert ruimte["DEFAULT_TELEMETRY"] is False
    # the old v3.2.1 key defaulted to ON; it must not count as an opt-in
    assert ruimte["CONF_TELEMETRY"] != "telemetry_enabled"


def test_no_request_without_opt_in():
    calls, session = [], FakeSession()
    send = _laad_send_telemetry(calls, session)
    asyncio.run(send(FakeCoordinator(enabled=False)))
    assert session.posts == []
    assert calls == []


def test_opt_in_posts_once_via_shared_session_and_ignores_body():
    calls, session = [], FakeSession()
    send = _laad_send_telemetry(calls, session)
    c = FakeCoordinator(enabled=True)
    asyncio.run(send(c))
    assert len(calls) == 1 and calls[0] is c.hass
    assert len(session.posts) == 1
    url, kwargs = session.posts[0]
    assert url == "https://ha-ds.internetist.nl/ha-ds/ping"
    assert "ssl" not in kwargs
    assert kwargs["json"] == {
        "v": "9.9.9", "zones": 1, "devices": 1, "dss_id": "12345678", "ha": kwargs["json"]["ha"], "pro": False,
    }
    bron = ast.unparse(_klasse_functie("_send_telemetry"))
    for verboden in ("TCPConnector", "ssl=False", "persistent_notification", "nudge"):
        assert verboden not in bron, verboden


def test_scheduler_gated_on_opt_in():
    bron = ast.unparse(_klasse_functie("_async_update_data"))
    # find the if-statement that schedules the telemetry task
    boom = _klasse_functie("_async_update_data")
    gevonden = False
    for node in ast.walk(boom):
        if isinstance(node, ast.If) and any(
            "_send_telemetry" in ast.unparse(stmt) for stmt in node.body
        ):
            test = ast.unparse(node.test)
            assert "self.telemetry_enabled" in test, test
            gevonden = True
    assert gevonden, "telemetry-scheduling niet gevonden"
    assert bron.count("_send_telemetry") == 1


def test_coordinator_starts_disabled():
    init = ast.unparse(_klasse_functie("__init__"))
    assert "self.telemetry_enabled: bool = False" in init
