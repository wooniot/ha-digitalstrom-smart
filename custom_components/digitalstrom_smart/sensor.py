"""Sensor entities for Digital Strom.

Free: apartment power, per-circuit (dSM) power, zone temperature, device sensors
Pro: outdoor weather sensors, humidity, brightness
"""

import logging

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.helpers.entity import EntityCategory
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfPower, UnitOfEnergy, UnitOfTemperature, PERCENTAGE

# Import units that may have moved between HA versions
try:
    from homeassistant.const import UnitOfIlluminance
except ImportError:
    class UnitOfIlluminance:
        LUX = "lx"

try:
    from homeassistant.const import UnitOfSpeed
except ImportError:
    class UnitOfSpeed:
        METERS_PER_SECOND = "m/s"

try:
    from homeassistant.const import UnitOfPressure
except ImportError:
    class UnitOfPressure:
        HPA = "hPa"

try:
    # HA 2025.x+: CONCENTRATION_PARTS_PER_MILLION is deprecated (weg in Core 2027.8) -> UnitOfRatio
    from homeassistant.const import UnitOfRatio
    _PPM_UNIT = UnitOfRatio.PARTS_PER_MILLION
except ImportError:
    _PPM_UNIT = "ppm"
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN, MANUFACTURER, CONF_ENABLED_ZONES, GROUP_LIGHT, GROUP_SHADE,
    SENSOR_TEMPERATURE, SENSOR_HUMIDITY, SENSOR_BRIGHTNESS, SENSOR_CO2,
    SENSOR_ACTIVE_POWER, SENSOR_ACTIVE_ENERGY,
    OUTDOOR_SENSOR_TRANSLATION_KEYS, DEVICE_SENSOR_TRANSLATION_KEYS,
    VENTILATION_OUTPUT_OFFSETS,
)
from .coordinator import DigitalStromCoordinator
from .user_states import user_state_platform

_LOGGER = logging.getLogger(__name__)

# Outdoor sensor definitions (PRO)
OUTDOOR_SENSORS = {
    "temperature": {
        "name": "Outdoor Temperature",
        "device_class": SensorDeviceClass.TEMPERATURE,
        "unit": UnitOfTemperature.CELSIUS,
    },
    "humidity": {
        "name": "Outdoor Humidity",
        "device_class": SensorDeviceClass.HUMIDITY,
        "unit": PERCENTAGE,
    },
    "brightness": {
        "name": "Outdoor Brightness",
        "device_class": SensorDeviceClass.ILLUMINANCE,
        "unit": UnitOfIlluminance.LUX,
    },
    "windspeed": {
        "name": "Wind Speed",
        "device_class": SensorDeviceClass.WIND_SPEED,
        "unit": UnitOfSpeed.METERS_PER_SECOND,
    },
    "windgust": {
        "name": "Wind Gust",
        "device_class": SensorDeviceClass.WIND_SPEED,
        "unit": UnitOfSpeed.METERS_PER_SECOND,
    },
    "airpressure": {
        "name": "Air Pressure",
        "device_class": SensorDeviceClass.ATMOSPHERIC_PRESSURE,
        "unit": UnitOfPressure.HPA,
    },
    "rain": {
        "name": "Rain",
        "device_class": SensorDeviceClass.PRECIPITATION_INTENSITY,
        "unit": "mm/h",
    },
}

# Device sensor type to HA sensor config
DEVICE_SENSOR_MAP = {
    SENSOR_ACTIVE_POWER: {
        "suffix": "Power",
        "device_class": SensorDeviceClass.POWER,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": UnitOfPower.WATT,
        "icon": "mdi:lightning-bolt",
        "per_device": True,
    },
    SENSOR_ACTIVE_ENERGY: {
        "suffix": "Energy",
        "device_class": SensorDeviceClass.ENERGY,
        "state_class": SensorStateClass.TOTAL_INCREASING,
        "unit": UnitOfEnergy.WATT_HOUR,
        "icon": "mdi:lightning-bolt-circle",
        "per_device": True,
    },
    SENSOR_TEMPERATURE: {
        "suffix": "Temperature",
        "device_class": SensorDeviceClass.TEMPERATURE,
        "unit": UnitOfTemperature.CELSIUS,
    },
    SENSOR_HUMIDITY: {
        "suffix": "Humidity",
        "device_class": SensorDeviceClass.HUMIDITY,
        "unit": PERCENTAGE,
    },
    SENSOR_BRIGHTNESS: {
        "suffix": "Brightness",
        "device_class": SensorDeviceClass.ILLUMINANCE,
        "unit": UnitOfIlluminance.LUX,
    },
    SENSOR_CO2: {
        "suffix": "CO2",
        "device_class": SensorDeviceClass.CO2,
        "unit": _PPM_UNIT,
    },
}

