"""Event listener and data coordinator for Digital Strom.

Central hub: manages event subscriptions, periodic polling,
scene discovery, sensor data, and state tracking.
"""

import asyncio
import logging
import re
import time as _time
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import DigitalStromApi, DigitalStromApiError, DigitalStromAuthError
from .license import check_pro_license, sync_pro_issue
from .nudge import build_nudge, nudge_type_from_response
import aiohttp

from .const import (
    DOMAIN,
    BUTTON_FUNCTION_IDS,
    signal_button_event,
    POLL_INTERVAL_ENERGY,
    POLL_INTERVAL_BINARY,
    JOKER_CONFIRM_INTERVAL,
    CLIMATE_CONFIRM_INTERVAL,
    STARTUP_FETCH_CONCURRENCY,
    RECONNECT_INITIAL,
    RECONNECT_MAX,
    GROUP_LIGHT,
    GROUP_SHADE,
    GROUP_HEATING,
    GROUP_JOKER,
    GROUP_COOLING,
    GROUP_VENTILATION,
    GROUP_HOME_VENTILATION,
    GROUP_TEMP_CONTROL,
    VENT_EVENT_REFRESH_DELAY,
    VENTILATION_OUTPUT_OFFSETS,
    VENTILATION_ON_THRESHOLD_PCT,
    MAX_JOKER_SKIP_CYCLES,
    VENT_MAX_SKIP_CYCLES,
    UMR200_HW_MARKER,
    UMR200_OFFSET_FAIL_LIMIT,
    DS485_INVALID_PARAMETER_MARKER,
    UMR200_BAD_OFFSETS_STORE_VERSION,
    ZONE_LEVEL_GROUPS,
    SCENE_OFF,
    SCENE_1,
    SCENE_2,
    SCENE_3,
    SCENE_4,
    AREA_ON_SCENES,
    AREA_OFF_SCENES,
    ALL_ZONE_SCENES,
    NAMED_SCENES,
    NAMED_SCENES_SHADE,
    GROUP_HEATING_SCENES,
    AREA_SCENE_NAMES,
    APARTMENT_SYSTEM_STATES,
    APARTMENT_ENV_STATES,
    MOTION_STATE_RE,
    SENSOR_TEMPERATURE,
    SENSOR_HUMIDITY,
    SENSOR_BRIGHTNESS,
    SENSOR_CO2,
    INTEGRATION_VERSION,
    TELEMETRY_URL,
    PRESENCE_SCENE_NUMBERS,
    ALARM_SCENE_NUMBERS,
    USER_ACTION_SOURCE,
    SKIP_USER_STATES,
    USER_STATE_LABELS,
    STATE_VALUE_ACTIVE,
    SENSOR_ACTIVE_POWER,
    SENSOR_ACTIVE_ENERGY,
)

_LOGGER = logging.getLogger(__name__)

# Groups for which we create scene entities
SCENE_GROUPS = (GROUP_LIGHT, GROUP_SHADE, GROUP_HEATING)

# A global "all off" in the dSS app sends no per-zone callScene (only zone 0), but
# does send a zone.N.light state change per room. That state is the most reliable
# light source, so it is forwarded to _zone_states (read by light.is_on).
_ZONE_LIGHT_STATE = re.compile(r"^zone\.(\d+)\.light$")

# Right after a (re)start the dSS has not rescanned the ds485 bus; getState can
# return a pre-settle 'false' for a Joker actuator that is physically ON. Wait this
# long before confirming a doubtful 'false' seed.
JOKER_STARTUP_SETTLE_SECONDS = 5


def _is_climate_control_active(control_mode) -> bool:
    """Check if a ControlMode value indicates active climate control.

    dSS returns ControlMode as int (0=off, 1=PID, 11=cooling, etc.)
    or as string ("control", "pid", etc.) depending on firmware.
    """
    if control_mode is None or control_mode == "" or control_mode == 0:
        return False
    if isinstance(control_mode, (int, float)):
        return control_mode > 0
    if isinstance(control_mode, str):
        if control_mode in ("0", "off", ""):
            return False
        return True  # any other string = active
    return False


def _vent_output_is_off(raw: int) -> bool:
    """True if a ventilation UMR200 output is at or below the rest threshold.

    Ventilation outputs rest at ~5% (raw ~13) and getState.isOn is 'true' for any
    level > 0, so the relay output (0..255) is the reliable source: at or below
    VENTILATION_ON_THRESHOLD_PCT means physically OFF. Shared by the seed poll and
    the event path so both decide the same way.
    """
    if raw < 0:
        return False
    pct = round(max(0, min(255, raw)) / 255 * 100)
    return pct <= VENTILATION_ON_THRESHOLD_PCT


