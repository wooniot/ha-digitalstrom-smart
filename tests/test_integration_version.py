#!/usr/bin/env python3
"""Test the telemetry version lookup without installing Home Assistant.

_integration_version lives in coordinator.py, which needs Home Assistant at
import time. So the SOURCE of that one method is extracted and run against
fakes. This tests the real code, not a copy of it.

Three cases:
  1. the manifest has a version   -> that version is reported
  2. the lookup fails             -> fallback to the constant
  3. second call                  -> from the cache, no second lookup
"""
import asyncio
import ast
import pathlib
import sys
import types

SOURCE = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "digitalstrom_smart" / "coordinator.py"


def load_method(name="_integration_version"):
    tree = ast.parse(SOURCE.read_text())
    for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
        for f in cls.body:
            if isinstance(f, ast.AsyncFunctionDef) and f.name == name:
                module = ast.Module(body=[f], type_ignores=[])
                warnings = []
                namespace = {
                    "INTEGRATION_VERSION": "0.0.0-fallback",
                    "DOMAIN": "digitalstrom_smart",
                    "_LOGGER": types.SimpleNamespace(
                        debug=lambda *a, **k: None,
                        warning=lambda *a, **k: warnings.append(a),
                    ),
                }
                exec(compile(module, str(SOURCE), "exec"), namespace)
                return namespace[name], warnings
    raise AssertionError(f"method {name} not found in {SOURCE}")


class FakeCoordinator:
    def __init__(self):
        self._version_cache = ""
        self.hass = object()


def set_loader(version=None, broken=False):
    """Install a fake homeassistant.loader in sys.modules."""
    calls = {"n": 0}

    async def async_get_integration(hass, domain):
        calls["n"] += 1
        if broken:
            raise RuntimeError("integration not found")
        return types.SimpleNamespace(version=version)

    ha = types.ModuleType("homeassistant")
    loader = types.ModuleType("homeassistant.loader")
    loader.async_get_integration = async_get_integration
    ha.loader = loader
    sys.modules["homeassistant"] = ha
    sys.modules["homeassistant.loader"] = loader
    return calls


def main():
    method, warnings = load_method()
    errors = []

    # 1. version from the manifest
    set_loader(version="4.2.3")
    c = FakeCoordinator()
    out = asyncio.run(method(c))
    print("manifest says 4.2.3 ->", out)
    if out != "4.2.3":
        errors.append(f"expected 4.2.3, got {out}")

    # 2. lookup fails -> fallback
    set_loader(broken=True)
    c = FakeCoordinator()
    out = asyncio.run(method(c))
    print("lookup failed     ->", out, "| warnings:", len(warnings))
    if out != "0.0.0-fallback":
        errors.append(f"expected fallback, got {out}")
    if not warnings:
        errors.append("a failed lookup must log a warning, not just debug")

    # 3. cache: second call does not look up again
    calls = set_loader(version="4.2.3")
    c = FakeCoordinator()
    asyncio.run(method(c))
    asyncio.run(method(c))
    print("lookups for 2 calls:", calls["n"])
    if calls["n"] != 1:
        errors.append(f"cache does not work: {calls['n']} lookups")

    if errors:
        print("FAILED:", "; ".join(errors))
        sys.exit(1)
    print("all three cases passed")


if __name__ == "__main__":
    main()