# Weather-service outdoor sensors from /json/apartment/getSensorValues (PRO).
# Available without a physical weather station — comes from the dSS weather service.
OUTDOOR_WS_SENSORS = {
    "temperature":  {"tkey": "ws_outdoor_temperature", "device_class": SensorDeviceClass.TEMPERATURE, "unit": UnitOfTemperature.CELSIUS, "icon": "mdi:thermometer"},
    "sunazimuth":   {"tkey": "sun_azimuth",   "device_class": None, "unit": "°", "icon": "mdi:sun-compass"},
    "sunelevation": {"tkey": "sun_elevation", "device_class": None, "unit": "°", "icon": "mdi:weather-sunny"},
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Digital Strom sensors."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: DigitalStromCoordinator = data["coordinator"]
    enabled_zones = entry.data.get(CONF_ENABLED_ZONES, [])
    dss_id = coordinator.dss_id

    # HA 2027.8.0 removes the lazy `via_device` tuple: resolve the parent
    # devices via the device registry here and pass their `.id`.
    dev_reg = dr.async_get(hass)
    apartment_device_id = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{dss_id}_apartment")},
        name="Digital Strom Server",
        manufacturer=MANUFACTURER,
        model="dSS",
    ).id

    # Zone devices are created elsewhere via plain `identifiers`; cache their id
    # per zone_id to avoid an async_get_or_create call per device.
    _zone_device_ids: dict[int, str] = {}

    def _zone_device_id(zone_id: int, zone_name: str) -> str:
        cached = _zone_device_ids.get(zone_id)
        if cached is None:
            cached = dev_reg.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, f"{dss_id}_zone_{zone_id}")},
                name=zone_name,
                manufacturer=MANUFACTURER,
                model="Zone",
            ).id
            _zone_device_ids[zone_id] = cached
        return cached

    entities: list[SensorEntity] = []

    # --- FREE: Apartment energy sensor ---
    entities.append(DigitalStromEnergySensor(coordinator))

    # --- FREE: License status (diagnostics) ---
    entities.append(DigitalStromLicenseSensor(coordinator))

    # --- FREE: Temperature sensors per zone ---
    for zone_id, zone_info in coordinator.zones.items():
        if enabled_zones and zone_id not in enabled_zones:
            continue

        # --- FREE: Active-scene sensors (light + shade) ---
        # Shows which dS scene is currently active in the zone (e.g. "Scene 1",
        # "All off", a user-named scene). The scene state is already tracked by
        # the coordinator from callScene events + getLastCalledScene.
        zone_groups = zone_info.get("groups", [])
        if GROUP_LIGHT in zone_groups:
            entities.append(
                DigitalStromActiveSceneSensor(
                    coordinator, zone_id, zone_info, GROUP_LIGHT
                )
            )
        if GROUP_SHADE in zone_groups:
            entities.append(
                DigitalStromActiveSceneSensor(
                    coordinator, zone_id, zone_info, GROUP_SHADE
                )
            )

        if coordinator.has_temp_control(zone_id):
            # Zone with temperature control: current + target temp + heating output
            if coordinator.get_current_temperature(zone_id) is not None:
                entities.append(
                    DigitalStromCurrentTempSensor(coordinator, zone_id, zone_info)
                )
            if coordinator.get_temperature(zone_id) is not None:
                entities.append(
                    DigitalStromTargetTempSensor(coordinator, zone_id, zone_info)
                )
            # Heating control output (0-100%)
            if coordinator.get_control_value(zone_id) is not None:
                entities.append(
                    DigitalStromHeatingOutputSensor(coordinator, zone_id, zone_info)
                )
            # Control value (signed): negative = cooling, positive = heating demand.
            # Only for real climate zones (temperature or control value present), so
            # it also appears in cooling mode but not for zones that only pass
            # has_temp_control through a standalone temperature reading.
            if (
                coordinator.get_current_temperature(zone_id) is not None
                or coordinator.get_control_value(zone_id) is not None
            ):
                entities.append(
                    DigitalStromControlValueSensor(coordinator, zone_id, zone_info)
                )
        else:
            # Zone without temp control: show temperature if available from any source
            temp = coordinator.get_any_temperature(zone_id)
            if temp is not None:
                entities.append(
                    DigitalStromTemperatureSensor(coordinator, zone_id, zone_info)
                )

    # --- FREE: Device sensors (Ulux CO2, Lux, Temp, Humidity) ---
    for dsuid, dev in coordinator.devices.items():
        zone_id = dev.get("zone_id")
        if enabled_zones and zone_id not in enabled_zones:
            continue
        for sensor in dev.get("sensors", []):
            stype = sensor.get("type", -1)
            if stype not in DEVICE_SENSOR_MAP:
                continue
            sensor_config = DEVICE_SENSOR_MAP[stype]
            # No per-device power/energy sensors: polling them (getSensorValue2)
            # disturbs dSM metering and events rarely carry values. Per-circuit (dSM)
            # power/energy is kept.
            if stype in (SENSOR_ACTIVE_POWER, SENSOR_ACTIVE_ENERGY):
                continue
            if sensor_config.get("per_device"):
                has_value = True
            else:
                has_value = (
                    sensor.get("value") is not None
                    or coordinator.get_device_sensor_value(dsuid, stype) is not None
                )
            if has_value:
                via_zone_id = (
                    _zone_device_id(dev.get("zone_id", 0), dev.get("zone_name", ""))
                    if sensor_config.get("per_device")
                    else None
                )
                entities.append(
                    DigitalStromDeviceSensor(
                        coordinator, dsuid, dev, stype, sensor_config, via_zone_id
                    )
                )

    # --- PRO: Outdoor weather sensors (physical weather station) ---
    # The dSS weather station is event-based: it only pushes a value when that
    # value changes. When it is windstill the dSS sends no wind-gust value, so
    # the key is simply absent from getSensorValues — that is missing data, not
    # an unavailable sensor. Gating creation on "key present right now" meant a
    # sensor that existed before vanished after a restart/reload during a quiet
    # spell and HA left its registry entry stuck as restored/unavailable.
    # Fix: create a sensor for every outdoor key that is either present now OR
    # was ever registered before (the entity registry is our record of "once
    # existed"). RestoreSensor then carries the last value across restarts, and
    # availability stays tied to the dSS connection only. (René / outdoor_windgust)
    if coordinator.pro_enabled:
        ent_reg = er.async_get(hass)
        registered = er.async_entries_for_config_entry(ent_reg, entry.entry_id)

        outdoor_prefix = f"ds_{dss_id}_outdoor_"
        known_outdoor: set[str] = set(coordinator.outdoor_sensors.keys())
        for ent in registered:
            if ent.domain == "sensor" and ent.unique_id.startswith(outdoor_prefix):
                known_outdoor.add(ent.unique_id[len(outdoor_prefix):])
        for sensor_key, sensor_def in OUTDOOR_SENSORS.items():
            if sensor_key in known_outdoor:
                entities.append(
                    DigitalStromOutdoorSensor(
                        coordinator, sensor_key, sensor_def
                    )
                )

        # --- PRO: Weather-service outdoor temperature + sun position (no station needed) ---
        # Same reasoning: recreate any ws sensor that already exists so a poll gap
        # never leaves it stuck unavailable.
        ws_prefix = f"ds_{dss_id}_ws_"
        known_ws: set[str] = {
            k for k in OUTDOOR_WS_SENSORS if coordinator.outdoor_value(k) is not None
        }
        for ent in registered:
            if ent.domain == "sensor" and ent.unique_id.startswith(ws_prefix):
                known_ws.add(ent.unique_id[len(ws_prefix):])
        for ws_key, ws_cfg in OUTDOOR_WS_SENSORS.items():
            if ws_key in known_ws:
                entities.append(DigitalStromWeatherServiceSensor(coordinator, ws_key, ws_cfg))

    # --- PRO: Per-circuit (dSM) power + energy sensors ---
    if coordinator.pro_enabled and coordinator.circuits:
        for circuit in coordinator.circuits:
            dsuid = circuit.get("dSUID", "")
            if dsuid:
                entities.append(DigitalStromCircuitSensor(coordinator, circuit, apartment_device_id))
                entities.append(DigitalStromCircuitEnergySensor(coordinator, circuit, apartment_device_id))

    # --- PRO: Apartment-level energy (kWh) — sum of all dSMs ---
    if coordinator.pro_enabled and coordinator.circuits:
        entities.append(DigitalStromApartmentEnergySensor(coordinator))

    # --- PRO: User Defined States (text sensors; binary ones live in binary_sensor) ---
    if coordinator.pro_enabled:
        for name, data in coordinator.user_states.items():
            if user_state_platform(hass, coordinator.dss_id, name, data) != "sensor":
                continue
            entities.append(DigitalStromUserStateSensor(coordinator, name))

    # Configurator timers/klokken are exposed as switch entities only
    # (one entity per timer to avoid duplicated sensor+switch pairs).

    # --- PRO: SW-UMR200 ventilation level (%) per output ---
    # The raw relay level (0..255) as a 0-100% value, so a dashboard can show
    # the actual ventilation level next to the on/off status (binary_sensor).
    for dev in (coordinator.get_umr200_devices() if coordinator.pro_enabled else []):
        zone_id = dev.get("zone_id")
        if enabled_zones and zone_id not in enabled_zones:
            continue
        for offset in VENTILATION_OUTPUT_OFFSETS:
            # Offset 0 (primary output) is always created, even without a seed value,
            # so the entity does not stay unavailable after a restart. Offset > 0 only
            # when the dSS reported a level for it (no phantom entities).
            if offset != 0 and coordinator.get_ventilation_output(dev["dsuid"], offset) is None:
                _LOGGER.debug(
                    "UMR200 %s (%s): no output at offset=%d in seed poll — "
                    "skipping ventilation level entity for this output",
                    dev["dsuid"][:12], dev.get("name", ""), offset,
                )
                continue
            entities.append(
                DigitalStromVentilationLevel(coordinator, dev, offset)
            )

    async_add_entities(entities)