class DigitalStromCoordinator(DataUpdateCoordinator):
    """Coordinator: manages event listener + periodic polling."""

    def __init__(
        self, hass: HomeAssistant, api: DigitalStromApi,
        structure: dict, dss_id: str = "",
        main_poll_interval: int = POLL_INTERVAL_ENERGY,
        binary_poll_interval: int = POLL_INTERVAL_BINARY,
    ) -> None:
        super().__init__(
            hass, _LOGGER, name=DOMAIN,
            update_interval=timedelta(seconds=main_poll_interval),
        )
        self.api = api
        self._structure = structure
        self.dss_id = dss_id
        # User-tunable dSS request rate (Options flow). The binary fallback poll
        # is the dominant steady-state load; events keep the fast path instant.
        self._binary_poll_interval = binary_poll_interval
        self._event_task: asyncio.Task | None = None
        self._binary_poll_task: asyncio.Task | None = None
        self._reconnect_delay = RECONNECT_INITIAL
        self._version_cache: str = ""   # own version from the manifest, see _integration_version

        # Safety-net cadence for the joker actuator confirm + climate status poll.
        # Both are only a safety net (events keep them live), so they run on a fixed
        # absolute interval independent of the actual cycle duration.
        self._joker_confirm_interval = JOKER_CONFIRM_INTERVAL
        self._climate_confirm_interval = CLIMATE_CONFIRM_INTERVAL
        self._last_joker_confirm: float = 0.0   # throttle joker-actor live-confirm
        self._last_climate_poll: float = 0.0    # throttle per-zone climate-status
        # True until the one-time startup seed (fetch_initial_states) has run. While
        # set, the main cycle skips the joker/ventilation safety-net read so the state
        # is not read twice right after a (re)start. Released in a finally, so a
        # failed seed lets the safety net resume.
        self._startup_seed_pending: bool = True

        # State tracking: {(zone_id, group): {"scene": int, "value": int, "is_on": bool}}
        self._zone_states: dict[tuple[int, int], dict[str, Any]] = {}
        # Area awareness for zone is_on (#26): which areas in a zone are on, and
        # whether the zone was switched on by a whole-zone preset. An area-off scene
        # (1-4) only turns one area off; the zone is off when all areas are off.
        self._zone_areas_on: dict[tuple[int, int], set[int]] = {}
        self._zone_broadcast_on: dict[tuple[int, int], bool] = {}
        # Zones whose light HA switched on with zone/setValue (brightness), i.e.
        # without a scene. The dSS derives zone.N.light from scene calls only, so
        # after a setValue it keeps reporting the previous state (inactive). While
        # a zone is in this set, zone.N.light=inactive must not switch the HA
        # light off. Cleared by the next scene event for the zone, by any
        # apartment scene, and by zone.N.light=active (dSS back in step).
        self._zone_value_on: set[tuple[int, int]] = set()

        # Sensor data
        self._consumption: int = 0
        self._temperatures: dict[int, dict] = {}  # zone_id -> temp data
        self._outdoor_sensors: dict = {}  # outdoor weather data
        self._zone_sensors: dict[int, dict] = {}  # zone_id -> sensor readings
        # True only while THIS poll cycle's apartment getSensorValues succeeded.
        # Reset at the start of every _async_update_data; lets fetch_device_sensors
        # map the fresh apartment cache exactly once, and fall back to the per-zone
        # loop if the apartment fetch structurally fails.
        self._zone_sensors_fresh: bool = False

        # Device sensor values: {dsuid: {sensor_type: value}}
        self._device_sensor_values: dict[str, dict[int, float]] = {}
        self._last_power_poll: float = 0.0  # throttle SW-series power refresh to 30s

        # Per-device on/off state tracking, kept SEPARATE so a Joker actuator with an
        # input (e.g. SW-KL200) does not mix two meanings in one slot:
        # _device_on_states    = output/relay state of a Joker actuator (switch).
        # _device_input_states = binary input state (binary_sensor).
        self._device_on_states: dict[str, bool] = {}  # dsuid -> output on/off (switch)
        self._device_input_states: dict[str, bool] = {}  # dsuid -> binary input active (sensor)
        # Joker actuators whose runtime divergence (isOn=true but getOutputValue=0) was
        # already logged at WARNING. Warn once per episode, then debug; the dsuid is
        # removed when the actuator agrees again, so a new episode warns once more.
        self._joker_divergence_warned: set[str] = set()
        # Per-device runtime output status from apartment/getDevices: {dsuid: {"on",
        # "is_present", "is_valid"}}
        self._device_runtime: dict[str, dict] = {}
        # SW-UMR200 ventilation outputs: {dsuid: {offset: {"raw": 0..255, "pct": 0..100}}}
        # Filled from getOutputValue per output offset — the direct relay read.
        self._ventilation_outputs: dict[str, dict[int, dict]] = {}
        # Ventilation UMR200s whose offset-0 output the joker step already read this
        # safety-net cycle; fetch_ventilation_outputs skips offset 0 for them.
        # Cleared at the start of each safety-net block.
        self._vent_offset0_fresh: set[str] = set()
        # Zones with an event-driven ventilation refresh in flight; dedupes a burst of
        # callScene events so the same UMR200 units are not read N times.
        self._vent_refresh_zones: set[int] = set()
        # Same for apartment-wide (group 64) ventilation refreshes.
        self._vent_refresh_groups: set[int] = set()

        # Metering data
        self._circuit_power: dict[str, int] = {}  # dsuid -> watts
        self._circuit_energy_wh: dict[str, int] = {}  # dsuid -> cumulative Wh (normalised)
        self._circuits: list[dict] = []

        # User Defined Actions & States (apartment automation primitives)
        self._user_actions: list[dict] = []   # [{"id", "name", "source", "disabled"}]
        self._user_states: dict[str, dict] = {}   # name -> {"state", "value"}
        # Configurator-defined custom states (the "real" user defined states)
        # id -> {"name", "set_name", "reset_name", "state", "value"}
        self._custom_states: dict[str, dict] = {}
        # Configurator timers (system-addon-timed-events)
        # id -> {"name", "last_executed", "enabled", "time_base", "offset", ...}
        self._timed_events: dict[str, dict] = {}

        # dsuids whose raw getStructure entry was already logged once (UMR200 group
        # diagnostic). Must exist BEFORE _parse_structure runs, which reads it.
        self._umr200_raw_logged: set[str] = set()

        # dsuid/offset pairs whose startup seed values were already logged once
        # (SEED-DIAG). Home-ventilation outputs (group 8 + 64) seed from two sources,
        # getState.isOn and getOutputValue; both are logged side by side once.
        self._umr200_seed_logged: set[str] = set()

        # dsuid/offset pairs confirmed to NOT exist on this UMR200 (getOutputValue
        # keeps returning a dS485 bus error -- "invalid parameter", i.e. that relay
        # channel is not wired on this module). Single-output UMR200 actors only
        # populate offset 0; VENTILATION_OUTPUT_OFFSETS unconditionally probes
        # offset 1 too. After UMR200_OFFSET_FAIL_LIMIT consecutive failures for the
        # same dsuid/offset we stop asking; a single transient hiccup does not
        # blacklist a real offset.
        self._umr200_offset_fail_counts: dict[str, int] = {}
        self._umr200_bad_offsets: set[str] = set()
        # Persist the blacklist across restarts ("invalid parameter" is structural).
        # Keyed per dss_id so several dSSes do not overwrite each other.
        self._umr200_bad_offsets_store: Store = Store(
            hass, UMR200_BAD_OFFSETS_STORE_VERSION,
            f"{DOMAIN}_umr200_bad_offsets_{dss_id or 'default'}",
        )
        self._bad_offsets_loaded = False
        # Failed getOutputValue bus reads in the current poll cycle (HTTP 500 /
        # socket); reset per cycle and reported in the cycle duration log line.
        self._bus_errors_this_cycle = 0

        # Parse structure into zones and devices
        self.zones: dict[int, dict] = {}
        self.devices: dict[str, dict] = {}  # dsuid -> device info
        self._parse_structure(structure)
        self._telemetry_sent = False
        self._telemetry_last: float = 0  # timestamp of last successful ping
        # CONF_TELEMETRY (options flow, set in __init__ before the first
        # refresh). On by default; when the user turns it off nothing is sent.
        self.telemetry_enabled: bool = False
        self._nudge_shown: set[str] = set()  # nudge types shown this session

        # Scene discovery data
        # Key: (zone_id, group, scene_nr) -> str (user-defined name)
        self.scene_names: dict[tuple[int, int, int], str] = {}
        # Key: (zone_id, group) -> list of reachable scene numbers
        self.reachable_scenes: dict[tuple[int, int], list[int]] = {}

        # Climate data (PRO)
        self._climate_status: dict[int, dict] = {}  # zone_id -> status
        # Zones once seen with temperature control stay polled, even when the dSS
        # returns ControlMode=0 in cooling mode (else control value/setpoint vanish).
        self._temp_control_zones: set[int] = set()
        self._climate_config: dict[int, dict] = {}  # zone_id -> config
        # Zones with a successful config call WITHOUT active climate control, so
        # fetch_climate_data() does not re-query them every cycle. A failed call is
        # not added, so a transient dSS hiccup is retried next cycle.
        self._climate_config_checked: set[int] = set()

        # Apartment-wide state (PRO)
        self._apartment_presence: int | None = None  # current presence scene nr
        self._apartment_alarms: set[int] = set()     # active alarm scene nrs
        self._apartment_states: dict[str, bool] = {} # dSS system states: name -> active
        self._motion_zones: list[int] = []           # zones with a zone.X.motion state (PRO)
        self._malfunction_names: list[str] = []       # zone.X.group.N.status.malfunction (PRO)
        self._service_names: list[str] = []           # zone.X.group.N.status.service (PRO)
        self._outdoor: dict[str, float] = {}          # weather-service: temperature/sun (PRO)
        self._heating_system_cooling: bool = False    # True when system is in cooling mode
        self._heating_mode_initialized: bool = False  # fetched at least once from API

        # Pro license status
        self.pro_enabled = False
        self.license_info: dict = {"valid": False, "reason": "no_key", "type": None, "method": None}
        # Set by async_setup_entry; used for periodic re-validation (picks up a
        # server-side license rebind without needing an HA restart).
        self.pro_license_key: str = ""
        self.entry_id: str | None = None
        self._license_last_check: float = 0.0

        # Opt-in whitelist of UMR200 output dsuids that drive ventilation but do
        # NOT surface GROUP_VENTILATION (10) in their device groups array (e.g.
        # outputs configured as home ventilation that report only group 8). Set from the
        # options flow (CONF_EXTRA_VENTILATION_DSUIDS). Empty by default → the
        # strict GROUP_VENTILATION gate stays in force.
        self.extra_ventilation_dsuids: set[str] = set()

        # Opt-in (CONF_DIVERGENT_HALF_RATE): read persistently divergent Joker
        # actuators (dsuid in _joker_divergence_warned) every second runtime cycle.
        self.divergent_half_rate: bool = False
        # Counter of runtime joker confirm rounds (confirm_startup=False); used by
        # divergent_half_rate to skip the odd rounds for the divergent set.
        self._joker_confirm_run: int = 0
        # Whether the current safety-net round is a half-rate skip round. Set by
        # fetch_joker_actuator_states; fetch_ventilation_outputs (same round) reads
        # it to also skip a resting UMR200 (isOn=false, output at rest level).
        self._skip_divergent_cycle: bool = False
        # Per-actuator count of consecutive skip_runtime_read skips. At
        # MAX_JOKER_SKIP_CYCLES a real getOutputValue read is forced; a callScene
        # event on the zone resets it.
        self._joker_skip_count: dict[str, int] = {}

    def button_devices(self) -> dict[str, dict]:
        """Devices that emit dSS ``buttonClick`` events (rockers / pushbuttons).

        Identified by dSS ``functionID`` because ``buttonInputs`` is not reliably
        populated for bridged plan44/EnOcean rocker devices. Keyed by dSUID.
        """
        return {
            dsuid: dev
            for dsuid, dev in self.devices.items()
            if dev.get("function_id") in BUTTON_FUNCTION_IDS
        }

    def _parse_structure(self, structure: dict) -> None:
        """Parse apartment structure into zone and device dicts."""
        apartment = structure.get("apartment", structure)

        # Parse zones
        for zone in apartment.get("zones", []):
            zone_id = zone.get("id", 0)
            if zone_id == 0 or zone_id >= 65534:
                continue

            zone_name = zone.get("name", f"Zone {zone_id}")
            devices = zone.get("devices", [])

            # Determine which groups are active in this zone
            groups = set()
            for device in devices:
                for group_entry in device.get("groups", []):
                    if isinstance(group_entry, int):
                        groups.add(group_entry)
                    elif isinstance(group_entry, dict):
                        groups.add(group_entry.get("id", 0))

            # Also check zone groups directly, but ONLY for climate/HVAC groups
            # (heating/cooling/ventilation/temp-control): those can be configured
            # at zone level without a dedicated actuator device. Every other group
            # (shade, light, audio, ...) requires a real device, so it must come
            # from the device loop above — otherwise the dSS zone-group list adds
            # e.g. GROUP_SHADE to rooms that have no blinds at all, creating phantom
            # cover entities.
            for zg in zone.get("groups", []):
                gid = zg.get("group", zg.get("id", 0))
                if gid in ZONE_LEVEL_GROUPS:
                    groups.add(gid)

            self.zones[zone_id] = {
                "id": zone_id,
                "name": zone_name,
                "groups": groups,
                "device_count": len(devices),
                "devices": [],  # will be populated below
            }

            # Parse devices in this zone
            for dev in devices:
                dsuid = dev.get("dSUID", dev.get("id", ""))
                if not dsuid:
                    continue
                dev_info = {
                    "dsuid": dsuid,
                    "name": dev.get("name", ""),
                    "zone_id": zone_id,
                    "zone_name": zone_name,
                    "hw_info": dev.get("hwInfo", ""),
                    "is_on": dev.get("isOn", False),
                    "output_mode": dev.get("outputMode", 0),
                    "function_id": dev.get("functionID"),
                    "binary_inputs": dev.get("binaryInputs", []),
                    "groups": [],
                    "sensors": [],
                }
                # Device groups
                for ge in dev.get("groups", []):
                    if isinstance(ge, int):
                        dev_info["groups"].append(ge)
                    elif isinstance(ge, dict):
                        dev_info["groups"].append(ge.get("id", 0))
                # Device sensors
                for si, sensor in enumerate(dev.get("sensors", [])):
                    dev_info["sensors"].append({
                        "index": si,
                        "type": sensor.get("type", -1),
                        "value": sensor.get("value"),
                    })
                self.devices[dsuid] = dev_info

                # UMR200 group diagnostic: log the RAW getStructure entry of every
                # UMR200 once per session at INFO, to see what the dSS returns for a
                # ventilation output that does not report GROUP_VENTILATION (10).
                if (UMR200_HW_MARKER in dev_info["hw_info"]
                        and dsuid not in self._umr200_raw_logged):
                    self._umr200_raw_logged.add(dsuid)
                    _LOGGER.info(
                        "UMR200 RAW-DIAG %s (%s | zone '%s'): "
                        "raw_groups=%s functionID=%s outputMode=%s all_keys=%s",
                        dsuid, dev.get("name", ""), zone_name,
                        dev.get("groups"), dev.get("functionID"),
                        dev.get("outputMode"), sorted(dev.keys()),
                    )

                self.zones[zone_id]["devices"].append(dsuid)

                # Initialize device on/off state from structure
                if GROUP_JOKER in dev_info["groups"]:
                    om = int(dev_info.get("output_mode", 0) or 0)
                    bi = dev_info.get("binary_inputs", [])
                    # Binary input -> INPUT slot (read by the binary_sensor), not the switch.
                    # dSS state values: 1=active, 2=inactive (NOT 0/1!)
                    if bi and "state" in bi[0]:
                        self._device_input_states[dsuid] = (bi[0]["state"] == 1)
                    # Actuator on/off (switch) -> OUTPUT slot. For an actuator (om>0) do
                    # NOT seed from the structure cache (stale right after a restart);
                    # fetch_joker_actuator_states() reads the relay state live via
                    # getState. Only a pure input/button without output falls back to isOn.
                    if om > 0:
                        pass
                    elif not bi:
                        self._device_on_states[dsuid] = dev_info.get("is_on", False) or False

    # =====================================================================
    # Scene discovery
    # =====================================================================

    async def fetch_scene_names(self) -> None:
        """Fetch scene data from dSS: reachable scenes + user-defined names.

        Uses getReachableScenes which returns both scene numbers AND names in one call.
        Falls back to sceneGetName per scene if getReachableScenes fails.
        """
        # Scene names decide WHICH scene entities exist, so this must finish before
        # the platforms are forwarded. Run in parallel with a small limit so the
        # dSS bus is not overloaded.
        targets = [
            (zone_id, group)
            for zone_id, zone_info in self.zones.items()
            for group in zone_info["groups"]
            if group in SCENE_GROUPS
        ]
        sem = asyncio.Semaphore(STARTUP_FETCH_CONCURRENCY)

        async def _fetch_one(zone_id: int, group: int) -> None:
            async with sem:
                try:
                    data = await self.api.get_reachable_scenes(zone_id, group)
                    scenes = data.get("reachableScenes", [])
                    self.reachable_scenes[(zone_id, group)] = scenes

                    # Parse user-defined names
                    for entry in data.get("userSceneNames", []):
                        nr = entry.get("sceneNr")
                        name = entry.get("sceneName", "")
                        if nr is not None and name:
                            self.scene_names[(zone_id, group, nr)] = name
                except DigitalStromApiError as err:
                    _LOGGER.debug(
                        "getReachableScenes failed for zone %d group %d: %s, trying fallback",
                        zone_id, group, err,
                    )
                    # Fallback: try individual sceneGetName calls
                    # Free: only default presets. Pro: all zone scenes.
                    probe_scenes = ALL_ZONE_SCENES if self.pro_enabled else [SCENE_OFF, SCENE_1, SCENE_2, SCENE_3, SCENE_4]
                    for scene_nr in probe_scenes:
                        try:
                            name = await self.api.get_scene_name(zone_id, group, scene_nr)
                            if name:
                                self.scene_names[(zone_id, group, scene_nr)] = name
                        except Exception:
                            pass
                except Exception as err:
                    _LOGGER.debug("Scene fetch error zone %d group %d: %s", zone_id, group, err)

        await asyncio.gather(
            *(_fetch_one(zone_id, group) for zone_id, group in targets),
            return_exceptions=True,
        )

    async def fetch_initial_states(self) -> None:
        """Fetch initial scene states for all zones via getLastCalledScene.

        Only fetch for groups that have actual devices (reduces bus load).
        Also polls binary input states for contact/sensor devices.
        """
        # getLastCalledScene per (zone, group), in parallel with the same small
        # limit. Only groups with real devices, to keep bus load low.
        targets = [
            (zone_id, group)
            for zone_id, zone_info in self.zones.items()
            if zone_info["devices"]
            for group in zone_info["groups"]
            if group in (GROUP_LIGHT, GROUP_SHADE, GROUP_HEATING, GROUP_JOKER)
        ]
        sem = asyncio.Semaphore(STARTUP_FETCH_CONCURRENCY)

        async def _seed_one(zone_id: int, group: int) -> None:
            async with sem:
                try:
                    scene = await self.api.get_last_called_scene(zone_id, group)
                    if scene >= 0:
                        is_on = self.zone_on_after_scene(zone_id, group, scene)
                        self.set_zone_state(zone_id, group, scene=scene, is_on=is_on)
                except Exception as err:
                    _LOGGER.debug(
                        "Initial state fetch failed zone %d group %d: %s",
                        zone_id, group, err,
                    )

        await asyncio.gather(
            *(_seed_one(zone_id, group) for zone_id, group in targets),
            return_exceptions=True,
        )

        # Poll binary input states for all Joker sensor devices
        await self.poll_binary_input_states()

        try:
            # Seed the real output state of every Joker actuator live (after the bulk
            # poll, so the live value replaces the stale cache value after a restart).
            # confirm_startup=True: a 'false' seed at boot is confirmed once more after
            # a settle delay (getState + getOutputValue).
            await self.fetch_joker_actuator_states(confirm_startup=True)

            # Seed SW-UMR200 ventilation output levels so the entities have a value
            # immediately (getOutputValue per output offset — the direct relay read).
            await self.fetch_ventilation_outputs()

            # This seed IS the startup read of joker + ventilation: stamp the
            # safety-net timer so the main cycle does not read it again.
            self._last_joker_confirm = _time.time()
            # Make the first full read visible; otherwise nothing seems to happen
            # until the first safety-net cycle.
            _LOGGER.info(
                "Startup seed done: joker + ventilation fully read; "
                "safety-net cycle counts from now (next in %d s)",
                self._joker_confirm_interval,
            )

            # Fetch all dSS /usr/states in one call: fire/rain/alarm + day-night/holiday +
            # motion per zone + malfunction/service. Plus weather-service outdoor + sun.
            await self.fetch_dss_states()
            await self.fetch_outdoor_weather()

            # Poll presence (Present/Absent/...) at startup — events don't fire on (re)start.
            await self.fetch_apartment_state()
        finally:
            # Seed done (with or without error): release the safety net. On an error
            # before the stamp above, _last_joker_confirm is still 0, so the next main
            # cycle reads the jokers anyway.
            self._startup_seed_pending = False

    async def async_startup_fetches(self) -> None:
        """Best-effort startup reads that create NO entities.

        Runs as a background task after async_forward_entry_setups, so config
        entry setup finishes quickly. Only VALUES are seeded here; the entities
        already exist and show their value a few seconds later. The heavy
        per-zone/per-device loops (fetch_initial_states) live here.
        """
        # Seed scene/zone state (getLastCalledScene) + joker/ventilation settle.
        try:
            await self.fetch_initial_states()
        except Exception as err:
            _LOGGER.warning("Initial state fetch failed (non-fatal): %s", err)

        # Device sensor values (Ulux etc.), polled and event-updated afterwards.
        try:
            await self.fetch_device_sensors()
        except Exception as err:
            _LOGGER.warning("Device sensor fetch failed (non-fatal): %s", err)

        # One-time startup poll for per-device power/energy (SW-KL200 etc.).
        try:
            await self.fetch_device_power_sensors()
        except Exception as err:
            _LOGGER.warning("Device power sensor fetch failed (non-fatal): %s", err)

        # Per-circuit (dSM) power + cumulative energy values (the circuits themselves
        # were seeded by the first main cycle, before forwarding).
        try:
            await self.fetch_circuit_data()
        except Exception as err:
            _LOGGER.warning("Circuit data fetch failed (non-fatal): %s", err)

        # Pro: climate + apartment sensor data (the first main cycle did this too;
        # repeated best-effort for a quick first value).
        if self.pro_enabled:
            try:
                await self.fetch_climate_data()
            except Exception as err:
                _LOGGER.warning("Climate data fetch failed (non-fatal): %s", err)
            try:
                await self.fetch_sensor_data()
            except Exception as err:
                _LOGGER.warning("Sensor data fetch failed (non-fatal): %s", err)

            # Log detected climate zones for diagnostics
            climate_zones = [
                (zid, zi["name"]) for zid, zi in self.zones.items()
                if self.has_temp_control(zid)
            ]
            if climate_zones:
                _LOGGER.info(
                    "Climate zones detected: %s",
                    ", ".join(f"{name} (zone {zid})" for zid, name in climate_zones),
                )
            else:
                _LOGGER.warning(
                    "No climate zones detected — check dSS temperature control config"
                )

        # These seeds run after the platforms were forwarded, so the entities exist;
        # notify listeners once so the fresh values show without waiting a cycle.
        self.async_update_listeners()

        # Start the event listener only now, after the startup seed, so a seed can
        # never overwrite a fresh callScene/stateChange event.
        await self.start_event_listener()

    async def fetch_joker_actuator_states(self, confirm_startup: bool = False) -> None:
        """Live read of the real output state of every Joker actuator.

        getStructure()/getDevices() return a cached "on"/"isOn" that can be stale right
        after a (re)start (the dSS has not rescanned the ds485 bus). getState asks the
        device directly and is reliable for the relay output. A binary input of the same
        device is tracked separately (INPUT slot), so actuators with an input are seeded
        here too.

        Startup settle: right after boot getState can return a pre-settle 'false'. With
        ``confirm_startup`` a 'false' seed is not stored immediately but re-read once
        after a short settle delay and cross-checked against getOutputValue (the direct
        relay read). A 'true' is stored immediately. The main poll remains the final
        safety net.
        """
        seen: set[str] = set()
        # Ventilation UMR200 outputs rest at ~5% (raw ~13) while getState.isOn is
        # 'true' for any level > 0. For these outputs a level at or below the ventilation
        # threshold means physically OFF, so switch and status sensor agree.
        vent_dsuids = {d.get("dsuid") for d in self.get_umr200_devices() if d.get("dsuid")}

        # (zone_id, dsuid, dev) whose first seed was 'false' and must be re-checked
        # after the settle delay (startup only).
        pending_confirm: list[tuple[int, str, dict]] = []
        # Newly divergent actuators of this cycle, reported in one summary line.
        newly_divergent: list[str] = []
        # Opt-in half-rate (CONF_DIVERGENT_HALF_RATE): count runtime rounds and decide
        # whether this round skips the divergent set. The startup round never skips.
        skip_divergent_cycle = False
        if not confirm_startup:
            self._joker_confirm_run += 1
            skip_divergent_cycle = (
                self.divergent_half_rate and self._joker_confirm_run % 2 == 1
            )
        # Share the skip decision with the ventilation step (runs right after, same
        # round). Always False on the startup round.
        self._skip_divergent_cycle = skip_divergent_cycle
        for zone_id in list(self.zones):
            for dev in self.get_joker_actuators_in_zone(zone_id):
                dsuid = dev.get("dsuid")
                if not dsuid or dsuid in seen:
                    continue
                seen.add(dsuid)
                try:
                    is_on = await self.api.get_device_state(dsuid)
                    old_on = self._device_on_states.get(dsuid)
                    # First seed + 'false' is doubtful right after boot (pre-settle): confirm it
                    # after the settle delay (below).
                    if confirm_startup and old_on is None and not is_on:
                        pending_confirm.append((zone_id, dsuid, dev))
                        continue

                    # Runtime relay check: getState.isOn can jump to 'true' while the
                    # actuator is physically OFF. getOutputValue (0..255) is the
                    # physical state: if isOn claims 'true' but the output is exactly 0,
                    # correct to False. A misread (-1) or a real > 0 leaves isOn as is.
                    # The startup branch (old_on is None) is unchanged.
                    resolved = is_on
                    # No re-arm on a bare isOn=false: a divergent actuator flip-flops
                    # isOn and would warn again on every 'true'. Re-arm only after a
                    # confirmed physical ON (below).
                    #
                    # Skip the runtime read for an agreeing actuator (not divergent,
                    # isOn unchanged true): there is nothing to correct and resolved
                    # stays is_on. A divergent actuator or one whose isOn just changed
                    # is read, so a corrected actuator does not flip back to ON.
                    # Ventilation UMR200s also skip, with a lower cap
                    # (VENT_MAX_SKIP_CYCLES); the group-10/64 event remains the fast
                    # path.
                    skip_runtime_read = (
                        not confirm_startup
                        and old_on is not None
                        and is_on
                        and old_on == is_on
                        and dsuid not in self._joker_divergence_warned
                    )
                    # Half-rate for the persistently divergent set (opt-in): such an
                    # actuator is at old_on=False (corrected to OFF) while isOn=true
                    # keeps lying. On a skip round the read is skipped and the corrected
                    # OFF state is kept; a switch missed via events is picked up the
                    # next round. A divergent ventilation unit at rest may also skip,
                    # but only when a known offset-0 value exists; the ventilation step
                    # then reuses the cache (_vent_offset0_fresh) instead of reading it.
                    skip_divergent_read = (
                        skip_divergent_cycle
                        and not confirm_startup
                        and old_on is False
                        and is_on
                        and dsuid in self._joker_divergence_warned
                        and (
                            dsuid not in vent_dsuids
                            or self._ventilation_outputs.get(dsuid, {}).get(0)
                            is not None
                        )
                    )
                    # Skip cap: skip_runtime_read keeps resolved=is_on without reading
                    # the output. The dSS can keep reporting isOn=true for a physically
                    # off actuator, so force a real read after max_skips consecutive
                    # skips (a callScene event also resets the counter). Ventilation
                    # UMR200s skip at most 1 round, other actuators 3.
                    max_skips = (
                        VENT_MAX_SKIP_CYCLES if dsuid in vent_dsuids
                        else MAX_JOKER_SKIP_CYCLES
                    )
                    if skip_runtime_read:
                        skips = self._joker_skip_count.get(dsuid, 0)
                        if skips >= max_skips:
                            # Cap reached: read this cycle (fall through to the read branch).
                            skip_runtime_read = False
                            self._joker_skip_count[dsuid] = 0
                            _LOGGER.debug(
                                "[DS-DEBUG] Joker actuator %s (%s): skip cap (%d) reached -> "
                                "forced getOutputValue safety-net read",
                                dsuid, dev.get("name", ""), max_skips,
                            )
                        else:
                            self._joker_skip_count[dsuid] = skips + 1
                    if skip_runtime_read:
                        _LOGGER.debug(
                            "[DS-DEBUG] Joker actuator %s (%s): isOn unchanged true and not "
                            "divergent -> runtime getOutputValue skipped "
                            "(skip %d/%d)",
                            dsuid, dev.get("name", ""),
                            self._joker_skip_count.get(dsuid, 0), max_skips,
                        )
                    elif skip_divergent_read:
                        resolved = old_on
                        # Skipped vent unit: mark offset 0 as fresh so fetch_ventilation_outputs
                        # reuses the last known value instead of reading it.
                        if dsuid in vent_dsuids:
                            self._vent_offset0_fresh.add(dsuid)
                        _LOGGER.debug(
                            "[DS-DEBUG] Joker actuator %s (%s): persistently divergent, half-rate "
                            "skip round -> getOutputValue skipped, state stays %s",
                            dsuid, dev.get("name", ""), old_on,
                        )
                    elif not confirm_startup and old_on is not None and is_on:
                        # A real getOutputValue read ends the skip streak.
                        self._joker_skip_count[dsuid] = 0
                        run_out_val = -1
                        try:
                            run_out_val = await self.api.get_device_output_value(dsuid)
                        except Exception as err:
                            self._bus_errors_this_cycle += 1
                            _LOGGER.debug(
                                "Joker actuator runtime getOutputValue failed %s: %s", dsuid, err
                            )
                        # Ventilation output: reuse this offset-0 read in the ventilation step
                        # instead of reading offset 0 again.
                        if dsuid in vent_dsuids and run_out_val >= 0:
                            pct = round(max(0, min(255, run_out_val)) / 255 * 100)
                            self._ventilation_outputs.setdefault(dsuid, {})[0] = {
                                "raw": run_out_val,
                                "pct": pct,
                            }
                            self._vent_offset0_fresh.add(dsuid)
                        vent_rest = dsuid in vent_dsuids and _vent_output_is_off(run_out_val)
                        if run_out_val == 0 or vent_rest:
                            resolved = False
                            # Edge-triggered: one report per divergence episode, debug
                            # while it lasts.
                            if dsuid not in self._joker_divergence_warned:
                                self._joker_divergence_warned.add(dsuid)
                                # Per-actuator detail at DEBUG; the summary after the
                                # loop lists the names.
                                newly_divergent.append(dev.get("name", "") or dsuid[:12])
                                if vent_rest:
                                    _LOGGER.debug(
                                        "[DS-DEBUG] Ventilation actuator %s (%s) DIVERGENCE: getState.isOn=true "
                                        "but getOutputValue=%s at/below %d%% rest threshold (physically OFF) "
                                        "-> corrected to OFF (matches ventilation status sensor)",
                                        dsuid, dev.get("name", ""), run_out_val,
                                        VENTILATION_ON_THRESHOLD_PCT,
                                    )
                                else:
                                    _LOGGER.debug(
                                        "[DS-DEBUG] Joker actuator %s (%s) DIVERGENCE: getState.isOn=true "
                                        "but getOutputValue=0 (relay physically OFF) -> corrected to OFF",
                                        dsuid, dev.get("name", ""),
                                    )
                            else:
                                _LOGGER.debug(
                                    "[DS-DEBUG] Joker actuator %s (%s) DIVERGENCE persists "
                                    "(isOn=true, outputValue=0) -> stays corrected to OFF",
                                    dsuid, dev.get("name", ""),
                                )
                        elif run_out_val < 0:
                            # Misread (-1): no conclusion. Keep the last known state and leave the
                            # divergence flag, so a transient bus error does not switch a divergent
                            # actuator ON or clear its flag.
                            resolved = old_on
                            _LOGGER.debug(
                                "[DS-DEBUG] Joker actuator %s (%s) runtime getOutputValue misread "
                                "(-1) -> state kept at %s, divergence status unchanged",
                                dsuid, dev.get("name", ""), old_on,
                            )
                        else:
                            # Actuator agrees again (out > 0): episode over, re-arm the warning.
                            self._joker_divergence_warned.discard(dsuid)
                            _LOGGER.debug(
                                "[DS-DEBUG] Joker actuator %s runtime: getState=%s outputValue=%s (agree)",
                                dsuid, is_on, run_out_val,
                            )
                    elif not confirm_startup and old_on is True and not is_on:
                        # ON->OFF runtime transition with output cross-check: after a
                        # dSS restart getState can return isOn=false for actuators that
                        # are physically ON. This path is not covered by the startup
                        # settle check, so read the raw relay output; if it is
                        # physically ON (out > 0, not a resting vent unit) keep ON.
                        #
                        # Bus load: while isOn stays 'false' with output > 0 this branch
                        # fires every round, so on a half-rate skip round keep the ON
                        # state without reading. A missed OFF arrives via events or one
                        # non-skip round later.
                        if skip_divergent_cycle:
                            resolved = old_on
                            _LOGGER.debug(
                                "[DS-DEBUG] Joker actuator %s (%s) ON->OFF: half-rate skip round "
                                "-> getOutputValue skipped, state stays %s",
                                dsuid, dev.get("name", ""), old_on,
                            )
                            self._device_on_states[dsuid] = resolved
                            continue
                        self._joker_skip_count[dsuid] = 0
                        trans_out_val = -1
                        try:
                            trans_out_val = await self.api.get_device_output_value(dsuid)
                        except Exception as err:
                            self._bus_errors_this_cycle += 1
                            _LOGGER.debug(
                                "Joker actuator ON->OFF getOutputValue failed %s: %s", dsuid, err
                            )
                        vent_rest = (
                            dsuid in vent_dsuids and _vent_output_is_off(trans_out_val)
                        )
                        if trans_out_val > 0 and not vent_rest:
                            # Relay physically ON -> 'false' is unreliable (dSS boot). Keep ON.
                            resolved = True
                            _LOGGER.debug(
                                "[DS-DEBUG] Joker actuator %s (%s) ON->OFF: getState.isOn=false but "
                                "getOutputValue=%s (relay physically ON) -> 'false' ignored, stays ON",
                                dsuid, dev.get("name", ""), trans_out_val,
                            )
                        elif trans_out_val < 0:
                            # Misread (-1): no conclusion. Reject the doubtful 'false' and keep the
                            # previous ON state (= old_on) until a successful read.
                            resolved = old_on
                            _LOGGER.debug(
                                "[DS-DEBUG] Joker actuator %s (%s) ON->OFF getOutputValue misread "
                                "(-1) -> state kept at %s (doubtful 'false' rejected)",
                                dsuid, dev.get("name", ""), old_on,
                            )
                        else:
                            # Output 0 (or vent unit at rest): really OFF, 'false' confirmed.
                            resolved = is_on
                            _LOGGER.debug(
                                "[DS-DEBUG] Joker actuator %s (%s) ON->OFF: getOutputValue=%s "
                                "(relay physically OFF) -> OFF confirmed",
                                dsuid, dev.get("name", ""), trans_out_val,
                            )

                    self._device_on_states[dsuid] = resolved
                    if old_on is None:
                        # Diagnostics only: on the first seed also read the raw relay
                        # output and log it next to getState.isOn. The seed itself stays
                        # getState.isOn.
                        seed_out_val = -1
                        try:
                            seed_out_val = await self.api.get_device_output_value(dsuid)
                        except Exception as err:
                            _LOGGER.debug(
                                "Joker actuator seed getOutputValue failed %s: %s", dsuid, err
                            )
                        _LOGGER.debug(
                            "[DS-DEBUG] Joker actuator %s live output state: getState=%s "
                            "outputValue=%s (seed=getState)",
                            dsuid, is_on, seed_out_val,
                        )
                        # Ventilation output at rest level (raw ~13 = 5%): isOn says 'true' but the
                        # ventilation is physically OFF; seed the switch as OFF.
                        if is_on and dsuid in vent_dsuids and _vent_output_is_off(seed_out_val):
                            resolved = False
                            self._device_on_states[dsuid] = False
                            _LOGGER.info(
                                "Ventilation UMR200 %s (%s): getState.isOn=true but output raw=%s "
                                "at/below %d%% rest threshold -> switch seeded as OFF (matches "
                                "ventilation status sensor)",
                                dsuid[:12], dev.get("name", ""), seed_out_val,
                                VENTILATION_ON_THRESHOLD_PCT,
                            )
                        elif is_on and seed_out_val == 0:
                            # A non-ventilation actuator with isOn=true but
                            # getOutputValue=0 at seed is physically OFF. Seeding OFF
                            # makes old_on False, so the runtime skip (old_on == is_on)
                            # does not apply and the next cycle reads it again.
                            resolved = False
                            self._device_on_states[dsuid] = False
                            _LOGGER.info(
                                "Joker actuator %s (%s): getState.isOn=true but getOutputValue=0 "
                                "(relay physically OFF) -> switch seeded as OFF",
                                dsuid[:12], dev.get("name", ""),
                            )
                    elif old_on != resolved:
                        # External change without a callScene event (or missed during an event-loop
                        # reconnect), caught by the live getState refresh.
                        _LOGGER.info(
                            "Joker actuator output CHANGED (external, live getState): %s (%s) on=%s (was %s)",
                            dsuid[:12], dev.get("name", ""), resolved, old_on,
                        )
                except Exception as err:
                    _LOGGER.debug("Joker actuator live state fetch failed %s: %s", dsuid, err)

        # One summary line per cycle with count and names of newly divergent
        # actuators; per-actuator details are at DEBUG.
        if newly_divergent:
            # The first runtime cycle after setup sees every already-divergent actuator as
            # new (the set starts empty), so log that at INFO; only divergence that appears
            # during operation is a WARNING.
            first_runtime_cycle = not confirm_startup and self._joker_confirm_run == 1
            log = _LOGGER.info if first_runtime_cycle else _LOGGER.warning
            log(
                "DIVERGENCE (%s): %d actuator(s) report getState.isOn=true while the relay "
                "output is physically OFF -> corrected to OFF: %s (details at DEBUG)",
                "first safety-net cycle after restart" if first_runtime_cycle else "during operation",
                len(newly_divergent), ", ".join(newly_divergent),
            )

        if not pending_confirm:
            return

        # Let the dSS rescan the ds485 bus, then re-read the doubtful 'false' values.
        await asyncio.sleep(JOKER_STARTUP_SETTLE_SECONDS)
        for zone_id, dsuid, dev in pending_confirm:
            is_on = False
            out_val = -1
            try:
                is_on = await self.api.get_device_state(dsuid)
            except Exception as err:
                _LOGGER.debug("Joker actuator settle getState failed %s: %s", dsuid, err)
            # Independent cross-check: raw relay output (0..255), > 0 = relay ON even if
            # getState.isOn is still 'false'. Rescues a false boot 'false'.
            try:
                out_val = await self.api.get_device_output_value(dsuid)
            except Exception as err:
                _LOGGER.debug("Joker actuator settle getOutputValue failed %s: %s", dsuid, err)
            resolved = bool(is_on) or (out_val > 0)
            self._device_on_states[dsuid] = resolved
            _LOGGER.debug(
                "[DS-DEBUG] Joker actuator %s live output state (after settle): getState=%s "
                "outputValue=%s -> %s",
                dsuid, is_on, out_val, resolved,
            )

    async def poll_binary_input_states(self) -> None:
        """Poll all device runtime info via the apartment/getDevices web API.

        Single HTTP call → updates binary input state (1=active, 2=inactive)
        AND the per-device ``on`` output state for every device. No dS-bus
        traffic because the dSS serves cached state.
        """
        try:
            devices = await self.api.get_all_devices_full()
        except Exception as err:
            _LOGGER.debug("Device poll failed: %s", err)
            return

        # NB: per-device power/energy is NOT read here — getDevices only returns a stale
        # cache (often 0 W). Live values come from deviceSensorValue events.

        # Parse binary inputs (1=active, 2=inactive)
        all_states: dict[str, int] = {}
        # For output devices (output_mode > 0), binaryInputs[0]["state"] can equal 1
        # for all devices in a zone when any scene fires, even those with output=0.
        # Store the per-device "on" flag from the same getDevices call so the binary
        # state can be cross-checked without extra API requests (issue #62).
        all_device_on: dict[str, bool] = {}
        for dev in devices:
            dsuid = dev.get("dSUID", "")
            if not dsuid:
                continue
            bi = dev.get("binaryInputs", [])
            if bi and "state" in bi[0]:
                all_states[dsuid] = bi[0]["state"]
            all_device_on[dsuid] = bool(dev.get("on", False))
            # Cache runtime output info for every device
            self._device_runtime[dsuid] = {
                "on": all_device_on[dsuid],
                "is_present": bool(dev.get("isPresent", True)),
                "is_valid": bool(dev.get("isValid", True)),
                "output_mode": int(dev.get("outputMode", 0) or 0),
            }

            # The OUTPUT state of a Joker actuator (switch) is deliberately NOT taken from
            # dev["on"]: getDevices returns a stale cache and would overwrite the live value.
            # Output state comes from live getState at startup, callScene events and the
            # live getState refresh (fetch_joker_actuator_states). This poll only handles
            # the binary INPUT (below).

        # Log poll results for debugging (every poll cycle at debug level)
        binary_devices = {d: dev for d, dev in self.devices.items() if dev.get("binary_inputs")}
        if binary_devices:
            _LOGGER.debug(
                "Binary poll: %d devices with binary inputs, %d states returned from API",
                len(binary_devices), len(all_states),
            )

        for dsuid, dev in self.devices.items():
            if not dev.get("binary_inputs"):
                continue
            bi_state = all_states.get(dsuid)
            if bi_state is None:
                _LOGGER.debug(
                    "Binary poll: no state for %s (%s) — dsuid not in API response. "
                    "Known API dsuids: %s",
                    dsuid[:12], dev.get("name", ""),
                    list(all_states.keys())[:5] if not all_states.get(dsuid) else "matched",
                )
                continue
            # dSS binary input: 1=active, 2=inactive -> INPUT slot (read by binary_sensor)
            is_active = (bi_state == 1)
            # Cross-check for output devices: getDevices can return binaryInputs[0]["state"]=1
            # for every device in a zone when a partial scene fires (zone goes active but only
            # some devices turn on). The per-device "on" flag in the same response reflects
            # individual output state and correctly reads False for physically-off devices.
            # Pure binary-input sensors (output_mode == 0, e.g. buttons, PIR) are not affected.
            if is_active and dev.get("output_mode", 0) > 0:
                if not all_device_on.get(dsuid, True):
                    _LOGGER.debug(
                        "Binary state suppressed: %s (%s) bi_state=1 but dev.on=False "
                        "(partial zone scene — issue #62)",
                        dsuid[:12], dev.get("name", ""),
                    )
                    is_active = False
            old_state = self._device_input_states.get(dsuid)
            self._device_input_states[dsuid] = is_active
            if old_state != is_active:
                _LOGGER.info(
                    "Binary input CHANGED: %s (%s) state=%d active=%s (was %s)",
                    dsuid[:12], dev.get("name", ""),
                    bi_state, is_active, old_state,
                )

    async def fetch_climate_data(self, skip_temp_prefetch: bool = False) -> None:
        """Fetch climate control status and config for zones. PRO.

        Tries all zones — not just those with GROUP_HEATING/GROUP_TEMP_CONTROL,
        because some setups (PLAN44, EnOcean, external actuators) have climate
        control configured at the zone level without heating-group devices.
        Also pre-fetches temperature values so the fallback in has_temp_control
        works at startup even when ControlMode is 0 (cooling mode).

        skip_temp_prefetch: when True, skip the getTemperatureControlValues
        pre-fetch because the caller already fetched it this cycle (the main
        poll _async_update_data does so before calling us). Removes a duplicate
        apartment-wide dSS call per poll cycle.
        """
        if not self.pro_enabled:
            return

        # Pre-fetch temperature values — needed as fallback when in cooling mode
        # (getTemperatureControlConfig2 may return ControlMode=0 while cooling is active)
        if not skip_temp_prefetch:
            try:
                temp_data = await self.api.get_temperature_values()
                for zone_data in temp_data:
                    zone_id = zone_data.get("id")
                    if zone_id is not None and zone_id > 0:
                        existing = self._temperatures.get(zone_id, {})
                        existing.update(zone_data)
                        self._temperatures[zone_id] = existing
            except Exception as err:
                _LOGGER.debug("Pre-fetch temperature values failed: %s", err)

        for zone_id, zone_info in self.zones.items():
            # Fetch config once per zone: zones with confirmed climate control are in
            # _climate_config, zones confirmed WITHOUT control in _climate_config_checked;
            # both are skipped so known answers are not re-queried every cycle.
            if (
                zone_id not in self._climate_config
                and zone_id not in self._climate_config_checked
            ):
                try:
                    config = await self.api.get_temperature_control_config(zone_id)
                    _LOGGER.info(
                        "Zone %d (%s) climate config: %s",
                        zone_id, zone_info["name"], config,
                    )
                    # Any non-empty config response = climate control present
                    # ControlMode can be int (0=off, >0=active) or string ("control")
                    control_mode = config.get("ControlMode", config.get("mode", ""))
                    if _is_climate_control_active(control_mode):
                        self._climate_config[zone_id] = config
                    else:
                        # Successful call but no active climate control: remember it. Only on
                        # success (not in the except branch), so a transient dSS error is retried.
                        self._climate_config_checked.add(zone_id)
                except DigitalStromApiError as err:
                    _LOGGER.debug(
                        "Zone %d (%s) no climate config: %s",
                        zone_id, zone_info["name"], err,
                    )
            # Only fetch status if zone has confirmed temp control
            if not self.has_temp_control(zone_id):
                _LOGGER.debug(
                    "Zone %d (%s) SKIP temp-control status: no temp_control "
                    "(config=%s groups=%s temps=%s)",
                    zone_id, zone_info["name"],
                    self._climate_config.get(zone_id),
                    self.zones.get(zone_id, {}).get("groups"),
                    self._temperatures.get(zone_id),
                )
                continue
            try:
                status = await self.api.get_temperature_control_status(zone_id)
                self._climate_status[zone_id] = status
                _LOGGER.debug(
                    "Zone %d (%s) temp-control status: %s", zone_id,
                    zone_info["name"], status,
                )
            except DigitalStromApiError:
                pass

        # Always poll heating_system_mode from the API each cycle.
        # stateChange events don't reliably fire for all mode transitions (e.g. cooling→heating),
        # so we re-read every fetch_climate_data() call to stay in sync.
        try:
            raw = await self.api.get_user_defined_states()
            for entry in raw:
                if entry.get("name") == "heating_system_mode":
                    state_val = str(entry.get("state", "")).lower()
                    value_val = entry.get("value")
                    new_cooling = (
                        state_val in ("inactive", "off", "cooling", "2") or value_val == 2
                    )
                    if new_cooling != self._heating_system_cooling:
                        self._heating_system_cooling = new_cooling
                        _LOGGER.info(
                            "heating_system_mode changed (polled): state=%s value=%s → cooling=%s",
                            state_val, value_val, self._heating_system_cooling,
                        )
                        self.async_update_listeners()
                    elif not self._heating_mode_initialized:
                        self._heating_system_cooling = new_cooling
                        _LOGGER.info(
                            "heating_system_mode initialized: state=%s value=%s → cooling=%s",
                            state_val, value_val, self._heating_system_cooling,
                        )
                    self._heating_mode_initialized = True
                    break
        except Exception as err:
            _LOGGER.debug("Could not fetch heating_system_mode: %s", err)

    async def fetch_sensor_data(self) -> dict | None:
        """Fetch apartment-wide sensor values (outdoor, per-zone). PRO.

        Returns the raw getSensorValues response so the caller can hand it to
        fetch_outdoor_weather and avoid a second identical apartment-wide call
        in the same poll cycle."""
        if not self.pro_enabled:
            return None
        try:
            data = await self.api.get_sensor_values()
            self._outdoor_sensors = data.get("outdoor", {})
            for zone_data in data.get("zones", []):
                zid = zone_data.get("id")
                if zid:
                    self._zone_sensors[zid] = zone_data
            # Mark this cycle's apartment cache as fresh. The per-device mapping is done
            # once, by fetch_device_sensors() right after this in the poll cycle.
            self._zone_sensors_fresh = True
            return data
        except DigitalStromApiError:
            return None

    async def fetch_circuit_data(self) -> None:
        """Fetch dSM circuit/meter information, per-circuit power and energy.

        Power: instantaneous Watts per dSM (via metering/getLatest).
        Energy: lifetime cumulative Watt-seconds per dSM (via circuit/getEnergyMeterValue).
        The energy values feed the HA Energy Dashboard via TOTAL_INCREASING sensors.
        """
        try:
            if not self._circuits:
                all_circuits = await self.api.get_circuits()
                # Diagnostics: all circuits + hwName + dSUID (DEBUG).
                _LOGGER.debug(
                    "All dSS circuits (%d): %s",
                    len(all_circuits),
                    " | ".join(f"{c.get('name','?')} [hw={c.get('hwName','?')}] dsuid={(c.get('dSUID','') or '')[:18]}"
                               for c in all_circuits),
                )
                # dSM20/dSM25/dSM12 meter; dSM11 is EOL and skipped. dSM12 returns valid W
                # and Wh via metering/getLatest.
                self._circuits = [
                    c for c in all_circuits
                    if c.get("hwName", "").startswith("dSM")
                    and not c.get("hwName", "").startswith("dSM11")
                ]
                _LOGGER.info(
                    "Metered dSM meters (after filter): %d — %s",
                    len(self._circuits),
                    ", ".join(f"{c.get('name','')} [{c.get('hwName','')}]" for c in self._circuits) or "(none)",
                )
            # Fetch power + cumulative energy for ALL meters in 2 calls instead of 2 per
            # circuit. metering/getLatest with from=.meters(all) returns one entry per meter,
            # tagged with its dSUID (equal to circuit["dSUID"]), so they map 1:1. Energy
            # (Wh) needs a separate call.
            def _index_by_id(values: list[dict] | None) -> dict[str, dict]:
                idx: dict[str, dict] = {}
                for v in values or []:
                    for key in (v.get("dSUID"), v.get("dsid")):
                        if key:
                            idx[key] = v
                return idx

            p_all = e_all = None
            try:
                p_all = await self.api.get_metering_latest(meter_dsuid=".meters(all)")
            except DigitalStromApiError:
                pass
            try:
                # Normalised metering API (Wh); getEnergyMeterValue returned a raw value with
                # a model-dependent unit.
                e_all = await self.api.get_metering_latest(
                    meter_dsuid=".meters(all)", meter_type="energy"
                )
            except DigitalStromApiError:
                pass
            p_idx = _index_by_id(p_all)
            e_idx = _index_by_id(e_all)

            for circuit in self._circuits:
                dsuid = circuit.get("dSUID", "")
                hw = circuit.get("hwName", "")
                if not dsuid:
                    continue
                pv = p_idx.get(dsuid)
                ev = e_idx.get(dsuid)
                # Fallback: a meter missing from the bulk response is fetched per dSM, so an
                # energy sensor is never silently lost. Normally it stays at 2 calls per cycle.
                if pv is None:
                    try:
                        r = await self.api.get_metering_latest(
                            meter_dsuid=f".meters({dsuid})"
                        )
                        pv = r[0] if r else None
                    except DigitalStromApiError:
                        pv = None
                if ev is None:
                    try:
                        r = await self.api.get_metering_latest(
                            meter_dsuid=f".meters({dsuid})", meter_type="energy"
                        )
                        ev = r[0] if r else None
                    except DigitalStromApiError:
                        ev = None
                if pv is not None:
                    self._circuit_power[dsuid] = int(pv.get("value", 0))
                if ev is not None:
                    wh = ev.get("value")
                    if wh and wh > 0:
                        self._circuit_energy_wh[dsuid] = int(wh)
                # Diagnostics: matched metering entry per dSM (DEBUG).
                _LOGGER.debug(
                    "dSM-meter %s [%s] dsuid=%s → power=%s | energy=%s",
                    circuit.get("name", ""), hw, dsuid, pv, ev,
                )
        except DigitalStromApiError as err:
            _LOGGER.debug("Circuit data fetch failed: %s", err)

    # =====================================================================
    # User Defined Actions & States
    # =====================================================================

    async def fetch_user_actions(self) -> None:
        """Fetch User Defined Actions from dSS — buttons in HA."""
        try:
            raw = await self.api.get_user_defined_actions()
        except DigitalStromApiError as err:
            _LOGGER.debug("User action fetch failed: %s", err)
            return
        # Keep only true User Defined Actions (created via Configurator addon)
        # and skip disabled entries
        filtered = [
            a for a in raw
            if a.get("source") == USER_ACTION_SOURCE
            and not a.get("disabled", False)
            and a.get("id")
            and a.get("name")
        ]
        # De-duplicate by id (keep first occurrence)
        seen: set[str] = set()
        unique: list[dict] = []
        for a in filtered:
            if a["id"] in seen:
                continue
            seen.add(a["id"])
            unique.append(a)
        self._user_actions = unique
        _LOGGER.info(
            "User defined actions: %d (of %d total events)",
            len(unique), len(raw),
        )

    async def fetch_timed_events(self) -> None:
        """Fetch dSS Timed Events (Configurator timers)."""
        try:
            entries = await self.api.get_timed_events()
        except DigitalStromApiError as err:
            _LOGGER.debug("Timed events fetch failed: %s", err)
            return
        self._timed_events = {e["id"]: e for e in entries}
        _LOGGER.info(
            "Configurator timers: %d imported",
            len(self._timed_events),
        )

    async def fetch_custom_states(self) -> None:
        """Fetch User Defined States created in the dSS Configurator.

        These are the entries shown under *Activities > User Defined States*
        in the Configurator. Their definitions (display name, set/reset
        labels) live in a script subtree; their current value comes from the
        addon-states subtree. We join them on the state id.
        """
        try:
            definitions = await self.api.get_custom_state_definitions()
        except DigitalStromApiError as err:
            _LOGGER.debug("Custom state definitions fetch failed: %s", err)
            return
        try:
            states = await self.api.get_addon_states(
                "system-addon-user-defined-states"
            )
        except DigitalStromApiError as err:
            _LOGGER.debug("Addon states fetch failed: %s", err)
            states = {}
        merged: dict[str, dict] = {}
        by_category: dict[str, int] = {}
        for d in definitions:
            sid = d["id"]
            lookup_key = d.get("lookup_key", sid)
            # Remember WHICH runtime key actually matched: that key is the name
            # the dSS itself registered the state under in /usr/addon-states, and
            # is therefore the authoritative name for a /json/state/set write.
            if lookup_key in states:
                runtime, runtime_name = states[lookup_key], lookup_key
            elif sid in states:
                runtime, runtime_name = states[sid], sid
            else:
                runtime, runtime_name = {}, None
            merged[sid] = {
                "id": sid,
                "name": d["name"] or f"State {sid}",
                "set_name": d["set_name"],
                "reset_name": d["reset_name"],
                "state": runtime.get("state", ""),
                "value": runtime.get("value"),
                "category": d.get("category", "custom-states"),
                "lookup_key": lookup_key,
                "runtime_name": runtime_name,
                "active_value": d.get("active_value"),
                "inactive_value": d.get("inactive_value"),
            }
            by_category[d.get("category", "?")] = by_category.get(d.get("category", "?"), 0) + 1
        self._custom_states = merged
        _LOGGER.info(
            "Configurator User Defined States: %d imported (%s)",
            len(merged),
            ", ".join(f"{c}={n}" for c, n in by_category.items()),
        )

    async def fetch_user_states(self) -> None:
        """Fetch User Defined / apartment-wide states from dSS — sensors in HA.

        System states that are already exposed via dedicated entities
        (rain, alarms, presence, etc.) are skipped — see SKIP_USER_STATES.
        """
        try:
            raw = await self.api.get_user_defined_states()
        except DigitalStromApiError as err:
            _LOGGER.debug("User state fetch failed: %s", err)
            return
        for entry in raw:
            name = entry.get("name", "")
            if not name or name in SKIP_USER_STATES:
                continue
            self._user_states[name] = {
                "state": entry.get("state", ""),
                "value": entry.get("value"),
            }
        _LOGGER.info(
            "User defined states: %d imported (of %d total)",
            len(self._user_states), len(raw),
        )

    # Zone-level sensor keys (pre-scaled by the dSS) → HA sensor type.
    _ZONE_SENSOR_KEY_MAP = {
        "TemperatureValue": SENSOR_TEMPERATURE,
        "HumidityValue": SENSOR_HUMIDITY,
        "CO2concentrationValue": SENSOR_CO2,
        "BrightnessValue": SENSOR_BRIGHTNESS,
    }

    @staticmethod
    def _zone_sensor_entries(zone_data: dict) -> list[dict]:
        """Named-key sensor entries for one zone, tolerant of both dSS shapes.

        Both /json/zone/getSensorValues and the per-zone blocks of
        /json/apartment/getSensorValues expose their readings as a "values"
        list of {SensorNameValue: x} dicts. If a caller hands us a flat dict
        (a zone block without a "values" list), we wrap it so the exact same
        extraction works either way — no assumption about which shape it is."""
        if not isinstance(zone_data, dict):
            return []
        values = zone_data.get("values")
        if isinstance(values, list):
            return values
        return [zone_data]

    def _map_zone_sensor_data(self, zone_id: int, zone_info: dict, zone_data: dict) -> int:
        """Map one zone's pre-scaled readings onto the zone's devices.

        Returns the number of values applied."""
        found = 0
        for entry in self._zone_sensor_entries(zone_data):
            if not isinstance(entry, dict):
                continue
            for key, stype in self._ZONE_SENSOR_KEY_MAP.items():
                if key not in entry:
                    continue
                try:
                    val = round(float(entry[key]), 2)
                except (TypeError, ValueError):
                    continue
                # First device in this zone that has this sensor type.
                dsuid = self._find_device_with_sensor(zone_info, stype)
                if dsuid:
                    self._device_sensor_values.setdefault(dsuid, {})[stype] = val
                    found += 1
        return found

    def map_zone_sensors_to_devices(self) -> None:
        """PRO: derive per-device temp/humidity/CO2/brightness from the
        apartment getSensorValues already fetched this cycle (self._zone_sensors).

        This is the exact same data the FREE per-zone loop would gather, so for
        PRO installs it lets us skip the extra get_zone_sensor_values call per
        zone every cycle — that apartment-wide call runs anyway for the outdoor/
        climate read."""
        found_count = 0
        for zone_id, zone_info in self.zones.items():
            zone_data = self._zone_sensors.get(zone_id)
            if zone_data:
                found_count += self._map_zone_sensor_data(zone_id, zone_info, zone_data)
        _LOGGER.debug("Mapped %d device sensor values from apartment cache", found_count)

    async def fetch_device_sensors(self) -> None:
        """Fetch device sensor values (Ulux, thermostats, etc.), zone-level.

        The dSS pre-scales all values — no manual bus-encoding needed.
        After startup, real-time updates come via deviceSensorValue events
        (sensorValueFloat, also pre-scaled).

        PRO: reuse the apartment-wide getSensorValues that fetch_sensor_data()
        fetched EARLIER THIS SAME cycle (self._zone_sensors) and map it once —
        no per-zone get_zone_sensor_values calls. The freshness flag ensures
        (1) only the current cycle's data is mapped, once per cycle, and (2) if
        the apartment fetch failed this cycle the per-zone loop runs instead of
        reusing an ageing cache. FREE: the per-zone loop is the only option (get_zone_sensor_values
        is license-free; get_sensor_values is PRO-only), so it always runs for
        free installs."""
        if self.pro_enabled and self._zone_sensors_fresh:
            self.map_zone_sensors_to_devices()
            return

        found_count = 0
        for zone_id, zone_info in self.zones.items():
            try:
                data = await self.api.get_zone_sensor_values(zone_id)
            except (DigitalStromApiError, DigitalStromAuthError):
                continue
            found_count += self._map_zone_sensor_data(zone_id, zone_info, data)

        _LOGGER.debug("Polled %d sensor values from zone API", found_count)
        # Per-device power/energy is event-driven only (see _power_poll_loop).

    async def _power_poll_loop(self) -> None:
        """Per-device power polling is DISABLED — events only (deviceSensorValue).

        getSensorValue2 is an expensive SERIAL s485-bus read (~1.4s each). Polling it
        STARVES the dSS metering controller and corrupts dSM energy on newer meters
        (dSM20/25). Per-device power therefore comes only from deviceSensorValue
        events; the dSM meters provide per-circuit power/energy."""
        _LOGGER.info("Per-device power: events-only (no getSensorValue2 polling, bus free for metering)")
        return

    async def fetch_device_power_sensors(self) -> None:
        """Fast startup seed from structure data only — NO live getSensorValue2 calls.

        getSensorValue2 is an expensive s485-bus read (~1.4s each); doing a live round for
        all metering devices here BLOCKED setup for minutes on large installs. Live values
        come from deviceSensorValue events."""
        seeded = 0
        for dsuid, dev in self.devices.items():
            for sensor in dev.get("sensors", []):
                stype = sensor.get("type")
                if stype not in (SENSOR_ACTIVE_POWER, SENSOR_ACTIVE_ENERGY):
                    continue
                val = sensor.get("value")
                if val is not None:
                    try:
                        self._device_sensor_values.setdefault(dsuid, {})[stype] = round(float(val), 2)
                        seeded += 1
                    except (TypeError, ValueError):
                        pass
        _LOGGER.debug("Startup power seed: %d devices from structure (no API calls)", seeded)

    def _find_device_with_sensor(self, zone_info: dict, sensor_type: int) -> str | None:
        """Find the first device in a zone that has a given sensor type."""
        for dsuid in zone_info.get("devices", []):
            dev = self.devices.get(dsuid, {})
            for sensor in dev.get("sensors", []):
                if sensor.get("type") == sensor_type:
                    return dsuid
        return None

    def get_scene_display_name(self, zone_id: int, group: int, scene_nr: int) -> str:
        """Get display name: dS custom name or group-specific default."""
        custom = self.scene_names.get((zone_id, group, scene_nr))
        if custom:
            return custom
        if group == GROUP_SHADE:
            return NAMED_SCENES_SHADE.get(scene_nr, AREA_SCENE_NAMES.get(scene_nr, f"Scene {scene_nr}"))
        if group == GROUP_HEATING:
            return GROUP_HEATING_SCENES.get(scene_nr, AREA_SCENE_NAMES.get(scene_nr, f"Scene {scene_nr}"))
        return NAMED_SCENES.get(scene_nr, AREA_SCENE_NAMES.get(scene_nr, f"Scene {scene_nr}"))

    # =====================================================================
    # State accessors
    # =====================================================================

    @property
    def consumption(self) -> int:
        return self._consumption

    @property
    def outdoor_sensors(self) -> dict:
        return self._outdoor_sensors

    @property
    def circuits(self) -> list[dict]:
        return self._circuits

    def has_temp_control(self, zone_id: int) -> bool:
        """Check if zone has temperature control vs dumb heating.

        Priority:
        1. Climate config from getTemperatureControlConfig2 (most reliable, but
           returns ControlMode=0 when system is in cooling mode)
        2. Zone groups from dSS structure — GROUP_TEMP_CONTROL (48) or
           GROUP_COOLING (9) always mean temperature control, regardless of mode
        3. Temperature values (TemperatureValue / NominalValue) as last resort
        """
        # Memoize: once a climate zone, always a climate zone, so the per-zone status
        # (incl. ControlValue) stays polled after the dSS switches to cooling
        # (where getTemperatureControlConfig2 returns ControlMode=0).
        if zone_id in self._temp_control_zones:
            return True

        result = False
        # Primary: climate config present = has temp control
        if self._climate_config.get(zone_id):
            result = True
        else:
            # Reliable fallback: zone groups from dSS structure (available at
            # startup, independent of API calls that may fail in cooling mode)
            groups = self.zones.get(zone_id, {}).get("groups", set())
            if groups & {GROUP_TEMP_CONTROL, GROUP_COOLING}:
                result = True
            else:
                # Last resort: temperature values (periodic poll / pre-fetch)
                data = self._temperatures.get(zone_id)
                if data:
                    tv = data.get("TemperatureValue")
                    nv = data.get("NominalValue")
                    if (tv is not None and tv > 0) or (nv is not None and nv > 0):
                        result = True

        if result:
            self._temp_control_zones.add(zone_id)
        return result

    def get_temperature(self, zone_id: int) -> float | None:
        """Get target/nominal (setpoint) temperature for a zone.

        Polled sources, in order — so the setpoint survives the gap between
        Thanos stateChange events. Right after a heating/cooling changeover or a
        restart the apartment temp-control values briefly read 0/None; the
        per-zone status keeps working.
        1. apartment getTemperatureControlValues (NominalValue)
        2. per-zone getTemperatureControlStatus (NominalValue)
        """
        # Guard the comparison: right after a dSS restart NominalValue can be
        # present but explicitly None (dict.get only substitutes the default when
        # the key is absent). None > 0 would raise TypeError, which — raised from
        # a climate entity's async_write_ha_state inside async_update_listeners —
        # aborts the whole listener loop and leaves every entity registered after
        # it (all power/energy sensors) unavailable. Fall through to None instead.
        data = self._temperatures.get(zone_id)
        if data:
            nv = data.get("NominalValue")
            if isinstance(nv, (int, float)) and not isinstance(nv, bool) and nv > 0:
                return nv
        status = self._climate_status.get(zone_id)
        if status:
            nv = status.get("NominalValue")
            if isinstance(nv, (int, float)) and not isinstance(nv, bool) and nv > 0:
                return nv
        return None

    def _zone_device_temperature(self, zone_id: int) -> float | None:
        """Temperature from any device sensor in the zone (polled)."""
        zone_info = self.zones.get(zone_id, {})
        for dsuid in zone_info.get("devices", []):
            dev_sensors = self._device_sensor_values.get(dsuid, {})
            if SENSOR_TEMPERATURE in dev_sensors:
                return dev_sensors[SENSOR_TEMPERATURE]
        return None

    def get_current_temperature(self, zone_id: int) -> float | None:
        """Get actual measured temperature for a zone.

        Tries every polled source so the value survives the gap between Thanos
        stateChange events. After a changeover/restart the apartment temp-control
        values briefly read 0/None, but the per-zone status, the apartment sensor
        poll and the device sensors keep delivering a reading.
        """
        data = self._temperatures.get(zone_id)
        if data:
            # Prefer TemperatureValue from getTemperatureControlValues
            tv = data.get("TemperatureValue")
            if tv and tv > 0:
                return tv
            # Sensor event data
            sv = data.get("sensorValue")
            if sv and sv > 0:
                return sv
        # Per-zone getTemperatureControlStatus (polled each cycle)
        status = self._climate_status.get(zone_id)
        if status:
            tv = status.get("TemperatureValue")
            if tv and tv > 0:
                return tv
        # Apartment getSensorValues per-zone reading (polled)
        zs = self._zone_sensors.get(zone_id)
        if zs:
            tv = zs.get("TemperatureValue")
            if tv and tv > 0:
                return tv
        # Device temperature sensors in the zone (polled / events)
        return self._zone_device_temperature(zone_id)

    def get_any_temperature(self, zone_id: int) -> float | None:
        """Get any available temperature for a zone (regardless of temp control).

        Used for rooms that have a temperature sensor but no heating/temp control.
        Checks: TemperatureValue, sensorValue from events, device sensors.
        """
        # get_current_temperature now already covers temp-control data, the
        # per-zone status, the apartment sensor poll and device sensors.
        return self.get_current_temperature(zone_id)

    def get_control_value(self, zone_id: int) -> float | None:
        """Get the signed zone control value: negative = cooling, positive = heating.

        Also works in cooling mode. Source: apartment getTemperatureControlValues
        first, else the per-zone getTemperatureControlStatus (filled even when the
        apartment poll returns ControlMode=0, e.g. while cooling).
        """
        data = self._temperatures.get(zone_id)
        if data and data.get("ControlValue") is not None:
            return data["ControlValue"]
        status = self._climate_status.get(zone_id)
        if status and status.get("ControlValue") is not None:
            return status["ControlValue"]
        return None

    def get_climate_status(self, zone_id: int) -> dict | None:
        return self._climate_status.get(zone_id)

    def get_climate_config(self, zone_id: int) -> dict | None:
        return self._climate_config.get(zone_id)

    @property
    def is_cooling_mode(self) -> bool:
        """True when the heating system is in cooling mode (detected via event)."""
        return self._heating_system_cooling

    def get_zone_sensor(self, zone_id: int) -> dict:
        return self._zone_sensors.get(zone_id, {})

    def get_circuit_power(self, dsuid: str) -> int:
        return self._circuit_power.get(dsuid, 0)

    def get_circuit_energy_kwh(self, dsuid: str) -> float | None:
        """Cumulative energy for a single dSM in kWh (TOTAL_INCREASING)."""
        wh = self._circuit_energy_wh.get(dsuid)
        if wh is None or wh <= 0:
            return None
        return round(wh / 1000, 3)  # Wh → kWh

    @property
    def apartment_energy_kwh(self) -> float | None:
        """Sum of all dSM cumulative energy values, in kWh.

        Returns None until at least one meter has reported a value.
        """
        if not self._circuit_energy_wh:
            return None
        total = sum(v for v in self._circuit_energy_wh.values() if v > 0)
        if total <= 0:
            return None
        return round(total / 1000, 3)  # Wh → kWh

    @property
    def user_actions(self) -> list[dict]:
        return self._user_actions

    @property
    def user_states(self) -> dict[str, dict]:
        return self._user_states

    def get_user_state(self, name: str) -> dict | None:
        return self._user_states.get(name)

    @property
    def timed_events(self) -> dict[str, dict]:
        """Configurator timers."""
        return self._timed_events

    def get_timed_event(self, event_id: str) -> dict | None:
        return self._timed_events.get(event_id)

    async def set_timer_enabled(self, event_id: str, enabled: bool) -> None:
        """Toggle a Configurator timer on/off and update the local cache."""
        await self.api.set_timed_event_enabled(event_id, enabled)
        if event_id in self._timed_events:
            self._timed_events[event_id]["enabled"] = enabled
            self.async_update_listeners()

    async def run_timer_once(self, event_id: str) -> int:
        """Execute all configured actions of a timer immediately.

        Returns the number of actions executed. Honours per-action delay
        (in seconds). The timer's schedule and enabled state are not
        touched — this is a one-off manual fire.
        """
        actions = await self.api.get_timer_actions(event_id)
        executed = 0
        for action in actions:
            delay = action.get("delay", 0) or 0
            if delay > 0:
                await asyncio.sleep(delay)
            atype = action.get("type")
            try:
                if atype == "zone-scene":
                    await self.api.call_scene(
                        int(action.get("zone", 0)),
                        int(action.get("group", 1)),
                        int(action.get("scene", 0)),
                    )
                elif atype == "device-scene":
                    dsuid = action.get("dsuid")
                    if dsuid:
                        await self.api.device_call_scene(
                            dsuid, int(action.get("scene", 0))
                        )
                else:
                    _LOGGER.warning(
                        "Timer %s: unsupported action type '%s' — skipped",
                        event_id, atype,
                    )
                    continue
                executed += 1
            except DigitalStromApiError as err:
                _LOGGER.error(
                    "Timer %s action %s failed: %s",
                    event_id, action.get("index"), err,
                )
        return executed

    @property
    def custom_states(self) -> dict[str, dict]:
        """Configurator-defined User Defined States."""
        return self._custom_states

    def get_custom_state(self, state_id: str) -> dict | None:
        return self._custom_states.get(state_id)

    def update_custom_state_runtime(
        self, state_id: str, state: str, value: int | None,
    ) -> None:
        """Update the runtime state/value of a custom state (called from events)."""
        if state_id in self._custom_states:
            self._custom_states[state_id]["state"] = state
            self._custom_states[state_id]["value"] = value

    def _find_custom_state_by_key(self, key: str) -> str | None:
        """Return the state id whose id OR lookup_key matches the given key."""
        if key in self._custom_states:
            return key
        for sid, data in self._custom_states.items():
            if data.get("lookup_key") == key:
                return sid
        return None

    def friendly_state_name(self, state_name: str) -> str:
        """Render a human-readable name for a dSS state.

        ``dev.<dsuid>.status.<thing>`` and ``dev.<dsuid>.<thing>`` states are
        per-device states. We look up the device name from the structure and
        suffix the trailing component, e.g.
        ``dev.22cc..78271b174f00.status.playbacktype`` →
        ``Sonos Living PlaybackType``.
        """
        parts = state_name.split(".")
        if len(parts) >= 3 and parts[0] == "dev":
            dsuid = parts[1]
            dev = self.devices.get(dsuid)
            if dev and dev.get("name"):
                suffix = parts[-1].replace("_", " ").title()
                return f"{dev['name']} {suffix}"
        # Apartment-level state (no dev. prefix) or an unresolved dev state: use a
        # known translation key/label, else a cleaned name (underscores -> spaces,
        # capitalised), so no entity shows a raw technical key.
        if state_name in USER_STATE_LABELS:
            return USER_STATE_LABELS[state_name]
        return state_name.replace("_", " ").title()

    def get_device_sensor_value(self, dsuid: str, sensor_type: int) -> float | None:
        """Get a device sensor value by type."""
        return self._device_sensor_values.get(dsuid, {}).get(sensor_type)

    def zone_on_after_scene(self, zone_id: int, group: int, scene: int) -> bool:
        """Decide whether a zone is on after a callScene, area-aware (#26).

        Switching off one area sends an area-off scene (1-4) that turns only that
        area off:
          - scene 0 (SCENE_OFF): whole zone off;
          - area on (6-9): that area on -> zone on;
          - area off (1-4): that area off -> zone off once ALL known areas are off
            (unless the zone is on via a preset 'broadcast');
          - any other scene (presets): whole zone on.
        If unsure (area off with nothing tracked) 'on' follows the broadcast flag.
        """
        key = (zone_id, group)
        if scene == SCENE_OFF:
            self._zone_areas_on[key] = set()
            self._zone_broadcast_on[key] = False
            return False
        if scene in AREA_ON_SCENES:
            self._zone_areas_on.setdefault(key, set()).add(AREA_ON_SCENES[scene])
            return True
        if scene in AREA_OFF_SCENES:
            areas = self._zone_areas_on.setdefault(key, set())
            areas.discard(AREA_OFF_SCENES[scene])
            return bool(areas) or self._zone_broadcast_on.get(key, False)
        # Any other scene = whole-zone preset -> on
        self._zone_broadcast_on[key] = True
        return True

    def get_zone_state(self, zone_id: int, group: int) -> dict[str, Any]:
        return self._zone_states.get((zone_id, group), {"scene": None, "value": None})

    def set_zone_state(self, zone_id: int, group: int, **kwargs: Any) -> None:
        key = (zone_id, group)
        if key not in self._zone_states:
            self._zone_states[key] = {"scene": None, "value": None}
        self._zone_states[key].update(kwargs)

    def note_zone_set_value(self, zone_id: int, group: int, value: int) -> None:
        """Record that HA set the zone output with setValue (no scene call).

        value > 0 marks the zone as 'on by value', so a stale zone.N.light=inactive
        does not switch the HA light back off; value 0 removes the mark."""
        key = (zone_id, group)
        if value > 0:
            self._zone_value_on.add(key)
        else:
            self._zone_value_on.discard(key)

    def clear_zone_set_value(self, zone_id: int, group: int) -> None:
        """A scene was called for the zone: zone.N.light is authoritative again."""
        self._zone_value_on.discard((zone_id, group))

    def get_device_on_state(self, dsuid: str) -> bool | None:
        """Get individual device OUTPUT on/off state (Joker-actor switch)."""
        return self._device_on_states.get(dsuid)

    def get_device_input_state(self, dsuid: str) -> bool | None:
        """Get individual device BINARY-INPUT active state (Joker binary_sensor)."""
        return self._device_input_states.get(dsuid)

    def get_device_runtime(self, dsuid: str) -> dict | None:
        """Get last-known runtime info for a device (on, is_present, ...)."""
        return self._device_runtime.get(dsuid)

    def set_device_on_state(self, dsuid: str, is_on: bool) -> None:
        """Set individual device OUTPUT on/off state (Joker-actor switch)."""
        self._device_on_states[dsuid] = is_on

    def set_device_input_state(self, dsuid: str, is_active: bool) -> None:
        """Set individual device BINARY-INPUT active state (Joker binary_sensor)."""
        self._device_input_states[dsuid] = is_active

    # Apartment state accessors (PRO)

    @property
    def apartment_presence(self) -> int | None:
        """Current presence scene number (71=Present, 72=Absent, etc.)."""
        return self._apartment_presence

    @property
    def apartment_alarms(self) -> set[int]:
        """Set of active alarm scene numbers."""
        return self._apartment_alarms

    def set_apartment_presence(self, scene: int) -> None:
        self._apartment_presence = scene

    def is_alarm_active(self, scene: int) -> bool:
        return scene in self._apartment_alarms

    def is_apartment_state_active(self, name: str) -> bool:
        """Whether a dSS apartment system state (fire/rain/frost/hail/wind) is active."""
        return self._apartment_states.get(name, False)

    async def set_apartment_state(self, name: str, active: bool) -> None:
        """Set a dSS apartment system state, then update locally (optimistic)."""
        await self.api.set_apartment_state(name, active)
        self._apartment_states[name] = active
        self.async_update_listeners()

    async def set_custom_state(self, state_id: str, active: bool) -> None:
        """Set a Configurator User Defined State, optimistic local update.

        is_on on the switch reads the real addon-state back on the next fetch,
        so if the dSS ignores the write the switch returns to its true state.
        """
        # /json/state/set addresses a state by NAME, and it is not certain under which
        # name the dSS registers a manual custom state. So try the finite set of real
        # identifiers the dSS gave for this state, most likely first, and use the first
        # one it accepts. Every attempt + dSS answer is logged.
        cs = self._custom_states.get(state_id) or {}
        category = cs.get("category", "custom-states")

        if category != "custom-states":
            # Sensor/computed categories: completeName is the key.
            write_name = cs.get("lookup_key") or state_id
            _LOGGER.debug("[DS-DEBUG] set_custom_state id=%s category=%s -> write_name=%s active=%s",
                         state_id, category, write_name, active)
            await self.api.set_custom_state(write_name, active)
        else:
            # Candidate names (deduplicated, None removed), most likely first. The dS app
            # addresses the state by its NUMERIC id via the addon parameter, so id first;
            # the others are fallbacks for states registered under another key.
            #  1) id            = numeric id (what the dS app uses)
            #  2) runtime_name  = name under which /usr/addon-states knows the state
            #  3) name          = display name
            #  4) lookup_key    = completeName if present
            candidates = []
            for cand in (state_id, cs.get("runtime_name"), cs.get("name"),
                         cs.get("lookup_key")):
                if cand and cand not in candidates:
                    candidates.append(cand)
            _LOGGER.debug("[DS-DEBUG] set_custom_state id=%s category=%s name=%s "
                         "runtime_name=%s lookup_key=%s -> candidates=%s active=%s",
                         state_id, category, cs.get("name"), cs.get("runtime_name"),
                         cs.get("lookup_key"), candidates, active)
            write_name = None
            attempts: list[str] = []
            for cand in candidates:
                try:
                    await self.api.set_custom_state(cand, active)
                    write_name = cand
                    _LOGGER.debug("[DS-DEBUG] custom-state write ACCEPTED by dSS with name=%s", cand)
                    break
                except DigitalStromApiError as err:
                    attempts.append(f"name={cand!r} -> {err}")
                    _LOGGER.warning("[DS-DEBUG] custom-state write REJECTED with name=%s: %s", cand, err)
            if write_name is None:
                # No candidate worked: put everything (category, every name tried + the dSS
                # answer, the addon state names registered in the dSS) into the ONE exception
                # that switch.py logs, so a single log line holds the full picture.
                try:
                    live = await self.api.get_addon_states("system-addon-user-defined-states")
                    registered = sorted(live.keys())
                except DigitalStromApiError:
                    registered = ["<addon-states query failed>"]
                _LOGGER.error(
                    "[DS-DEBUG] custom-state write failed for id=%s with all candidates %s. "
                    "Addon state names registered in the dSS: %s",
                    state_id, candidates, registered,
                )
                raise DigitalStromApiError(
                    f"custom-state id={state_id} category={category} "
                    f"not writable via /json/state/set — the dSS rejects EVERY identifier "
                    f"(a mechanism/permission issue, not a naming one: the state "
                    f"exists and switches in the DS app). Tried: [{'; '.join(attempts)}]. "
                    f"Addon state names registered on the dSS: {registered}"
                )

        if state_id in self._custom_states:
            self._custom_states[state_id]["state"] = "active" if active else "inactive"
            self._custom_states[state_id]["value"] = 1 if active else 2
        self.async_update_listeners()

    def set_apartment_state_local(self, name: str, active: bool) -> None:
        """Optimistically flag a system state locally WITHOUT writing to the dSS
        (used after a callScene trigger). The real value is corrected on the next
        /usr/states fetch — so if the dSS ignored the scene, is_on flips back to off."""
        self._apartment_states[name] = active

    @staticmethod
    def _norm_state(value) -> bool:
        """Normalise a /usr/states value to active=True. Handles dSS int (1=active,
        2=inactive), bool (day/night, daylight) and str (active/on/day vs inactive/off)."""
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return int(value) == 1
        if isinstance(value, str):
            return value.strip().lower() in ("active", "on", "true", "1", "day")
        return False

    def _is_tracked_state(self, name: str) -> bool:
        return (
            name in APARTMENT_SYSTEM_STATES
            or name in APARTMENT_ENV_STATES
            or bool(MOTION_STATE_RE.match(name))
            or name.endswith((".status.malfunction", ".status.service"))
        )

    async def fetch_dss_states(self) -> None:
        """One property query for all /usr/states; populate the tracked ones and
        discover the dynamic sets (motion zones, malfunction/service)."""
        states = await self.api.get_all_states()
        motion, malf, serv = [], [], []
        light_changed = False
        for s in states:
            name = s.get("name", "")
            if not name:
                continue
            # Forward zone.N.light to _zone_states at (re)start and every cycle, but only
            # the positive `active` (is_on=True). A polled `inactive` forces nothing OFF:
            # firmware 1.19.13 reports inactive after callScene(force=true) while the zone is
            # lit (#57, #63). Real OFF transitions always arrive as a live stateChange event.
            zl = _ZONE_LIGHT_STATE.match(name)
            if zl:
                zl_zone = int(zl.group(1))
                raw = s.get("value")
                raw_str = str(raw).strip().lower()
                if raw_str in ("2", "inactive", "off", "false"):
                    zl_on = False
                elif raw_str in ("1", "active", "on", "true"):
                    zl_on = True
                else:
                    zl_on = None
                if zl_on is not None and zl_zone in self.zones:
                    cur = self.get_zone_state(zl_zone, GROUP_LIGHT).get("is_on")
                    if zl_on is True:
                        # dSS back in step with the output (scene called)
                        self.clear_zone_set_value(zl_zone, GROUP_LIGHT)
                    if zl_on is True and cur is not True:
                        self.set_zone_state(zl_zone, GROUP_LIGHT, is_on=True)
                        light_changed = True
                        _LOGGER.debug(
                            "fetch_dss_states: zone.%d.light=active -> light ON",
                            zl_zone,
                        )
                continue
            m = MOTION_STATE_RE.match(name)
            if m:
                motion.append(int(m.group(1)))
            elif name.endswith(".status.malfunction"):
                malf.append(name)
            elif name.endswith(".status.service"):
                serv.append(name)
            elif name not in APARTMENT_SYSTEM_STATES and name not in APARTMENT_ENV_STATES:
                continue
            self._apartment_states[name] = self._norm_state(s.get("value"))
        self._motion_zones = sorted(set(motion))
        self._malfunction_names = malf
        self._service_names = serv
        if light_changed:
            self.async_update_listeners()

    async def fetch_outdoor_weather(self, data: dict | None = None) -> None:
        """Weather-service outdoor temperature + sun position (PRO). One call.

        data: an already-fetched getSensorValues response to reuse instead of
        making a fresh call. The main poll passes the result of
        fetch_sensor_data() here so getSensorValues runs only once per cycle.
        Standalone callers pass nothing and we fetch."""
        try:
            res = data if data is not None else await self.api.get_sensor_values()
            outdoor = res.get("outdoor", {}) if isinstance(res, dict) else {}
            for k in ("temperature", "sunazimuth", "sunelevation"):
                node = outdoor.get(k)
                if isinstance(node, dict) and node.get("value") is not None:
                    self._outdoor[k] = node["value"]
        except Exception as err:
            _LOGGER.debug("Outdoor weather fetch failed: %s", err)

    @property
    def motion_zones(self) -> list[int]:
        return self._motion_zones

    def motion_active(self, zone_id: int) -> bool:
        return self._apartment_states.get(f"zone.{zone_id}.motion", False)

    def malfunction_active(self) -> bool:
        return any(self._apartment_states.get(n) for n in self._malfunction_names)

    def service_active(self) -> bool:
        return any(self._apartment_states.get(n) for n in self._service_names)

    def _affected_zones(self, names: list[str]) -> list[str]:
        out = []
        for n in names:
            if self._apartment_states.get(n):
                z = n.split(".")
                out.append(f"zone {z[1]} group {z[3]}" if len(z) > 3 else n)
        return out

    @property
    def malfunction_zones(self) -> list[str]:
        return self._affected_zones(self._malfunction_names)

    @property
    def service_zones(self) -> list[str]:
        return self._affected_zones(self._service_names)

    def outdoor_value(self, key: str) -> float | None:
        return self._outdoor.get(key)

    async def fetch_apartment_state(self) -> None:
        """Poll apartment presence state from dSS (free + pro, every cycle).

        stateChange events don't reliably fire on restart or when the dSS
        presence scene is set externally, so we re-read every poll cycle.
        """
        try:
            scene = await self.api.get_last_called_scene(0, 0)
            if scene >= 0 and scene in PRESENCE_SCENE_NUMBERS:
                if self._apartment_presence is None:
                    self._apartment_presence = scene
                    _LOGGER.info("Apartment presence initialized: scene %d", scene)
                elif scene != self._apartment_presence:
                    _LOGGER.info(
                        "Apartment presence changed (polled): %d → %d",
                        self._apartment_presence, scene,
                    )
                    self._apartment_presence = scene
                    self.async_update_listeners()
        except Exception as err:
            _LOGGER.debug("Could not poll apartment presence: %s", err)

    async def call_apartment_scene(self, scene: int) -> None:
        """Raise an apartment-wide system scene (Panic, Fire/Brand, Alarm 1-4, Presence).

        Uses /json/apartment/callScene so the scene fans out across ALL zones. The old
        zone/callScene(id=0) only hit the broadcast group on zone 0 — Panic worked that
        way but Alarm/Fire didn't propagate."""
        await self.api.apartment_call_scene(scene)

    async def undo_apartment_scene(self, scene: int) -> None:
        """Undo an apartment-wide system scene (explicit scene number)."""
        await self.api.apartment_undo_scene(scene)

    def get_joker_devices_in_zone(self, zone_id: int) -> list[dict]:
        """Get all Joker (group 8) devices in a zone."""
        zone_info = self.zones.get(zone_id, {})
        result = []
        for dsuid in zone_info.get("devices", []):
            dev = self.devices.get(dsuid)
            if dev and GROUP_JOKER in dev.get("groups", []):
                result.append(dev)
        return result

    def get_joker_actuators_in_zone(self, zone_id: int) -> list[dict]:
        """Get Joker devices that are actuators (outputMode > 0)."""
        return [d for d in self.get_joker_devices_in_zone(zone_id)
                if d.get("output_mode", 0) > 0]

    def get_joker_sensors_in_zone(self, zone_id: int) -> list[dict]:
        """Get Joker devices that are sensors (outputMode == 0, have binaryInputs).

        Devices with outputMode == 0 but NO binaryInputs are wall buttons/switches
        (TKM200, TKM210, etc.) and should not appear as entities in HA.
        """
        return [d for d in self.get_joker_devices_in_zone(zone_id)
                if d.get("output_mode", 0) == 0 and d.get("binary_inputs")]

    def get_joker_binary_input_devices_in_zone(self, zone_id: int) -> list[dict]:
        """Get Joker devices with binaryInputs AND outputMode > 0.

        Some devices (EnOcean window contacts, SW-UMR200) have outputMode > 0
        but also have binaryInputs for contact/state sensing. These should
        appear as binary sensors alongside their switch entity.
        Excludes devices already covered by get_joker_sensors_in_zone.
        """
        return [d for d in self.get_joker_devices_in_zone(zone_id)
                if d.get("output_mode", 0) > 0 and d.get("binary_inputs")]

    def get_umr200_devices(self) -> list[dict]:
        """SW-UMR200 actuators whose output is configured for VENTILATION.

        Identified by hwInfo (the UMR200 hardware) AND membership of the dS
        ventilation group (GROUP_VENTILATION = 10) or home ventilation group
        (GROUP_HOME_VENTILATION = 64, assigned automatically when an output is set
        to the blue home-ventilation function; it then reports groups [8, 64]).
        A UMR200 configured as light (group 1) or plain Joker (group 8 only) gets
        no ventilation entities. The opt-in ``self.extra_ventilation_dsuids``
        whitelist (options flow) remains a fallback for exotic setups.
        """
        out = []
        for dsuid, dev in self.devices.items():
            hw = (dev.get("hw_info") or "")
            if UMR200_HW_MARKER not in hw:
                continue
            if int(dev.get("output_mode", 0) or 0) <= 0:
                continue
            groups = dev.get("groups", [])
            in_vent_group = GROUP_VENTILATION in groups
            in_home_vent_group = GROUP_HOME_VENTILATION in groups
            whitelisted = dsuid.lower() in self.extra_ventilation_dsuids
            if not (in_vent_group or in_home_vent_group or whitelisted):
                continue
            out.append(dev)
        return out

    async def fetch_ventilation_outputs(self) -> None:
        """Read the raw relay output level of every SW-UMR200 output.

        getOutputValue (0..255) is the direct relay read — independent of the
        stale getDevices ``on`` cache and of the isOn divergence that plagues
        Joker actors. For each UMR200 we read both output offsets (0 and 1) and
        store raw + percentage. Runs on the safety-net cadence, so at most 2
        calls per UMR200 per safety-net cycle.
        """
        for dev in self.get_umr200_devices():
            dsuid = dev.get("dsuid")
            if not dsuid:
                continue
            per_offset: dict[int, dict] = {}
            for offset in VENTILATION_OUTPUT_OFFSETS:
                # If the joker step already read the offset-0 output this cycle, reuse it.
                # Otherwise (isOn=false, read failed or skipped) the dsuid is not in
                # _vent_offset0_fresh and it is read here.
                if offset == 0 and dsuid in self._vent_offset0_fresh:
                    cached = self._ventilation_outputs.get(dsuid, {}).get(0)
                    if cached is not None:
                        per_offset[0] = cached
                    continue
                # Skip a resting unit on a half-rate skip round: after a dSS restart getState
                # returns isOn=false for the UMR200s, so the joker step does not read them. If the
                # last known offset-0 output is at rest level (physically OFF) and the switch is
                # False, there is nothing to correct: keep the cached value. Real changes arrive
                # via the group-10/64 events. Keep the cache in per_offset so the atomic rewrite
                # below (self._ventilation_outputs[dsuid] = per_offset) does not drop it.
                if offset == 0 and self._skip_divergent_cycle:
                    cached = self._ventilation_outputs.get(dsuid, {}).get(0)
                    if (
                        cached is not None
                        and _vent_output_is_off(cached["raw"])
                        and self._device_on_states.get(dsuid) is False
                    ):
                        per_offset[0] = cached
                        _LOGGER.debug(
                            "[DS-DEBUG] Ventilation UMR200 %s (%s): half-rate skip round, "
                            "offset 0 at rest level (raw=%s) and switch OFF -> getOutputValue "
                            "skipped, state stays False (events cover changes)",
                            dsuid[:12], dev.get("name", ""), cached.get("raw"),
                        )
                        continue
                seed_key = f"{dsuid}:{offset}"
                if seed_key in self._umr200_bad_offsets:
                    continue
                try:
                    raw = await self.api.get_device_output_value(dsuid, offset)
                except Exception as err:
                    self._bus_errors_this_cycle += 1
                    _LOGGER.debug(
                        "UMR200 %s (%s) getOutputValue offset=%d failed: %s",
                        dsuid[:12], dev.get("name", ""), offset, err,
                    )
                    # "invalid parameter" (DS485d Socket Error -17) is structural: the relay
                    # channel does not exist, so block the offset at once. Other (transient)
                    # errors count up to UMR200_OFFSET_FAIL_LIMIT.
                    structural = DS485_INVALID_PARAMETER_MARKER in str(err).lower()
                    fails = self._umr200_offset_fail_counts.get(seed_key, 0) + 1
                    self._umr200_offset_fail_counts[seed_key] = fails
                    if (structural or fails >= UMR200_OFFSET_FAIL_LIMIT) and \
                            seed_key not in self._umr200_bad_offsets:
                        self._umr200_bad_offsets.add(seed_key)
                        # Persist, so the seed poll skips this dead offset after a restart too.
                        await self._persist_bad_offsets()
                        _LOGGER.info(
                            "UMR200 %s (%s) offset=%d fails %s -- no longer "
                            "polled (no dS485 output at this offset; blacklist "
                            "kept across restarts)",
                            dsuid[:12], dev.get("name", ""), offset,
                            "structurally (invalid parameter)" if structural
                            else f"structurally ({fails}x)",
                        )
                    continue
                self._umr200_offset_fail_counts.pop(seed_key, None)
                raw = int(raw or 0)
                pct = round(max(0, min(255, raw)) / 255 * 100)
                per_offset[offset] = {"raw": raw, "pct": pct}

                # SEED-DIAG: once per session, log the startup seed values for this UMR200
                # output at INFO. A group-8+64 output is both a Joker switch (getState.isOn seed)
                # and a ventilation status sensor (getOutputValue > threshold); log both.
                if seed_key not in self._umr200_seed_logged:
                    self._umr200_seed_logged.add(seed_key)
                    running = pct > VENTILATION_ON_THRESHOLD_PCT
                    _LOGGER.info(
                        "UMR200 SEED-DIAG %s (%s | zone '%s') offset=%d: "
                        "getOutputValue raw=%d pct=%d%% -> ventilation status running=%s "
                        "(threshold %d%%); joker switch on_state=%s; groups=%s",
                        dsuid, dev.get("name", ""), dev.get("zone_name", ""), offset,
                        raw, pct, running, VENTILATION_ON_THRESHOLD_PCT,
                        self.get_device_on_state(dsuid), dev.get("groups", []),
                    )
            if per_offset:
                self._ventilation_outputs[dsuid] = per_offset

    async def async_load_bad_offsets(self) -> None:
        """Load the persisted UMR200 dead-offset blacklist before the first poll.

        Idempotent: runs once. If loading fails (first run, no file) the blacklist
        starts empty and is relearned; not an error.
        """
        if self._bad_offsets_loaded:
            return
        self._bad_offsets_loaded = True
        try:
            data = await self._umr200_bad_offsets_store.async_load()
        except Exception as err:  # noqa: BLE001 - storage must never break setup
            # An empty/missing file raises NO exception (async_load returns None), so the
            # store is really broken here; report it visibly, the blacklist then is per session.
            _LOGGER.warning(
                "UMR200 bad-offset store could not be loaded (%s); the "
                "blacklist starts empty and is relearned per session", err,
            )
            return
        if data and isinstance(data.get("bad_offsets"), list):
            self._umr200_bad_offsets.update(str(k) for k in data["bad_offsets"])
            if self._umr200_bad_offsets:
                _LOGGER.debug(
                    "UMR200 bad-offset blacklist loaded from store: %d offset(s) "
                    "skipped in the seed poll",
                    len(self._umr200_bad_offsets),
                )

    async def _persist_bad_offsets(self) -> None:
        """Persist the current UMR200 dead-offset blacklist across restarts."""
        try:
            await self._umr200_bad_offsets_store.async_save(
                {"bad_offsets": sorted(self._umr200_bad_offsets)}
            )
        except Exception as err:  # noqa: BLE001 - storage must never break the poll
            # If saving fails the block only applies to this session; report it visibly.
            _LOGGER.warning(
                "UMR200 bad-offset blacklist could not be saved (%s); the "
                "block applies to this session only and is relearned after a "
                "restart", err,
            )

    def get_ventilation_output(self, dsuid: str, offset: int) -> dict | None:
        """Last-known {'raw', 'pct'} for a UMR200 output, or None if not polled yet."""
        return self._ventilation_outputs.get(dsuid, {}).get(offset)

    def schedule_home_vent_refresh(self) -> None:
        """Schedule a targeted re-read of home ventilation (group 64).

        Used after a UDA button press in HA: on installations where a User Defined
        Action emits no callScene event there would otherwise be no re-read. Safe for
        installations without ventilation: ``_refresh_vent_group`` returns at once when
        there are no group-64 units.
        """
        self.hass.async_create_task(
            self._refresh_vent_group(GROUP_HOME_VENTILATION, VENT_EVENT_REFRESH_DELAY)
        )

    async def _refresh_ventilation_zone(self, zone_id: int, delay: float) -> None:
        """Event-driven targeted read of the UMR200 outputs in one zone.

        Triggered by a callScene on GROUP_VENTILATION/GROUP_HOME_VENTILATION. Waits
        ``delay`` seconds so the dSS has run the scene, then reads per UMR200 in this
        zone the relay output (level + status sensor, running = pct >
        VENTILATION_ON_THRESHOLD_PCT) and derives the switch from it. Only units in
        ``zone_id`` are read (1-2 reads per unit); dead offsets are skipped. The
        safety net (fetch_joker_actuator_states + fetch_ventilation_outputs) remains
        the fallback for missed events.
        """
        # Dedupe a burst of events on the same zone: one refresh per zone at a time.
        if zone_id in self._vent_refresh_zones:
            return
        self._vent_refresh_zones.add(zone_id)
        try:
            if delay > 0:
                await asyncio.sleep(delay)

            devs = [
                d for d in self.get_umr200_devices()
                if d.get("zone_id") == zone_id and d.get("dsuid")
            ]
            if not devs:
                return

            changed = await self._read_vent_units(devs)
            _LOGGER.debug(
                "Vent-event refresh zone=%d: %d UMR200 unit(s) re-read (changed=%s)",
                zone_id, len(devs), changed,
            )
            if changed:
                self.async_update_listeners()
        except Exception as err:  # noqa: BLE001 - defensive, background task
            _LOGGER.debug("Vent-event refresh zone=%d failed: %s", zone_id, err)
        finally:
            self._vent_refresh_zones.discard(zone_id)

    async def _refresh_vent_group(self, group: int, delay: float) -> None:
        """Event-driven targeted read of all UMR200 outputs in one group.

        For apartment-wide ventilation scenes (GROUP_HOME_VENTILATION = 64) that arrive
        as an apartment event (zone 0) and are therefore not handled by
        ``_refresh_ventilation_zone``. Same output-first logic as the zone path. Also
        used after a UDA button press in HA; returns at once when there is no group-64
        unit.
        """
        if group in self._vent_refresh_groups:
            return
        self._vent_refresh_groups.add(group)
        try:
            if delay > 0:
                await asyncio.sleep(delay)

            devs = [
                d for d in self.get_umr200_devices()
                if group in d.get("groups", []) and d.get("dsuid")
            ]
            if not devs:
                return

            changed = await self._read_vent_units(devs)
            _LOGGER.debug(
                "Vent-event refresh group=%d: %d UMR200 unit(s) re-read (changed=%s)",
                group, len(devs), changed,
            )
            if changed:
                self.async_update_listeners()
        except Exception as err:  # noqa: BLE001 - defensive, background task
            _LOGGER.debug("Vent-event refresh group=%d failed: %s", group, err)
        finally:
            self._vent_refresh_groups.discard(group)

    async def _read_vent_units(self, devs: list[dict]) -> bool:
        """Read each UMR200's relay output and derive switch + level + status.

        Output-first: the on state comes from getOutputValue(offset 0), not from
        getState.isOn, which is 'true' for any level > 0 (a rest level would read as
        on). Falls back to getState only when offset 0 is unreadable. Returns True if
        anything changed.
        """
        # Two phases: read all units first (the only awaits), then apply all
        # mutations at once without an await in between, so a concurrent listener update
        # never sees an intermediate state.
        # Phase 1: all reads.
        reads: list[tuple[str, dict, bool | None]] = []
        for dev in devs:
            dsuid = dev["dsuid"]

            # Level + status: getOutputValue per offset (the direct relay read).
            per_offset: dict[int, dict] = {}
            for offset in VENTILATION_OUTPUT_OFFSETS:
                if f"{dsuid}:{offset}" in self._umr200_bad_offsets:
                    continue
                try:
                    raw = int(await self.api.get_device_output_value(dsuid, offset) or 0)
                except Exception as err:  # noqa: BLE001 - per offset, never fatal
                    _LOGGER.debug(
                        "Vent-event getOutputValue failed %s offset=%d: %s",
                        dsuid[:12], offset, err,
                    )
                    continue
                pct = round(max(0, min(255, raw)) / 255 * 100)
                per_offset[offset] = {"raw": raw, "pct": pct}

            # Switch fallback: only when offset 0 is missing -> getState (also a read,
            # so in phase 1). Output-first stays the source once offset 0 is available.
            fallback_on: bool | None = None
            if per_offset.get(0) is None:
                try:
                    fallback_on = await self.api.get_device_state(dsuid)
                except Exception as err:  # noqa: BLE001 - per unit, never fatal
                    _LOGGER.debug(
                        "Vent-event getState failed %s (%s): %s",
                        dsuid[:12], dev.get("name", ""), err,
                    )
            reads.append((dsuid, per_offset, fallback_on))

        # Phase 2: all mutations at once, NO await in between -> atomic.
        changed = False
        for dsuid, per_offset, fallback_on in reads:
            if per_offset:
                prev = self._ventilation_outputs.get(dsuid)
                if prev != {**(prev or {}), **per_offset}:
                    changed = True
                self._ventilation_outputs.setdefault(dsuid, {}).update(per_offset)

            # Switch: derive the on state from the relay output (offset 0), not from
            # getState.isOn (see docstring). Only when offset 0 is missing -> getState.
            primary = per_offset.get(0)
            if primary is not None:
                new_on = not _vent_output_is_off(primary["raw"])
                if self.get_device_on_state(dsuid) != new_on:
                    changed = True
                self.set_device_on_state(dsuid, new_on)
            elif fallback_on is not None:
                if self.get_device_on_state(dsuid) != fallback_on:
                    changed = True
                self.set_device_on_state(dsuid, fallback_on)
        return changed

    # =====================================================================
    # Event listener
    # =====================================================================

    async def start_event_listener(self) -> None:
        """Subscribe to events and start long-poll loop + binary input polling."""
        try:
            await self.api.subscribe_events()
            self._reconnect_delay = RECONNECT_INITIAL
        except DigitalStromApiError as err:
            _LOGGER.error("Failed to subscribe events: %s", err)
            return

        self._event_task = self.hass.async_create_background_task(
            self._event_loop(), f"{DOMAIN}_event_loop"
        )

        # Start fast binary input polling (contacts, doors, windows)
        self._binary_poll_task = self.hass.async_create_background_task(
            self._binary_poll_loop(), f"{DOMAIN}_binary_poll"
        )

        # Start power/energy polling as a background task (non-blocking, concurrent)
        self.hass.async_create_background_task(
            self._power_poll_loop(), f"{DOMAIN}_power_poll"
        )

    async def _binary_poll_loop(self) -> None:
        """Fast polling loop for binary input devices (every 5s).

        Contacts, door sensors, and window sensors need faster polling
        than the main 30s update cycle for responsive state tracking.
        """
        interval = self._binary_poll_interval
        _LOGGER.info("Binary poll loop STARTED (interval=%ds)", interval)
        poll_count = 0
        # Log cadence scales with the interval: a sign of life about every 5 min.
        log_every = max(1, 300 // interval)
        while True:
            try:
                await asyncio.sleep(interval)
                await self.poll_binary_input_states()
                self.async_update_listeners()
                poll_count += 1
                if poll_count % log_every == 0:
                    _LOGGER.info("Binary poll loop alive: %d polls completed", poll_count)
            except asyncio.CancelledError:
                _LOGGER.info("Binary poll loop STOPPED")
                return
            except Exception as err:
                _LOGGER.warning("Binary poll loop error: %s", err)
                await asyncio.sleep(interval)

    async def _event_loop(self) -> None:
        """Continuously long-poll for events."""
        while True:
            try:
                events = await self.api.get_events()
                self._reconnect_delay = RECONNECT_INITIAL
                for event in events:
                    # One malformed event (e.g. a non-numeric sceneID) must never kill
                    # the whole event loop — log it and keep processing the rest.
                    try:
                        self._process_event(event)
                    except Exception as err:  # noqa: BLE001 - defensive, per-event
                        _LOGGER.warning("Skipping malformed dSS event %s: %s",
                                        event.get("name", "?"), err)

            except DigitalStromAuthError:
                _LOGGER.warning("Auth error in event loop, reconnecting...")
                try:
                    await self.api.connect()
                    await self.api.subscribe_events()
                except DigitalStromApiError:
                    await self._backoff()

            except DigitalStromApiError as err:
                _LOGGER.warning("Event poll error: %s, retrying in %ds", err, self._reconnect_delay)
                await self._backoff()

            except asyncio.TimeoutError:
                _LOGGER.debug("Event poll timed out, retrying")
                await self._backoff()

            except asyncio.CancelledError:
                return

            except Exception:
                _LOGGER.exception("Unexpected error in event loop")
                await self._backoff()

    async def _backoff(self) -> None:
        await asyncio.sleep(self._reconnect_delay)
        self._reconnect_delay = min(self._reconnect_delay * 2, RECONNECT_MAX)

    @callback
    def _process_event(self, event: dict) -> None:
        """Process a single dSS event and update state."""
        name = event.get("name", "")
        raw_props = event.get("properties", {})

        # dSS may return properties as list of {name, value} or as dict
        if isinstance(raw_props, list):
            props = {p["name"]: p["value"] for p in raw_props if "name" in p}
        else:
            props = raw_props

        if name == "stateChange":
            _LOGGER.debug(
                "Raw stateChange event: raw_props_type=%s props=%s",
                type(raw_props).__name__, props,
            )

        if name == "buttonClick":
            source = event.get("source") or {}
            dsuid = source.get("dsid") or source.get("dSUID") or ""
            if dsuid and self.entry_id:
                async_dispatcher_send(
                    self.hass,
                    signal_button_event(self.entry_id),
                    {
                        "dsuid": dsuid,
                        "button_index": props.get("buttonIndex"),
                        "click_type": props.get("clickType"),
                    },
                )
            return

        if name in ("callScene", "undoScene"):
            zone_id = int(props.get("zoneID", 0))
            group = int(props.get("groupID", 0))
            scene = int(props.get("sceneID", -1))

            if scene < 0:
                return

            # Apartment-level scenes (zone 0)
            if zone_id == 0:
                # An apartment scene (e.g. a global "all off") can switch every
                # zone without a per-zone callScene. Drop all setValue marks so the
                # next zone.N.light (event or /usr/states poll) is applied again.
                self._zone_value_on.clear()
                if name == "callScene":
                    if scene in PRESENCE_SCENE_NUMBERS:
                        self._apartment_presence = scene
                    elif scene in ALARM_SCENE_NUMBERS:
                        self._apartment_alarms.add(scene)
                elif name == "undoScene":
                    if scene in ALARM_SCENE_NUMBERS:
                        self._apartment_alarms.discard(scene)
                _LOGGER.debug(
                    "Apartment event %s: group=%d scene=%d (presence=%s, alarms=%s)",
                    name, group, scene, self._apartment_presence, self._apartment_alarms,
                )
                # Home ventilation: a callScene on GROUP_HOME_VENTILATION (64) arrives as an
                # apartment event (zone 0); handled only as presence, the group-64 units would
                # not be re-read. Start the targeted read for all group-64 UMR200s;
                # if the event carries no group (0), re-read group 64 on every apartment
                # callScene (only two reads; _refresh_vent_group returns when there is no unit).
                if name == "callScene" and group in (0, GROUP_HOME_VENTILATION):
                    self.hass.async_create_task(
                        self._refresh_vent_group(
                            GROUP_HOME_VENTILATION, VENT_EVENT_REFRESH_DELAY
                        )
                    )
                self.async_update_listeners()
                return

            if zone_id > 0:
                # A scene for this zone puts zone.N.light back in step with the
                # output, so a previous HA setValue no longer needs protecting.
                self.clear_zone_set_value(zone_id, group)
                if name == "callScene":
                    is_on = self.zone_on_after_scene(zone_id, group, scene)
                else:  # undoScene = back to previous state -> treat as on
                    is_on = True
                self.set_zone_state(zone_id, group, scene=scene, is_on=is_on)

                # Update individual device states for Joker group scenes.
                # Only ACTUATORS (outputMode>0): a scene drives the relay output. Pure input
                # sensors follow their own binary input.
                if group == GROUP_JOKER:
                    for dev in self.get_joker_actuators_in_zone(zone_id):
                        self.set_device_on_state(dev["dsuid"], is_on)
                        # A scene changed the physical state: force a real read in the next
                        # safety-net cycle instead of relying on a running skip streak.
                        self._joker_skip_count[dev["dsuid"]] = MAX_JOKER_SKIP_CYCLES

                # Ventilation: a callScene on the ventilation group triggers a targeted read
                # of the UMR200 outputs in this zone a few seconds later (the dSS runs the
                # scene first), including undoScene. Changes without an event stay on the
                # safety net.
                if group in (GROUP_VENTILATION, GROUP_HOME_VENTILATION):
                    self.hass.async_create_task(
                        self._refresh_ventilation_zone(
                            zone_id, VENT_EVENT_REFRESH_DELAY
                        )
                    )

                _LOGGER.debug(
                    "Event %s: zone=%d group=%d scene=%d",
                    name, zone_id, group, scene,
                )
                self.async_update_listeners()

        elif name == "zoneSensorValue":
            zone_id = int(props.get("zoneID", 0))
            sensor_type = int(props.get("sensorType", -1))
            # Prefer sensorValueFloat (properly scaled) over sensorValue (raw integer)
            value = props.get("sensorValueFloat", props.get("sensorValue"))

            if zone_id and value is not None:
                if zone_id not in self._temperatures:
                    self._temperatures[zone_id] = {}
                self._temperatures[zone_id]["sensorValue"] = float(value)
                self._temperatures[zone_id]["sensorType"] = sensor_type
                self.async_update_listeners()

        elif name == "deviceSensorValue":
            dsuid = props.get("dsuid", "")
            sensor_type = int(props.get("sensorType", -1))
            # Prefer sensorValueFloat (properly scaled) over sensorValue (raw integer)
            value = props.get("sensorValueFloat", props.get("sensorValue"))
            if dsuid and value is not None:
                # Update device sensor values cache
                if dsuid not in self._device_sensor_values:
                    self._device_sensor_values[dsuid] = {}
                self._device_sensor_values[dsuid][sensor_type] = float(value)

                # Also update device info sensors
                if dsuid in self.devices:
                    dev = self.devices[dsuid]
                    for s in dev.get("sensors", []):
                        if s.get("type") == sensor_type:
                            s["value"] = float(value)
                            break
                self.async_update_listeners()

        elif name == "deviceBinaryInputEvent":
            # dSS fires this the instant a device binary input (motion, presence,
            # contact, smoke on a Joker) toggles, long before the binary safety-net poll
            # (_binary_poll_loop) would catch it (#39).
            dsuid = props.get("dsuid", "") or props.get("dsid", "")
            # dSS uses inputState 1=active/2 (or "true")=inactive; be liberal.
            raw_state = props.get("inputState", props.get("state", ""))
            state_str = str(raw_state).lower()
            is_active = state_str in ("1", "active", "true")
            if dsuid:
                matched_dsuid = dsuid if dsuid in self.devices else None
                if not matched_dsuid:
                    # Some dSS versions send a shortened/truncated dsuid.
                    for known_dsuid in self.devices:
                        if known_dsuid.startswith(dsuid) or dsuid.startswith(known_dsuid):
                            matched_dsuid = known_dsuid
                            break
                if matched_dsuid:
                    self.set_device_input_state(matched_dsuid, is_active)
                    _LOGGER.debug(
                        "deviceBinaryInputEvent: dsuid=%s state=%s active=%s",
                        dsuid[:16], raw_state, is_active,
                    )
                    self.async_update_listeners()
                else:
                    _LOGGER.debug(
                        "deviceBinaryInputEvent UNMATCHED dsuid=%s (poll safety net remains)",
                        dsuid[:16],
                    )

        elif name == "addonStateChange":
            # dSS fires addonStateChange for states managed by the user-defined-states
            # addon (system-addon-user-defined-states). Without subscribing to this
            # event the user_states cache never gets live updates after init.
            state_name = props.get("statename") or props.get("name") or ""
            state_value = props.get("state", "") or props.get("value", "")
            if not state_name:
                _LOGGER.debug("addonStateChange without statename, ignored: %s", props)
                return
            state_str = state_value.lower() if isinstance(state_value, str) else state_value
            value_norm: int | str = state_str
            if state_str in ("active", "1"):
                value_norm = STATE_VALUE_ACTIVE
            elif state_str in ("inactive", "2"):
                value_norm = 2
            # Update both apartment-wide user states and configurator custom states
            matched_id = self._find_custom_state_by_key(state_name) if hasattr(self, "_find_custom_state_by_key") else None
            if matched_id:
                self.update_custom_state_runtime(matched_id, str(state_value), value_norm if isinstance(value_norm, int) else None)
            self._user_states[state_name] = {
                "state": str(state_value),
                "value": value_norm,
            }
            _LOGGER.debug(
                "addonStateChange: %s = %s (value=%s)",
                state_name, state_value, value_norm,
            )
            self.async_update_listeners()

        elif name == "stateChange":
            dsuid = props.get("dsuid", "")
            state_name = props.get("statename", "")
            state_value = props.get("state", "")

            # Forward zone.N.light to _zone_states: on a global "all off" zone 0 only gets
            # an apartment scene (that branch returns), but every room sends
            # zone.N.light=inactive and the light entity reads _zone_states. No return: the
            # user-state handling below still runs.
            m = _ZONE_LIGHT_STATE.match(state_name or "")
            if m:
                zl_zone = int(m.group(1))
                zl_str = str(state_value).lower()
                if zl_str in ("inactive", "2"):
                    # same path as callScene scene 0: also clear area tracking
                    self.zone_on_after_scene(zl_zone, GROUP_LIGHT, SCENE_OFF)
                    self.set_zone_state(
                        zl_zone, GROUP_LIGHT, scene=SCENE_OFF, is_on=False
                    )
                    _LOGGER.debug(
                        "zone.%d.light=inactive: zone %d light OFF", zl_zone, zl_zone
                    )
                    self.async_update_listeners()
                elif zl_str in ("active", "1"):
                    # do not overwrite the scene; that comes via the zone's callScene
                    self.clear_zone_set_value(zl_zone, GROUP_LIGHT)
                    self.set_zone_state(zl_zone, GROUP_LIGHT, is_on=True)
                    _LOGGER.debug(
                        "zone.%d.light=active: zone %d light ON", zl_zone, zl_zone
                    )
                    self.async_update_listeners()

            # Apartment-level state changes (rain, etc.) — no dsuid
            # dSS format: StateApartment;rain;1;active / StateApartment;rain;2;inactive
            if self._is_tracked_state(state_name):
                # fire/rain/alarm + day-night/holiday + motion + malfunction/service
                self._apartment_states[state_name] = self._norm_state(state_value)
                _LOGGER.debug(
                    "dSS state change: %s=%s", state_name, state_value,
                )
                self.async_update_listeners()
            elif state_name == "heating_system_mode":
                # Heating controller: active/1=heating, inactive/2/off/cooling=cooling
                was_cooling = self._heating_system_cooling
                self._heating_system_cooling = str(state_value).lower() in (
                    "inactive", "off", "cooling", "2",
                )
                if was_cooling != self._heating_system_cooling:
                    _LOGGER.info(
                        "Heating system mode change: %s → cooling=%s",
                        state_value, self._heating_system_cooling,
                    )
                    self.async_update_listeners()
            elif state_name and self._find_custom_state_by_key(state_name):
                # Configurator User Defined State change — match on id OR lookup_key
                matched_id = self._find_custom_state_by_key(state_name)
                state_str = state_value.lower() if isinstance(state_value, str) else str(state_value)
                value_norm: int | None = None
                if state_str in ("active", "1"):
                    value_norm = STATE_VALUE_ACTIVE
                elif state_str in ("inactive", "2"):
                    value_norm = 2
                self.update_custom_state_runtime(matched_id, str(state_value), value_norm)
                _LOGGER.debug(
                    "Custom state change: %s (%s) = %s",
                    state_name, matched_id, state_value,
                )
                self.async_update_listeners()
            elif state_name and state_name in self._user_states:
                # User Defined / apartment-wide state change (named state, no dsuid)
                # dSS sometimes reports numeric value as string; normalize binary states
                state_str = state_value.lower() if isinstance(state_value, str) else state_value
                value_norm = state_str
                if state_str in ("active", "1"):
                    value_norm = STATE_VALUE_ACTIVE
                elif state_str in ("inactive", "2"):
                    value_norm = 2
                self._user_states[state_name] = {
                    "state": str(state_value),
                    "value": value_norm,
                }
                _LOGGER.debug(
                    "User state change: %s = %s (value=%s)",
                    state_name, state_value, value_norm,
                )
                self.async_update_listeners()
            elif dsuid:
                # Binary input state changes (contacts, smoke, etc.)
                # Match dsuid case-insensitively and handle truncated dsuid from some dSS versions
                _LOGGER.debug(
                    "stateChange event for device: dsuid=%s statename=%s state=%s",
                    dsuid[:16], state_name, state_value,
                )
                matched_dsuid = dsuid if dsuid in self.devices else None
                if not matched_dsuid:
                    # Try prefix match (some events use shortened dsuid)
                    for known_dsuid in self.devices:
                        if known_dsuid.startswith(dsuid) or dsuid.startswith(known_dsuid):
                            matched_dsuid = known_dsuid
                            break
                if matched_dsuid:
                    is_active = state_value.lower() in ("active", "true", "1", "open")
                    # Binary input event -> INPUT slot (read by binary_sensor), separate from the
                    # relay output of the same actuator.
                    self.set_device_input_state(matched_dsuid, is_active)
                    _LOGGER.debug(
                        "State change MATCHED: dsuid=%s matched=%s state=%s value=%s",
                        dsuid[:8], matched_dsuid[:8], state_name, state_value,
                    )
                    self.async_update_listeners()
                else:
                    _LOGGER.debug(
                        "State change UNMATCHED: dsuid=%s state=%s value=%s",
                        dsuid[:16], state_name, state_value,
                    )

    # =====================================================================
    # Polling (DataUpdateCoordinator)
    # =====================================================================

    async def _timed(self, stage: str, coro):
        """Time one poll-cycle stage and log its duration at DEBUG (diagnostics only)."""
        t0 = _time.monotonic()
        try:
            return await coro
        finally:
            _LOGGER.debug("Cycle stage %s: %.1f s", stage, _time.monotonic() - t0)

    async def _async_update_data(self) -> dict:
        """Periodic poll for consumption + temperature + sensors."""
        try:
            # Diagnostics: time the full cycle and the safety-net segment (serial ds485
            # reads for joker + ventilation dominate) separately, and count this cycle's bus
            # errors (HTTP 500 / socket).
            _cycle_t0 = _time.monotonic()
            self._bus_errors_this_cycle = 0
            _vangnet_secs = None

            # New cycle: no fresh apartment sensor cache yet.
            self._zone_sensors_fresh = False
            sensor_data = None

            self._consumption = await self._timed(
                "consumption", self.api.get_consumption()
            )

            temp_data = await self._timed(
                "temperatures", self.api.get_temperature_values()
            )
            for zone_data in temp_data:
                zone_id = zone_data.get("id")
                if zone_id is not None and zone_id > 0:
                    # Merge with existing data (preserve sensorValue from events)
                    existing = self._temperatures.get(zone_id, {})
                    existing.update(zone_data)
                    self._temperatures[zone_id] = existing

            # Per-circuit power (FREE)
            await self._timed("circuits", self.fetch_circuit_data())

            # PRO: fetch the apartment-wide getSensorValues BEFORE mapping device
            # sensors, so fetch_device_sensors maps THIS cycle's fresh data exactly
            # once (and can fall back to the per-zone loop if this fetch failed).
            # The response is reused below for the outdoor/sun read: still one
            # apartment-wide call per cycle.
            if self.pro_enabled:
                sensor_data = await self._timed("sensor_data", self.fetch_sensor_data())

            # Device sensors: Ulux, thermostats, etc. (FREE per-zone loop / PRO map)
            await self._timed("device_sensors", self.fetch_device_sensors())

            # Binary input states: handled by separate fast poll loop (_binary_poll_loop)

            # Apartment presence mode: poll every cycle (free + pro).
            # Events don't fire reliably on restart or external scene changes.
            await self._timed("apartment_state", self.fetch_apartment_state())

            # Re-confirm the Joker actuator output state live (getState.isOn). callScene
            # events keep the switch live; this refresh is the safety net for missed events.
            # Costs up to ~2xN calls (getState + getOutputValue per actuator), so it runs on
            # the safety-net interval instead of every main cycle.
            poll_now = _time.time()
            # Subtract half a main poll from the threshold, so the safety-net round centres
            # on the interval instead of always firing one full cycle later.
            _half_poll = (
                self.update_interval.total_seconds() / 2
                if self.update_interval else 0
            )
            _confirm_due = max(0.0, self._joker_confirm_interval - _half_poll)
            if (
                not self._startup_seed_pending
                and poll_now - self._last_joker_confirm >= _confirm_due
            ):
                self._last_joker_confirm = poll_now
                # New safety-net block: the joker step refills _vent_offset0_fresh, so clear it.
                self._vent_offset0_fresh.clear()
                _vangnet_t0 = _time.monotonic()
                await self._timed("jokers", self.fetch_joker_actuator_states())
                # SW-UMR200 ventilation output levels ride the same safety-net cadence
                # (2 getOutputValue calls per UMR200 per round).
                await self._timed("ventilation", self.fetch_ventilation_outputs())
                _vangnet_secs = _time.monotonic() - _vangnet_t0

            # dSS /usr/states backup-poll (events keep these live in between).
            await self._timed("dss_states", self.fetch_dss_states())

            # Custom (Configurator) states: fetched once at startup in
            # __init__.py (best-effort). If that attempt failed or raced the
            # dSS on a fresh restart, self._custom_states stays permanently
            # empty and switches like "Vrije tijd" report unknown forever
            # (the addonStateChange handler can only update existing keys,
            # never add). Retry here until it succeeds; once populated this
            # is a no-op, so there is no extra steady-state dSS load.
            if not self._custom_states:
                try:
                    await self.fetch_custom_states()
                except Exception as err:  # never break the poll cycle
                    _LOGGER.debug("Custom states retry fetch failed: %s", err)

            # Pro features: extra data. getTemperatureControlValues is already
            # fetched above (skip_temp_prefetch), and getSensorValues was fetched
            # once earlier this cycle (sensor_data) and is reused for the
            # outdoor/sun read: no duplicate apartment-wide dSS calls per cycle.
            if self.pro_enabled:
                # The per-zone climate status poll (getTemperatureControlStatus, ~N calls) is
                # also only a safety net (stateChange events keep setpoints/mode live), so it
                # runs on the safety-net interval. The temperature prefetch already ran this
                # cycle, so skip_temp_prefetch=True.
                climate_now = _time.time()
                if climate_now - self._last_climate_poll >= self._climate_confirm_interval:
                    self._last_climate_poll = climate_now
                    await self._timed(
                        "climate", self.fetch_climate_data(skip_temp_prefetch=True)
                    )
                await self._timed(
                    "outdoor", self.fetch_outdoor_weather(data=sensor_data)
                )

        except DigitalStromAuthError:
            _LOGGER.warning("Auth error during poll, reconnecting...")
            try:
                await self.api.connect()
            except DigitalStromApiError as err:
                raise UpdateFailed(f"Re-auth failed: {err}") from err

        except DigitalStromApiError as err:
            # Log the underlying error + stack once per failure episode (while the
            # previous poll still succeeded), without flooding the log.
            if self.last_update_success:
                _LOGGER.warning(
                    "dSS poll failed (first time this episode): %s", err, exc_info=True
                )
            raise UpdateFailed(f"Poll failed: {err}") from err

        # Anonymous telemetry ping (at startup + every 24h), only while the
        # telemetry option is on (default on, user can switch it off).
        now = _time.time()
        if self.telemetry_enabled and (
            not self._telemetry_sent or (now - self._telemetry_last > 86400)
        ):
            self._telemetry_sent = True
            self._telemetry_last = now
            self.hass.async_create_task(self._send_telemetry())

        # Periodically re-validate the Pro license (every 6h). Picks up a
        # server-side rebind after a firmware-update id-flip without an HA
        # restart, and keeps the "Pro inactive" repair issue in sync.
        if self.pro_license_key and (now - self._license_last_check > 21600):
            self._license_last_check = now
            self.hass.async_create_task(self._recheck_license())

        # One summary duration line per cycle, with the safety-net segment (ds485
        # reads) when it ran. Bus errors = HTTP 500 / socket errors on getOutputValue.
        _cycle_secs = _time.monotonic() - _cycle_t0
        if _vangnet_secs is not None:
            _LOGGER.info(
                "Poll cycle done in %.1f s (safety-net ds485 reads %.1f s, "
                "%d bus error(s) this cycle)",
                _cycle_secs, _vangnet_secs, self._bus_errors_this_cycle,
            )
        else:
            _LOGGER.debug(
                "Poll cycle (light, no safety net) done in %.1f s", _cycle_secs
            )

        return {
            "consumption": self._consumption,
            "temperatures": self._temperatures,
        }

    async def _recheck_license(self) -> None:
        """Re-validate the Pro license; reload the entry if Pro status changed.

        A dSS firmware update can flip the dSS id and temporarily unbind the
        license server-side. Once it is re-bound, this picks the change up
        within ~6h instead of only on the next HA restart. Free<->Pro changes
        the set of platforms, so a status flip triggers a config-entry reload.
        """
        try:
            result = await check_pro_license(self.pro_license_key, self.dss_id, self.hass)
        except Exception as err:  # never let a recheck break the poll loop
            _LOGGER.debug("License recheck failed (non-fatal): %s", err)
            return
        was_enabled = self.pro_enabled
        self.license_info = result
        sync_pro_issue(self.hass, self.entry_id, True, result["valid"])
        if result["valid"] != was_enabled and self.entry_id:
            _LOGGER.info(
                "Pro license status changed (%s -> %s) — reloading entry",
                was_enabled, result["valid"],
            )
            self.pro_enabled = result["valid"]
            self.hass.config_entries.async_schedule_reload(self.entry_id)

    async def _integration_version(self) -> str:
        """Version of THIS integration, read from its manifest.

        The manifest is what HACS installs and updates, so it matches what the user
        runs; a hand-maintained constant drifts. The constant is only a fallback for
        when the integration cannot be looked up.
        """
        if self._version_cache:
            return self._version_cache
        version = INTEGRATION_VERSION
        try:
            from homeassistant.loader import async_get_integration

            integration = await async_get_integration(self.hass, DOMAIN)
            if integration.version:
                version = str(integration.version)
        except Exception as err:  # pragma: no cover - defensive
            # Once per running integration (the answer is cached), at warning level:
            # a failed lookup must say so instead of silently reporting a wrong version.
            _LOGGER.warning(
                "Could not read version from manifest (%s); reporting fallback %s",
                err, INTEGRATION_VERSION,
            )
        self._version_cache = version
        return version

    async def _send_telemetry(self) -> None:
        """Send the anonymous ping to WoonIoT (best-effort, retry on fail).

        Does nothing when the user switched telemetry off in the options.
        Uses Home Assistant's shared client session, so the server certificate
        is verified. From the response only the nudge TYPE is used, and only
        if it is a known type; title, text and link come from nudge.py.
        """
        if not self.telemetry_enabled:
            return
        # Get HA version safely
        try:
            from homeassistant.const import __version__ as ha_version
        except ImportError:
            ha_version = "unknown"
        payload = {
            "v": await self._integration_version(),
            "zones": len(self.zones),
            "devices": len(self.devices),
            "dss_id": self.dss_id[:8] if self.dss_id else "",
            "ha": ha_version,
            "pro": self.pro_enabled,
        }
        session = async_get_clientsession(self.hass)
        # Try up to 3 times with increasing delay
        for attempt in range(3):
            # Re-check before every attempt: switching telemetry off (or an
            # unload/reload) also stops a retry that is still waiting.
            if not self.telemetry_enabled:
                return
            try:
                async with session.post(
                    TELEMETRY_URL,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status == 200:
                        _LOGGER.debug("Telemetry ping sent successfully")
                        try:
                            data = await resp.json(content_type=None)
                        except Exception as err:
                            _LOGGER.debug("Telemetry response not JSON: %s", err)
                            data = None
                        self._show_nudge(nudge_type_from_response(data))
                        return
                    _LOGGER.debug("Telemetry ping HTTP %d", resp.status)
            except Exception as err:
                _LOGGER.debug("Telemetry ping attempt %d failed: %s", attempt + 1, err)
            # Wait before retry (30s, 60s)
            if attempt < 2:
                await asyncio.sleep(30 * (attempt + 1))

    def _show_nudge(self, ntype: str | None) -> None:
        """Show the fixed notice for a known nudge type, once per type per session."""
        if not ntype or ntype in self._nudge_shown:
            return
        self._nudge_shown.add(ntype)
        from homeassistant.components.persistent_notification import (
            async_create as _pn_create,
        )

        title, message = build_nudge(ntype, getattr(self.hass.config, "language", None))
        _pn_create(self.hass, message, title=title, notification_id=f"ds_nudge_{ntype}")

    async def shutdown(self) -> None:
        """Clean shutdown."""
        # Stop any pending telemetry retry of this (old) coordinator instance.
        self.telemetry_enabled = False
        for task in (self._event_task, self._binary_poll_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        await self.api.close()
