"""Add-on options (/data/options.json, written by the Supervisor on every start).

Every value has a neutral default (example entity names in the style of
EMHASS), so a missing key never crashes the add-on; the entities themselves
must be set in the Configuration tab. The form in the add-on's Configuration tab is
generated from the `schema` in config.yaml; labels come from
translations/en.yaml.
"""
import json
import logging
import os
import re
from datetime import datetime, timezone

log = logging.getLogger("config")

OPTIONS_FILE = os.environ.get("OPTIONS_FILE", "/data/options.json")
_ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")

DEFAULT_FLOORS = [
    {"name": "ground_floor",
     "temperature_sensor": "sensor.ground_floor_temperature",
     "heating_switch": "switch.ground_floor_heating"},
]


def load_options() -> dict:
    try:
        with open(OPTIONS_FILE, "r") as f:
            return json.load(f)
    except FileNotFoundError:
        log.warning("%s not found, using defaults", OPTIONS_FILE)
        return {}


def _entity(opts, key, default, problems):
    """Entity option: blank -> None (optional) or default (required)."""
    value = (opts.get(key, default) or "").strip()
    if not value:
        return None
    if not _ENTITY_RE.match(value):
        problems.append(f"{key}: '{value}' is not a valid entity id")
    return value


def _entity_list(opts, key, problems):
    """Comma-separated entity ids (e.g. one sensor per roof plane)."""
    out = []
    for part in (opts.get(key) or "").split(","):
        part = part.strip()
        if not part:
            continue
        if not _ENTITY_RE.match(part):
            problems.append(f"{key}: '{part}' is not a valid entity id")
            continue
        out.append(part)
    return out