class DigitalStromEnergySensor(CoordinatorEntity, SensorEntity):
    """Apartment-level power consumption sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = "power_consumption"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    def __init__(self, coordinator: DigitalStromCoordinator) -> None:
        super().__init__(coordinator)
        dss_id = coordinator.dss_id
        self._attr_unique_id = f"ds_{dss_id}_apartment_consumption"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_apartment")},
            "name": "Digital Strom Server",
            "manufacturer": MANUFACTURER,
            "model": "dSS",
        }

    @property
    def native_value(self) -> int | None:
        return self.coordinator.consumption

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


class DigitalStromLicenseSensor(CoordinatorEntity, SensorEntity):
    """License status diagnostics sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = "license_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:license"

    def __init__(self, coordinator: DigitalStromCoordinator) -> None:
        super().__init__(coordinator)
        dss_id = coordinator.dss_id
        self._attr_unique_id = f"ds_{dss_id}_license_status"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_apartment")},
            "name": "Digital Strom Server",
            "manufacturer": MANUFACTURER,
            "model": "dSS",
        }

    @property
    def native_value(self) -> str:
        info = self.coordinator.license_info
        if info.get("valid"):
            ltype = info.get("type", "pro")
            return f"Pro ({ltype})"
        return "Free"

    @property
    def extra_state_attributes(self) -> dict:
        info = self.coordinator.license_info
        attrs = {
            "valid": info.get("valid", False),
            "reason": info.get("reason", "unknown"),
            "license_type": info.get("type"),
            "validation_method": info.get("method"),
            "dss_id_sent": info.get("dss_id_sent", ""),
        }
        return attrs

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


