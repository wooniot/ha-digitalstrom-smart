#!/usr/bin/env python3
"""Fail when const.INTEGRATION_VERSION and manifest.json drift apart.

Telemetry reads the version from the manifest; this check keeps the fallback
constant equal to it, so a hand-maintained constant cannot silently go stale.
"""
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "digitalstrom_smart"

manifest = json.loads((ROOT / "manifest.json").read_text())["version"]
const_text = (ROOT / "const.py").read_text()
match = re.search(r'INTEGRATION_VERSION\s*=\s*"([^"]+)"', const_text)

if not match:
    print("ERROR: INTEGRATION_VERSION not found in const.py")
    sys.exit(1)

if match.group(1) != manifest:
    print(f"ERROR: manifest.json says {manifest}, const.py says {match.group(1)}")
    sys.exit(1)

print(f"versions in sync: {manifest}")
