"""Upgrade/trial notice shown after a telemetry ping.

The server only decides WHETHER a notice applies and WHICH one (the nudge
"type"). Everything the user sees, title, text and link, comes from this
file, never from the server response. A response that is tampered with can
at most pick one of the fixed notices below; it can not inject text or links.

No Home Assistant imports here, so the logic is testable on its own.
"""

from __future__ import annotations

# Only link ever shown. wooniot.nl/pro offers both the free trial and the
# paid license, so one fixed destination covers every nudge type.
NUDGE_URL = "https://wooniot.nl/pro"

# Nudge types the license server sends today (ha-ds-telemetry receive_ping):
#   "trial"   - no license known for this dSS
#   "upgrade" - trial license has expired
NUDGE_TEXTS: dict[str, dict[str, tuple[str, str]]] = {
    "trial": {
        "en": (
            "Digital Strom Smart: free Pro trial",
            "Unlock thermostats, presence modes and energy dashboards with a free Pro trial.",
        ),
        "nl": (
            "Digital Strom Smart: gratis Pro-proefperiode",
            "Ontgrendel thermostaten, aanwezigheidsmodi en energiedashboards met een gratis Pro-proefperiode.",
        ),
        "de": (
            "Digital Strom Smart: kostenlose Pro-Testphase",
            "Schalten Sie Thermostate, Anwesenheitsmodi und Energie-Dashboards mit einer kostenlosen Pro-Testphase frei.",
        ),
    },
    "upgrade": {
        "en": (
            "Digital Strom Smart: Pro trial expired",
            "Your Pro trial has ended. Upgrade to restore thermostats and the other Pro features.",
        ),
        "nl": (
            "Digital Strom Smart: Pro-proefperiode verlopen",
            "Je Pro-proefperiode is afgelopen. Upgrade om thermostaten en de andere Pro-functies terug te krijgen.",
        ),
        "de": (
            "Digital Strom Smart: Pro-Testphase abgelaufen",
            "Ihre Pro-Testphase ist abgelaufen. Upgraden Sie, um Thermostate und die anderen Pro-Funktionen wiederherzustellen.",
        ),
    },
}


def nudge_type_from_response(data: object) -> str | None:
    """Return a known nudge type from a ping response, else None.

    Only the "type" field is read; it must exactly match a known type.
    """
    if not isinstance(data, dict):
        return None
    nudge = data.get("nudge")
    if not isinstance(nudge, dict):
        return None
    ntype = nudge.get("type")
    if isinstance(ntype, str) and ntype in NUDGE_TEXTS:
        return ntype
    return None


def build_nudge(ntype: str, language: str | None) -> tuple[str, str]:
    """Return (title, markdown message) for a known type in the HA language."""
    texts = NUDGE_TEXTS[ntype]
    lang = (language or "en").split("-")[0].lower()
    title, body = texts.get(lang, texts["en"])
    return title, f"{body}\n\n[{NUDGE_URL}]({NUDGE_URL})"