class DigitalStromActiveSceneSensor(CoordinatorEntity, SensorEntity):
    """Shows which dS scene is currently active in a zone (light or shade).

    The dSS keeps the last-called scene per zone/group; the coordinator tracks
    it from callScene events and getLastCalledScene. This sensor surfaces that
    as a readable name (e.g. "Scene 1", "All off", or a user-named scene), so a
    user can see the physical scene state next to the on/off state.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:movie-open-play"

    def __init__(
        self,
        coordinator: DigitalStromCoordinator,
        zone_id: int,
        zone_info: dict,
        group: int,
    ) -> None:
        super().__init__(coordinator)
        self._zone_id = zone_id
        self._group = group
        dss_id = coordinator.dss_id
        gkey = "light" if group == GROUP_LIGHT else "shade"
        self._attr_unique_id = f"ds_{dss_id}_{zone_id}_active_scene_{gkey}"
        self._attr_translation_key = f"active_scene_{gkey}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_zone_{zone_id}")},
            "name": zone_info["name"],
            "manufacturer": MANUFACTURER,
            "model": "Zone",
            "suggested_area": zone_info["name"],
        }

    @property
    def native_value(self) -> str | None:
        state = self.coordinator.get_zone_state(self._zone_id, self._group)
        scene = state.get("scene")
        if scene is None:
            return None
        return self.coordinator.get_scene_display_name(
            self._zone_id, self._group, scene
        )

    @property
    def extra_state_attributes(self) -> dict:
        state = self.coordinator.get_zone_state(self._zone_id, self._group)
        return {
            "scene_number": state.get("scene"),
            "is_on": state.get("is_on"),
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


class DigitalStromTemperatureSensor(CoordinatorEntity, SensorEntity):
    """Zone temperature sensor (rooms without temp control)."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(
        self,
        coordinator: DigitalStromCoordinator,
        zone_id: int,
        zone_info: dict,
    ) -> None:
        super().__init__(coordinator)
        self._zone_id = zone_id
        dss_id = coordinator.dss_id
        self._attr_unique_id = f"ds_{dss_id}_{zone_id}_temperature"
        self._attr_translation_key = "temperature"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_zone_{zone_id}")},
            "name": zone_info["name"],
            "manufacturer": MANUFACTURER,
            "model": "Zone",
            "suggested_area": zone_info["name"],
        }

    @property
    def native_value(self) -> float | None:
        return self.coordinator.get_any_temperature(self._zone_id)

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