class Config:
    def __init__(self, opts=None):
        opts = load_options() if opts is None else opts
        problems = []

        self.ha_url = opts.get("ha_url", "http://supervisor/core")
        self.poll_interval = int(opts.get("poll_interval_seconds", 300))
        self.log_level = opts.get("log_level", "info")
        # Supervisor injects this automatically when hassio_api/homeassistant_api: true
        self.token = os.environ.get("SUPERVISOR_TOKEN", "")

        # --- models (new flat options; old "models" list still understood) ---
        legacy = {m.get("name"): m.get("enabled") for m in opts.get("models", []) or []}
        self.pv_enabled = bool(opts.get("pv_enabled", legacy.get("pv_forecast_correction", True)))
        self.thermal_enabled = bool(opts.get("thermal_enabled", legacy.get("building_thermal", False)))

        # --- site (empty -> taken from the Home Assistant configuration) ---
        self.latitude = float(opts["latitude"]) if opts.get("latitude") not in (None, "") else None
        self.longitude = float(opts["longitude"]) if opts.get("longitude") not in (None, "") else None
        self.timezone = (opts.get("timezone") or "").strip() or None

        # --- PV sensors ---
        self.pv_solcast_today = _entity(opts, "pv_solcast_today", "sensor.solcast_pv_forecast_forecast_today", problems)
        self.pv_solcast_tomorrow = _entity(opts, "pv_solcast_tomorrow", "sensor.solcast_pv_forecast_forecast_tomorrow", problems)
        self.pv_actual_power = _entity(opts, "pv_actual_power", "sensor.power_photovoltaics", problems)
        self.pv_actual_power_fallback = _entity(opts, "pv_actual_power_fallback", "", problems)
        self.pv_irradiance = _entity(opts, "pv_irradiance", "", problems)

        self.pv_secondary_today = _entity_list(opts, "pv_forecast_solar_today", problems)
        self.pv_secondary_tomorrow = _entity_list(opts, "pv_forecast_solar_tomorrow", problems)
        self.pv_curtailed = _entity(opts, "pv_curtailed_entity", "", problems)
        self.pv_reference_irradiance = _entity(opts, "pv_reference_irradiance", "", problems)
        self.weather_pressure = _entity(opts, "weather_pressure", "", problems)
        self.weather_humidity = _entity(opts, "weather_humidity", "", problems)
        self.weather_reference_history = str(opts.get("weather_reference_history") or "").strip()
        kwp = opts.get("pv_peak_power_kw")
        self.pv_peak_power_kw = float(kwp) if kwp not in (None, "") and float(kwp) > 0 else None
        # 1.0.0: intraday PV forecast for the rest of today from Open-Meteo (shadow mode, needs internet)
        self.pv_nwp_intraday = bool(opts.get("pv_nwp_intraday", False))

        # --- thermal sensors ---
        self.thermal_outdoor_temp = _entity(opts, "thermal_outdoor_temp", "sensor.outdoor_temperature", problems)
        self.thermal_outdoor_temp_fallback = _entity(opts, "thermal_outdoor_temp_fallback", "", problems)
        self.thermal_heating_stage = _entity(opts, "thermal_heating_stage", "", problems)
        self.thermal_floors = []
        for i, fl in enumerate(opts.get("thermal_floors", DEFAULT_FLOORS) or []):
            name = re.sub(r"[^a-z0-9_]", "_", str(fl.get("name", "")).strip().lower())
            entry = {
                "name": name,
                "temp": _entity(fl, "temperature_sensor", "", problems),
                "temp_fallback": _entity(fl, "temperature_sensor_fallback", "", problems),
                "heat_switch": _entity(fl, "heating_switch", "", problems),
                "climate": _entity(fl, "climate", "", problems),
                "power": _entity(fl, "heating_power_sensor", "", problems),
            }
            if not name or not entry["temp"] or not (entry["heat_switch"] or entry["climate"] or entry["power"]):
                problems.append(f"thermal_floors[{i}]: needs name, temperature_sensor and one of "
                                "heating_switch, heating_power_sensor or climate")
                continue
            self.thermal_floors.append(entry)

        self.thermal_heating_power_threshold_w = float(opts.get("thermal_heating_power_threshold_w", 100) or 100)
        npw = opts.get("thermal_nominal_power_w")
        self.thermal_nominal_power_w = float(npw) if npw not in (None, "") and float(npw) > 0 else None

        # --- InfluxDB (v1 HTTP API, e.g. the InfluxDB add-on) ---
        self.influx_enabled = bool(opts.get("influxdb_enabled", False))
        self.influx_host = (opts.get("influxdb_host") or "a0d7b954-influxdb").strip()
        self.influx_port = int(opts.get("influxdb_port", 8086))
        self.influx_ssl = bool(opts.get("influxdb_ssl", False))
        self.influx_database = (opts.get("influxdb_database") or "homeassistant").strip()
        self.influx_username = opts.get("influxdb_username") or None
        self.influx_password = opts.get("influxdb_password") or None
        self.influx_snapshot_hour = int(opts.get("influxdb_dayahead_snapshot_hour", 20))
        self.influx_learn_history = bool(opts.get("influxdb_learn_from_history", True))
        self.influx_history_start = None
        hs = (opts.get("influxdb_history_start") or "").strip()
        if hs:
            try:
                d = datetime.strptime(hs, "%Y-%m-%d")
                self.influx_history_start = d.replace(tzinfo=timezone.utc)
            except ValueError:
                problems.append(f"influxdb_history_start: '{hs}' is not a date (YYYY-MM-DD)")

        if self.pv_enabled and not (self.pv_solcast_today and self.pv_solcast_tomorrow and self.pv_actual_power):
            problems.append("PV model needs pv_solcast_today, pv_solcast_tomorrow and pv_actual_power")
        self.problems = problems

    def resolve_site(self, ha_config):
        """Fill latitude/longitude/time zone from HA's /api/config where not set."""
        if self.latitude is None:
            self.latitude = float(ha_config["latitude"])
        if self.longitude is None:
            self.longitude = float(ha_config["longitude"])
        if self.timezone is None:
            self.timezone = ha_config["time_zone"]