class DigitalStromCurrentTempSensor(CoordinatorEntity, SensorEntity):
    """Current (measured) temperature in a zone with temperature control."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(self, coordinator, zone_id, zone_info):
        super().__init__(coordinator)
        self._zone_id = zone_id
        dss_id = coordinator.dss_id
        self._attr_unique_id = f"ds_{dss_id}_{zone_id}_current_temp"
        self._attr_translation_key = "current_temperature"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_zone_{zone_id}")},
            "name": zone_info["name"],
            "manufacturer": MANUFACTURER,
            "model": "Zone",
            "suggested_area": zone_info["name"],
        }

    @property
    def native_value(self):
        return self.coordinator.get_current_temperature(self._zone_id)

    @callback
    def _handle_coordinator_update(self):
        self.async_write_ha_state()


class DigitalStromTargetTempSensor(CoordinatorEntity, SensorEntity):
    """Target (nominal) temperature in a zone with temperature control."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(self, coordinator, zone_id, zone_info):
        super().__init__(coordinator)
        self._zone_id = zone_id
        dss_id = coordinator.dss_id
        self._attr_unique_id = f"ds_{dss_id}_{zone_id}_target_temp"
        self._attr_translation_key = "target_temperature"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_zone_{zone_id}")},
            "name": zone_info["name"],
            "manufacturer": MANUFACTURER,
            "model": "Zone",
            "suggested_area": zone_info["name"],
        }

    @property
    def native_value(self):
        return self.coordinator.get_temperature(self._zone_id)

    @callback
    def _handle_coordinator_update(self):
        self.async_write_ha_state()


class DigitalStromHeatingOutputSensor(CoordinatorEntity, SensorEntity):
    """Heating control output (0-100%) for a zone with temperature control."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(self, coordinator, zone_id, zone_info):
        super().__init__(coordinator)
        self._zone_id = zone_id
        dss_id = coordinator.dss_id
        self._attr_unique_id = f"ds_{dss_id}_{zone_id}_heating_output"
        self._attr_translation_key = "heating_output"
        self._attr_icon = "mdi:radiator"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_zone_{zone_id}")},
            "name": zone_info["name"],
            "manufacturer": MANUFACTURER,
            "model": "Zone",
            "suggested_area": zone_info["name"],
        }

    @property
    def native_value(self):
        val = self.coordinator.get_control_value(self._zone_id)
        if val is not None:
            return round(val * 100 / 255) if val > 1 else round(val * 100)
        return None

    @callback
    def _handle_coordinator_update(self):
        self.async_write_ha_state()


class DigitalStromControlValueSensor(CoordinatorEntity, SensorEntity):
    """Signed zone control value from the dSS temperature control.

    Negative = cooling demand, positive = heating demand, magnitude = intensity
    (valve drive). Also works in cooling mode, where no setpoint exists. Raw value.
    """

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:valve"

    def __init__(self, coordinator, zone_id, zone_info):
        super().__init__(coordinator)
        self._zone_id = zone_id
        dss_id = coordinator.dss_id
        self._attr_unique_id = f"ds_{dss_id}_{zone_id}_control_value"
        self._attr_translation_key = "control_value"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_zone_{zone_id}")},
            "name": zone_info["name"],
            "manufacturer": MANUFACTURER,
            "model": "Zone",
            "suggested_area": zone_info["name"],
        }

    @property
    def native_value(self):
        val = self.coordinator.get_control_value(self._zone_id)
        return round(val, 1) if val is not None else None

    @callback
    def _handle_coordinator_update(self):
        self.async_write_ha_state()


class DigitalStromDeviceSensor(CoordinatorEntity, SensorEntity):
    """Device-level sensor (power/energy for Joker devices, CO2/temp/humidity for Ulux)."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: DigitalStromCoordinator,
        dsuid: str,
        dev_info: dict,
        sensor_type: int,
        sensor_config: dict,
        via_device_id: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._dsuid = dsuid
        self._sensor_type = sensor_type
        dss_id = coordinator.dss_id
        zone_id = dev_info.get("zone_id", 0)
        zone_name = dev_info.get("zone_name", "")
        dev_name = dev_info.get("name", "") or dsuid[:8]
        suffix = sensor_config["suffix"]
        self._attr_unique_id = f"ds_{dss_id}_dev_{dsuid}_{suffix.lower()}"
        translation_key = DEVICE_SENSOR_TRANSLATION_KEYS.get(sensor_type)
        if translation_key:
            self._attr_translation_key = translation_key
        else:
            self._attr_name = f"{dev_name} {suffix}"
        self._attr_device_class = sensor_config["device_class"]
        self._attr_native_unit_of_measurement = sensor_config["unit"]
        self._attr_state_class = sensor_config.get("state_class", SensorStateClass.MEASUREMENT)
        if "icon" in sensor_config:
            self._attr_icon = sensor_config["icon"]
        if sensor_config.get("per_device"):
            # Power/energy: own device entry, linked to the zone
            self._attr_device_info = {
                "identifiers": {(DOMAIN, f"{dss_id}_dev_{dsuid}")},
                "name": dev_name,
                "manufacturer": MANUFACTURER,
                "model": "Digital Strom Device",
                "via_device_id": via_device_id,
                "suggested_area": zone_name,
            }
        else:
            self._attr_device_info = {
                "identifiers": {(DOMAIN, f"{dss_id}_zone_{zone_id}")},
                "name": zone_name,
                "manufacturer": MANUFACTURER,
                "model": "Zone",
                "suggested_area": zone_name,
            }

    @property
    def native_value(self) -> float | None:
        val = self.coordinator.get_device_sensor_value(self._dsuid, self._sensor_type)
        if val is not None:
            return round(val, 1)
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


class DigitalStromWeatherServiceSensor(CoordinatorEntity, RestoreSensor):
    """Weather-service outdoor temperature / sun position (apartment, PRO).

    Sourced from /json/apartment/getSensorValues — works without a weather
    station. Keeps the last value across a poll gap or restart (RestoreSensor)
    and is only unavailable when the dSS connection drops."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: DigitalStromCoordinator, key: str, cfg: dict) -> None:
        super().__init__(coordinator)
        self._key = key
        self._last_value: float | None = None
        dss_id = coordinator.dss_id
        self._attr_unique_id = f"ds_{dss_id}_ws_{key}"
        self._attr_translation_key = cfg["tkey"]
        self._attr_icon = cfg["icon"]
        self._attr_native_unit_of_measurement = cfg["unit"]
        if cfg.get("device_class"):
            self._attr_device_class = cfg["device_class"]
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_apartment")},
            "name": "Digital Strom Server",
            "manufacturer": MANUFACTURER,
            "model": "dSS",
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and last.native_value is not None:
            self._last_value = last.native_value

    @property
    def native_value(self):
        value = self.coordinator.outdoor_value(self._key)
        if value is not None:
            self._last_value = value
        return self._last_value

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


class DigitalStromOutdoorSensor(CoordinatorEntity, RestoreSensor):
    """Outdoor weather sensor from dSS. PRO.

    Event-based: the dSS only pushes a value when it changes. Between events
    (e.g. no wind gust while it is windstill) the value is simply absent — that
    is missing data, not an unavailable sensor. So the last known value is kept
    and restored across restarts (RestoreSensor); the state is only "unknown"
    when no value has ever been seen, and only "unavailable" when the dSS
    connection itself drops (handled by CoordinatorEntity.available). No
    staleness/time-out check is applied."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: DigitalStromCoordinator,
        sensor_key: str,
        sensor_def: dict,
    ) -> None:
        super().__init__(coordinator)
        self._sensor_key = sensor_key
        self._last_value: float | None = None
        dss_id = coordinator.dss_id
        self._attr_unique_id = f"ds_{dss_id}_outdoor_{sensor_key}"
        translation_key = OUTDOOR_SENSOR_TRANSLATION_KEYS.get(sensor_key)
        if translation_key:
            self._attr_translation_key = translation_key
        else:
            self._attr_name = sensor_def["name"]
        self._attr_device_class = sensor_def["device_class"]
        self._attr_native_unit_of_measurement = sensor_def["unit"]
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_apartment")},
            "name": "Digital Strom Server",
            "manufacturer": MANUFACTURER,
            "model": "dSS",
        }

    async def async_added_to_hass(self) -> None:
        """Restore the last known value so a restart during a quiet spell does
        not blank the sensor."""
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and last.native_value is not None:
            self._last_value = last.native_value

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.outdoor_sensors.get(self._sensor_key, {})
        value = data.get("value") if isinstance(data, dict) else None
        if value is not None:
            self._last_value = value
        return self._last_value

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


class DigitalStromCircuitSensor(CoordinatorEntity, SensorEntity):
    """Per-circuit (dSM) instantaneous power consumption."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 0

    def __init__(
        self,
        coordinator: DigitalStromCoordinator,
        circuit: dict,
        apartment_device_id: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._dsuid = circuit.get("dSUID", "")
        dss_id = coordinator.dss_id
        circuit_name = circuit.get("name", self._dsuid[:8])
        hw_name = circuit.get("hwName", "dSM")
        self._attr_unique_id = f"ds_{dss_id}_circuit_{self._dsuid}"
        self._attr_translation_key = "circuit_power"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_circuit_{self._dsuid}")},
            "name": circuit_name,
            "manufacturer": MANUFACTURER,
            "model": hw_name,
            "via_device_id": apartment_device_id,
        }

    @property
    def native_value(self) -> int | None:
        val = self.coordinator.get_circuit_power(self._dsuid)
        return val if val else 0

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


class DigitalStromCircuitEnergySensor(CoordinatorEntity, SensorEntity):
    """Per-circuit (dSM) cumulative energy meter — feeds HA Energy Dashboard."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2

    def __init__(
        self,
        coordinator: DigitalStromCoordinator,
        circuit: dict,
        apartment_device_id: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._dsuid = circuit.get("dSUID", "")
        dss_id = coordinator.dss_id
        circuit_name = circuit.get("name", self._dsuid[:8])
        hw_name = circuit.get("hwName", "dSM")
        self._attr_unique_id = f"ds_{dss_id}_circuit_{self._dsuid}_energy"
        self._attr_translation_key = "circuit_energy"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_circuit_{self._dsuid}")},
            "name": circuit_name,
            "manufacturer": MANUFACTURER,
            "model": hw_name,
            "via_device_id": apartment_device_id,
        }

    @property
    def native_value(self) -> float | None:
        return self.coordinator.get_circuit_energy_kwh(self._dsuid)

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


class DigitalStromApartmentEnergySensor(CoordinatorEntity, SensorEntity):
    """Apartment-wide cumulative energy — sum of all dSM meters."""

    _attr_has_entity_name = True
    _attr_translation_key = "apartment_energy"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: DigitalStromCoordinator) -> None:
        super().__init__(coordinator)
        dss_id = coordinator.dss_id
        self._attr_unique_id = f"ds_{dss_id}_apartment_energy"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_apartment")},
            "name": "Digital Strom Server",
            "manufacturer": MANUFACTURER,
            "model": "dSS",
        }

    @property
    def native_value(self) -> float | None:
        return self.coordinator.apartment_energy_kwh

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


class DigitalStromUserStateSensor(CoordinatorEntity, SensorEntity):
    """A multi-valued dSS User Defined / apartment state (text sensor)."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:state-machine"

    def __init__(
        self,
        coordinator: DigitalStromCoordinator,
        state_name: str,
    ) -> None:
        super().__init__(coordinator)
        self._state_name = state_name
        dss_id = coordinator.dss_id
        # Sanitize state name for unique_id (stable across renames in dSS)
        safe = state_name.replace(".", "_").replace(" ", "_")
        self._attr_unique_id = f"ds_{dss_id}_userstate_{safe}"
        self._attr_name = coordinator.friendly_state_name(state_name)
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_apartment")},
            "name": "Digital Strom Server",
            "manufacturer": MANUFACTURER,
            "model": "dSS",
        }

    @property
    def native_value(self) -> str | None:
        data = self.coordinator.get_user_state(self._state_name)
        if not data:
            return None
        state = data.get("state")
        if state:
            return str(state)
        value = data.get("value")
        return str(value) if value is not None else None

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


class DigitalStromVentilationLevel(CoordinatorEntity, SensorEntity):
    """Ventilation output level (%) for one SW-UMR200 output.

    The raw relay level (getOutputValue, 0..255) mapped to 0-100%. Paired with
    the ventilatiestatus binary_sensor (>10% = on). Read-only. Free.
    """

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_icon = "mdi:fan"

    def __init__(
        self,
        coordinator: DigitalStromCoordinator,
        dev: dict,
        offset: int,
    ) -> None:
        super().__init__(coordinator)
        self._dsuid = dev["dsuid"]
        self._offset = offset
        dss_id = coordinator.dss_id
        zone_id = dev.get("zone_id", 0)
        dev_name = dev.get("name") or self._dsuid[:8]
        self._attr_unique_id = f"ds_{dss_id}_dev_{self._dsuid}_ventlevel_{offset}"
        self._attr_name = f"{dev_name} ventilatieniveau uitgang {offset + 1}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{dss_id}_zone_{zone_id}")},
            "name": dev.get("zone_name", ""),
            "manufacturer": MANUFACTURER,
            "model": "Zone",
            "suggested_area": dev.get("zone_name", ""),
        }

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.get_ventilation_output(self._dsuid, self._offset)
        if not data:
            return None
        return data.get("pct")

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.get_ventilation_output(self._dsuid, self._offset) or {}
        return {
            "raw_output": data.get("raw"),
            "output": self._offset + 1,
            "dsuid": self._dsuid,
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()
