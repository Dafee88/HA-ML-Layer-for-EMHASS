import logging
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from config import Config
from ecowitt_model import StationModel, csi, local_hour, plant_features
from ha_client import HAClient, Publisher
from influx import InfluxWriter, line
from pv_model import (
    ENTITY_OUTPUT_CORRECTED,
    ENTITY_OUTPUT_CURVE,
    HORIZON_SLOTS,
    MIN_ELEVATION_LEARN,
    MIN_SLOT_COVERAGE,
    PLAUSIBLE_MAX_W,
    SLOT,
    SLOT_MID,
    DayAheadModel,
    NowcastModel,
    SlotAccumulator,
    blend_curve,
    daily_kwh,
    dayahead_features,
    is_low_output,
    nowcast_factor,
    parse_solcast,
    set_location,
    solar_position,
)
from building_thermal import EMHASS_SENSOR, BuildingThermalModel
from history import learn_from_history
from accuracy import DailyAccuracy
from local_weather import LocalWeatherModel, to_hpa
from reference_prior import ReferencePrior
from irradiance_correction import IrradianceCorrection
from intraday_nwp import IntradayNWP
from reference_plant import (CAP_OWN_W_PER_W_M2, MAX_REFERENCE_AGE_S, OwnSensorCheck, ReferencePlantModel,
                             backfill as reference_backfill, cap_potential)

ENTITY_TOMORROW_KWH = "sensor.pv_ml_forecast_tomorrow_kwh"
ENTITY_TODAY_REMAINING_KWH = "sensor.pv_ml_forecast_today_remaining_kwh"
ENTITY_LOCAL_CURVE = "sensor.pv_local_forecast_curve"      # station-only curve, runs in parallel
ENTITY_IRRADIANCE_CORRECTED = "sensor.pv_ml_irradiance_corrected"
WATCH_INTERVAL_S = 60
NOW_LOG_INTERVAL_S = 600       # the per-cycle "now:" line at INFO at most every 10 min (else DEBUG) ...
NOW_LOG_FACTOR_STEP = 0.1      # ... unless the forecast source changes or the nowcast factor moves this much
_now_log = {}
# PV far below the station's potential although not curtailed: snow on the
# panels, shading, a fault. Such readings are not learned (they would teach
# "Solcast is too high" or a too low W per W/m2 factor). Rule: pv_model.is_low_output
LOW_OUTPUT_WARN_S = 3600
SNOW_MAX_TEMP_C = 4.0          # an episode that starts at or below this can be snow -> station does not learn either

SOURCE_TEXT = "ha-ml-layer / day-ahead (Solcast + second provider) + station nowcast/fallback"


def _safe_float(state_dict):
    if state_dict is None:
        return None
    try:
        return float(state_dict["state"])
    except (KeyError, ValueError, TypeError):
        return None


def _plausible(value):
    return value is not None and 0 <= value <= PLAUSIBLE_MAX_W


def _attr(states, entity, key):
    return ((states.get(entity) or {}).get("attributes") or {}).get(key)


def _r(v, nd=1):
    return None if v is None else round(float(v), nd)


def _sum_states(states, entities):
    """Sum of several sensors (e.g. one per roof plane); None unless all are valid."""
    if not entities:
        return None
    vals = [_safe_float(states.get(e)) for e in entities]
    return None if any(v is None for v in vals) else sum(vals)


def station_day_kwh(station, weather, day, now, tz, tz_name, calib=1.0, csi_now=None):
    """(kWh, slots, weather factor) of the rest of a day from the station alone, or (None, 0, None)."""
    if station is None or not station.ready:
        return None, 0, None
    day_start = datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(timezone.utc)
    slots = [s for s in (day_start + i * SLOT for i in range(48)) if s + SLOT > now]
    if not slots:
        return 0.0, 0, None
    mids = [s + SLOT_MID for s in slots]
    ghi, elev, azi = solar_position(mids)
    f = weather.day_factor(day) if weather is not None else 1.0
    kwh = 0.0
    for s, m, g, e, a in zip(slots, mids, ghi, elev, azi):
        dt_h = max((s - now).total_seconds() / 3600.0, 0.0) if csi_now is not None else 99.0
        v = station.fallback(m, g, e, a, local_hour(m, tz_name), csi_now, dt_h, f)
        if v is None:
            return None, 0, None
        share = 1.0 if s >= now else max((s + SLOT - now) / SLOT, 0.0)
        kwh += v * calib * 0.5 / 1000.0 * share
    return kwh, len(slots), f


def daily_energy(rows, now, slot0, tz, today, tomorrow, dayahead, day_ctx, station, tz_name, weather=None,
                 calib=1.0):
    """kWh for tomorrow and for the rest of today.

    Solcast slots go through the day-ahead model (= raw Solcast while the model
    is gated off). Without Solcast slots for tomorrow, the station estimate
    (typical cloudiness only - weak) is used and flagged source=station."""
    out = {}
    for key, day in (("today_remaining", today), ("tomorrow", tomorrow)):
        sel = [r for r in rows if r[0].astimezone(tz).date() == day and r[0] + SLOT > now]
        if sel:
            mids = [r[0] + SLOT_MID for r in sel]
            ghi, elev, _azi = solar_position(mids)
            ml_kwh = sc_kwh = 0.0
            for (s0, p50, p10, p90), m, g, e in zip(sel, mids, ghi, elev):
                # the running slot only counts with its remaining share
                share = 1.0 if s0 >= now else max((s0 + SLOT - now) / SLOT, 0.0)
                v = dayahead.predict_or_solcast(dayahead_features(m, p50, p10, p90, g, e, day_ctx(s0)))
                ml_kwh += v * 0.5 / 1000.0 * share
                sc_kwh += p50 * 0.5 / 1000.0 * share
            out[key] = {"kwh": ml_kwh, "solcast_kwh": sc_kwh, "slots": len(sel),
                        "source": "ml" if dayahead.active else "solcast"}
            continue
        kwh, n, f = station_day_kwh(station, weather, day, now, tz, tz_name, calib)
        out[key] = {"kwh": kwh, "solcast_kwh": None, "slots": n,
                    "source": "station" if kwh is not None else "none",
                    "weather_factor": f if kwh is not None and weather is not None else None}
    return out


def _age_s(state, now):
    """Age of a value in s: the measurement time if the sensor has one (GeoSphere:
    attribute `updated`, ~10-25 min before it reaches HA), else the last report."""
    if not state:
        return None
    for t in ((state.get("attributes") or {}).get("updated"), state.get("last_reported"), state.get("last_updated")):
        try:
            return (now - datetime.fromisoformat(t)).total_seconds()
        except (TypeError, ValueError):
            continue
    return None


def pv_cycle(ha, cfg, dayahead, nowcast, slot_acc, log, influx=None, snapshot=None, station=None,
             accuracy=None, low=None, weather=None, irr_corr=None, ref_plant=None, own_check=None, nwp=None):
    """One cycle (default 5 min).

    Primary: Solcast (+ optional second provider) corrected by the day-ahead
    model; nowcast with the live irradiance sensor for the next ~2 h.
    Station: learns irradiance -> PV power, stands in for the actual power
    while the inverter curtails, and fills every slot the forecast APIs do not
    cover. The current value and the 48-slot curve are published every cycle
    (EMHASS reads the curve; REST states do not survive an HA restart)."""
    tz = ZoneInfo(cfg.timezone)
    wanted = [cfg.pv_solcast_today, cfg.pv_solcast_tomorrow, cfg.pv_actual_power,
              cfg.pv_actual_power_fallback, cfg.pv_irradiance, cfg.pv_curtailed,
              cfg.pv_reference_irradiance, cfg.thermal_outdoor_temp, cfg.thermal_outdoor_temp_fallback,
              cfg.weather_pressure, cfg.weather_humidity] \
        + cfg.pv_secondary_today + cfg.pv_secondary_tomorrow
    states = ha.get_states([e for e in wanted if e])
    now = datetime.now(timezone.utc)

    # --- forecast inputs ---------------------------------------------------
    rows = parse_solcast(
        _attr(states, cfg.pv_solcast_today, "detailedForecast"),
        _attr(states, cfg.pv_solcast_tomorrow, "detailedForecast"),
    )
    by_start = {int(r[0].timestamp()): r for r in rows}
    slot0 = int(now.timestamp() // SLOT.total_seconds() * SLOT.total_seconds())
    starts = [datetime.fromtimestamp(slot0 + i * SLOT.total_seconds(), timezone.utc) for i in range(HORIZON_SLOTS)]
    mids = [s + SLOT_MID for s in starts]
    ghi, elev, azi = solar_position(mids)
    g_now, e_now, a_now = solar_position([now])
    ghi_now, elev_now, azi_now = g_now[0], e_now[0], a_now[0]

    today = now.astimezone(tz).date()
    solcast_day = daily_kwh(rows, cfg.timezone)
    secondary_day = {today: _sum_states(states, cfg.pv_secondary_today),
                     today + timedelta(days=1): _sum_states(states, cfg.pv_secondary_tomorrow)}

    def day_ctx(ts):
        d = ts.astimezone(tz).date()
        return {"solcast_day_kwh": solcast_day.get(d), "secondary_day_kwh": secondary_day.get(d)}

    x_curve = []
    for s, m, g, e in zip(starts, mids, ghi, elev):
        r = by_start.get(int(s.timestamp()))
        x_curve.append(None if r is None else dayahead_features(m, r[1], r[2], r[3], g, e, day_ctx(s)))
    x_now = x_curve[0]

    # --- measurements ------------------------------------------------------
    actual = _safe_float(states.get(cfg.pv_actual_power))
    actual_source = cfg.pv_actual_power
    if actual is None and cfg.pv_actual_power_fallback:
        actual = _safe_float(states.get(cfg.pv_actual_power_fallback))
        actual_source = cfg.pv_actual_power_fallback
    if not _plausible(actual):
        log.warning("Actual PV missing/implausible (%s=%s, fallback %s) -- not learning this cycle.",
                    cfg.pv_actual_power, _safe_float(states.get(cfg.pv_actual_power)),
                    _safe_float(states.get(cfg.pv_actual_power_fallback)))
        actual = None
    irradiance = _safe_float(states.get(cfg.pv_irradiance)) if cfg.pv_irradiance else None
    if irradiance is not None and irradiance < 0:
        irradiance = None
    curtailed = bool(cfg.pv_curtailed) and (states.get(cfg.pv_curtailed) or {}).get("state") == "on"
    reference = _safe_float(states.get(cfg.pv_reference_irradiance)) if cfg.pv_reference_irradiance else None
    if reference is not None and reference < 0:
        reference = None
    reference_age = _age_s(states.get(cfg.pv_reference_irradiance), now) if reference is not None else None
    # online basis (0.10.3): the reference value while fresh; the own sensor otherwise (offline, blackout)
    reference_fresh = reference is not None and reference_age is not None and reference_age <= MAX_REFERENCE_AGE_S
    outdoor = _safe_float(states.get(cfg.thermal_outdoor_temp)) if cfg.thermal_outdoor_temp else None
    if outdoor is None and cfg.thermal_outdoor_temp_fallback:
        outdoor = _safe_float(states.get(cfg.thermal_outdoor_temp_fallback))

    # --- own sensor plausible? (snow/frost on the sensor: do not learn from it) ---
    own_low = False
    if own_check is not None and irradiance is not None:
        own_low = own_check.update(now, irradiance, reference if reference_fresh else None, elev_now, azi_now)
        own_check.save()
    own_blocked = own_check.blocked(now) if own_check is not None else False

    # --- potential PV power: reference plant model online, station model as fallback ---
    x_plant_now = potential_now = csi_now = None
    potential_station = potential_reference = None
    peak_w = cfg.pv_peak_power_kw * 1000.0 if cfg.pv_peak_power_kw else None
    if station is not None and irradiance is not None and elev_now > 0:
        x_plant_now = plant_features(irradiance, ghi_now, elev_now, azi_now, now)
        potential_station = cap_potential(station.potential(x_plant_now), irradiance, peak_w, CAP_OWN_W_PER_W_M2)
    if ref_plant is not None and reference_fresh:
        potential_reference = ref_plant.potential(reference, ghi_now, elev_now, azi_now)
    if potential_reference is not None:
        potential_now, potential_source = potential_reference, "reference"
    elif potential_station is not None and not own_low:
        potential_now, potential_source = potential_station, "station"
    else:
        potential_now, potential_source = None, "none"
    low_output = not curtailed and is_low_output(actual, potential_now,
                                                 x_now["solcast_p50"] if x_now else None)
    snow_possible = False
    if low is not None:
        if low_output:
            if "since" not in low:
                low["since"] = now
                # unknown temperature counts as cold: better skip learning than learn snow
                low["cold"] = outdoor is None or outdoor <= SNOW_MAX_TEMP_C
            snow_possible = low["cold"]
            if (now - low["since"]).total_seconds() >= LOW_OUTPUT_WARN_S and not low.get("warned"):
                low["warned"] = True
                log.warning("PV output far below the station potential for %d min (%.0f W vs %.0f W) - "
                            "snow on the panels, shading or a fault? Not learned meanwhile.",
                            (now - low["since"]).total_seconds() // 60, actual, potential_now)
        else:
            low.clear()
    if x_plant_now is not None and not own_low:
        if elev_now >= MIN_ELEVATION_LEARN:
            csi_now = csi(irradiance, ghi_now)
            station.update_csi(local_hour(now, cfg.timezone), csi_now)
            # warm low-output episodes (shading, changed plant) are learned by the
            # plant model; cold ones may be snow on the panels and are not
            if actual is not None and not curtailed and not snow_possible:
                station.learn(x_plant_now, actual)
        if reference_fresh:
            station.update_reference(irradiance, reference, elev_now)
    if station is not None:
        station.save()
    if ref_plant is not None and reference_fresh and actual is not None and not curtailed and not low_output:
        ref_plant.learn(reference, ghi_now, elev_now, azi_now, actual)
        ref_plant.save()

    # --- own irradiance corrected against the reference (published only, models keep the raw value) ---
    if irr_corr is not None:
        irr_corr.add(now, None if own_low else irradiance, reference if reference_fresh else None, ghi_now, elev_now)
        irr_corr.save()
        if irradiance is not None:
            ha.set_state(ENTITY_IRRADIANCE_CORRECTED, round(irr_corr.corrected(irradiance, ghi_now, elev_now), 1),
                         attributes=dict(irr_corr.attributes(), **{
                             "unit_of_measurement": "W/m²", "device_class": "irradiance",
                             "state_class": "measurement", "friendly_name": "Irradiance (station, corrected)",
                             "raw_w_m2": _r(irradiance), "reference_w_m2": _r(reference),
                             "source": "ha-ml-layer / own station corrected by a ratio table (clearness x sun "
                                       "elevation) learned against the reference irradiance"}))

    # --- local weather outlook (offline fallback for tomorrow's cloudiness) ----
    pressure_hpa = humidity = None
    if weather is not None:
        if cfg.weather_pressure:
            pressure_hpa = to_hpa(_safe_float(states.get(cfg.weather_pressure)),
                                  _attr(states, cfg.weather_pressure, "unit_of_measurement"))
        if cfg.weather_humidity:
            humidity = _safe_float(states.get(cfg.weather_humidity))
            if humidity is not None and not 0 <= humidity <= 100:
                humidity = None
        weather.add_irradiance(now, None if own_low else irradiance, ghi_now, elev_now)
        weather.add_pressure(now, pressure_hpa)
        weather.add_temperature(now, outdoor)
        weather.add_reference(now, reference, ghi_now, elev_now)
        if weather.evening(now, humidity):
            p = weather.pending or {}
            log.info("Local weather: outlook for %s csi regression=%s climatology=%s persistence=%s "
                     "reference prior=%s (clim %s), used: %s", p.get("date"), p.get("model"), p.get("clim"),
                     p.get("persist"), p.get("pre"), p.get("pre_clim"), weather.best() or "climatology")
        weather.save()

    # what the forecast models learn from: the actual power, or -- while the
    # inverter curtails -- the potential power seen by the station
    if curtailed:
        target, target_source = potential_now, potential_source
    elif low_output:
        target, target_source = None, "none (low output)"
    else:
        target, target_source = actual, "actual"

    # --- forecast models -------------------------------------------------------
    dayahead_now = dayahead.predict_or_solcast(x_now) if x_now is not None else None
    nowcast_now = x_nc = None
    if dayahead_now is not None and irradiance is not None and elev_now > 0 and not own_low:
        x_nc = nowcast.features(now, dayahead_now, irradiance, ghi_now, elev_now)
        nowcast_now = nowcast.predict(x_nc, dayahead_now)
    if target is not None and x_nc is not None and elev_now >= MIN_ELEVATION_LEARN:
        nowcast.learn(x_nc, target, dayahead_now)
        nowcast.save()

    prev_slot_start = slot_acc.start
    finished = slot_acc.add(starts[0], x_now, target)
    if finished is not None and finished[0] is not None:
        x_done, mean_done = finished
        if x_done["elevation"] >= MIN_ELEVATION_LEARN:
            dayahead.learn_slot(x_done, mean_done)
            dayahead.save()
        if influx is not None:
            influx.write([line("ml_layer_pv_slot", {
                "target_mean_w": _r(mean_done),
                "solcast_p50_w": _r(x_done["solcast_p50"]),
                "solcast_p10_w": _r(x_done["solcast_p10"]),
                "solcast_p90_w": _r(x_done["solcast_p90"]),
                "secondary_day_kwh": _r(x_done.get("secondary_day_kwh"), 2),
                "clear_sky_ghi_w_m2": _r(x_done["clear_sky_ghi"]),
                "elevation_deg": _r(x_done["elevation"], 2),
            }, ts=prev_slot_start)])

    # --- local station model: calibration learned from the scored days ---------
    calib = accuracy.local_calibration() if accuracy is not None else 1.0

    # --- curve: API slots corrected, missing slots from the station ------------
    factor = nowcast_factor(nowcast_now, dayahead_now) if dayahead_now is not None else 1.0
    values, sources = [], []
    for s, m, g, e, a, x in zip(starts, mids, ghi, elev, azi, x_curve):
        if x is not None:
            values.append(dayahead.predict_or_solcast(x))
            sources.append("solcast")
        elif e <= 0:
            values.append(0.0)
            sources.append("night")
        else:
            dt_h = max((s - now).total_seconds() / 3600.0, 0.0)
            wf = weather.day_factor(m.astimezone(tz).date()) if weather is not None else 1.0
            v = None if station is None else station.fallback(m, g, e, a, local_hour(m, cfg.timezone), csi_now, dt_h, wf)
            values.append(None if v is None else v * calib)
            sources.append("station")
    blended = blend_curve(starts, [v or 0.0 for v in values], now, factor)
    curve = [b if src == "solcast" else v for b, v, src in zip(blended, values, sources)]
    n_station = sources.count("station")
    n_solcast = sources.count("solcast")
    forecast_source = "station" if n_solcast == 0 and n_station else ("solcast+station" if n_station else "solcast")
    missing = sum(1 for v in curve if v is None)

    if x_now is not None:
        corrected_now = dayahead_now * factor if nowcast_now is not None else dayahead_now
    elif potential_now is not None:
        corrected_now = potential_now
    else:
        corrected_now = curve[0]

    def nmae(mae):
        return round(100.0 * mae / (cfg.pv_peak_power_kw * 1000.0), 2) if cfg.pv_peak_power_kw else None

    if corrected_now is not None:
        ha.set_state(ENTITY_OUTPUT_CORRECTED, round(corrected_now, 1), attributes={
            "unit_of_measurement": "W",
            "device_class": "power",
            "friendly_name": "PV Forecast (ML corrected)",
            "forecast_source": forecast_source,
            "fallback_slots": n_station,
            "current_mae_w": round(nowcast.current_mae if nowcast.active else dayahead.current_mae, 1),
            "mae_dayahead_w": round(dayahead.current_mae, 1),
            "mae_solcast_w": round(dayahead.baseline_mae, 1),
            "nmae_dayahead_pct": nmae(dayahead.current_mae),
            "nmae_solcast_pct": nmae(dayahead.baseline_mae),
            "mae_nowcast_w": round(nowcast.current_mae, 1),
            "mae_nowcast_baseline_w": round(nowcast.baseline_mae, 1),
            "dayahead_active": dayahead.active,
            "nowcast_active": nowcast.active,
            "samples_dayahead": dayahead.n_learned,
            "samples_nowcast": nowcast.n_learned,
            "dayahead_now_w": _r(dayahead_now),
            "solcast_p50_now_w": _r(x_now["solcast_p50"]) if x_now else None,
            "secondary_today_kwh": _r(secondary_day[today], 2),
            "nowcast_factor": round(factor, 3),
            "actual_source": actual_source,
            "learning_target": target_source,
            "curtailed": curtailed,
            "low_output": low_output,
            "low_output_snow_possible": snow_possible,
            "low_output_since": low["since"].isoformat() if low and low.get("since") else None,
            "irradiance_w_m2": _r(irradiance),
            "station_potential_w": _r(potential_now),
            "potential_source": potential_source,
            "potential_station_w": _r(potential_station),
            "potential_reference_w": _r(potential_reference),
            "reference_age_s": None if reference_age is None else round(reference_age),
            "own_sensor_low": own_low,
            "own_sensor_blocked": own_blocked,
            "reference_plant_w_per_w_m2": _r(ref_plant.ratio, 3) if ref_plant else None,
            "station_ready": station.ready if station else False,
            "station_w_per_w_m2": _r(station.ratio, 3) if station else None,
            "station_plant_active": station.plant.active if station else False,
            "irradiance_vs_reference": _r(station.ref_ratio, 3) if station else None,
            "source": SOURCE_TEXT,
        })

    if missing:
        log.warning("No forecast for %d of %d slots (no Solcast data, station not ready) -- curve not published.",
                    missing, len(curve))
    else:
        ha.set_state(ENTITY_OUTPUT_CURVE, round(curve[0], 1), attributes={
            "unit_of_measurement": "W",
            "device_class": "power",
            "friendly_name": "PV Forecast Curve (ML corrected)",
            "forecasts": [{"date": s.isoformat(), "p_pv_forecast": round(v, 1)} for s, v in zip(starts, curve)],
            "forecast_source": forecast_source,
            "fallback_slots": n_station,
            "nowcast_factor": round(factor, 3),
            "source": SOURCE_TEXT,
        })

    # --- local station curve: always computed, independent of Solcast ---------
    local_curve = None
    if station is not None and station.ready:
        local_curve = []
        for s, m, g, e, a in zip(starts, mids, ghi, elev, azi):
            dt_h = max((s - now).total_seconds() / 3600.0, 0.0)
            wf = weather.day_factor(m.astimezone(tz).date()) if weather is not None else 1.0
            v = station.fallback(m, g, e, a, local_hour(m, cfg.timezone), csi_now, dt_h, wf)
            local_curve.append(None if v is None else v * calib)
        if any(v is None for v in local_curve):
            local_curve = None
    local_today, _, _ = station_day_kwh(station, weather, today, now, tz, cfg.timezone, calib, csi_now)
    local_tomorrow, _, local_wf = station_day_kwh(station, weather, today + timedelta(days=1), now, tz,
                                                  cfg.timezone, calib)
    if local_curve is not None:
        ha.set_state(ENTITY_LOCAL_CURVE, round(local_curve[0], 1), attributes={
            "unit_of_measurement": "W",
            "device_class": "power",
            "friendly_name": "PV Forecast Curve (local station)",
            "forecasts": [{"date": s.isoformat(), "p_pv_forecast": round(v, 1)} for s, v in zip(starts, local_curve)],
            "today_remaining_kwh": _r(local_today, 2),
            "tomorrow_kwh": _r(local_tomorrow, 2),
            "calibration": round(calib, 3),
            "weather_factor_tomorrow": _r(local_wf, 3),
            "csi_now": _r(csi_now, 3),
            "error_local_pct": accuracy.publish_value("local_error_kwh") if accuracy is not None else None,
            "source": "ha-ml-layer / local weather station only (station plant model, measured and "
                      "typical cloudiness, local weather outlook) - works without internet",
        })

    last = _now_log.get("t")
    changed = (last is None or (now - last).total_seconds() >= NOW_LOG_INTERVAL_S
               or _now_log.get("source") != forecast_source
               or abs(_now_log.get("factor", factor) - factor) >= NOW_LOG_FACTOR_STEP)
    if changed:
        _now_log.update(t=now, source=forecast_source, factor=factor)
    log.log(
        logging.INFO if changed else logging.DEBUG,
        "now: source=%s solcast=%s dayahead=%s nowcast=%s factor=%.2f actual=%s potential=%s%s | "
        "MAE dayahead=%.1fW vs solcast=%.1fW (n=%d, active=%s) nowcast=%.1fW vs %.1fW (n=%d, active=%s) "
        "station n=%d ready=%s",
        forecast_source,
        "-" if x_now is None else f"{x_now['solcast_p50']:.0f}W",
        "-" if dayahead_now is None else f"{dayahead_now:.0f}W",
        "-" if nowcast_now is None else f"{nowcast_now:.0f}W", factor,
        "-" if actual is None else f"{actual:.0f}W",
        "-" if potential_now is None else f"{potential_now:.0f}W",
        " CURTAILED" if curtailed else "",
        dayahead.current_mae, dayahead.baseline_mae, dayahead.n_learned, dayahead.active,
        nowcast.current_mae, nowcast.baseline_mae, nowcast.n_learned, nowcast.active,
        station.n_ratio if station else 0, station.ready if station else False,
    )

    # --- daily energy for EMHASS soc_final / battery reserve -------------------
    tomorrow = today + timedelta(days=1)
    energy = daily_energy(rows, now, starts[0], tz, today, tomorrow, dayahead, day_ctx, station, cfg.timezone, weather,
                          calib)
    for entity, key, name, sec in (
            (ENTITY_TOMORROW_KWH, "tomorrow", "PV Forecast Tomorrow (ML)", secondary_day.get(tomorrow)),
            (ENTITY_TODAY_REMAINING_KWH, "today_remaining", "PV Forecast Today Remaining (ML)", None)):
        e = energy[key]
        ha.set_state(entity, "unknown" if e["kwh"] is None else round(e["kwh"], 2), attributes={
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "friendly_name": name,
            "source": e["source"],
            "solcast_kwh": _r(e["solcast_kwh"], 2),
            "secondary_kwh": _r(sec, 2) if key == "tomorrow" else None,
            "slots": e["slots"],
            "model_active": dayahead.active,
            "local_weather_factor": _r(e.get("weather_factor"), 3),
        })
    if weather is not None:
        weather.publish(ha, now, pressure_hpa)

    # --- intraday forecast from Open-Meteo (1.0.0, shadow: published only, nothing uses it) ---
    if nwp is not None:
        try:
            ml_rest = energy["today_remaining"]["kwh"]
            pred = nwp.cycle(now, actual, elev_now, curtailed, low_output, cfg.poll_interval)
            nwp.publish(ha, now, pred, ml_rest)
            if influx is not None:
                age = None if nwp.fetched_at is None else round((now - nwp.fetched_at).total_seconds())
                influx.write([line("ml_layer_nwp", IntradayNWP.influx_fields(pred, ml_rest, age) or {}, ts=now)])
        except Exception:
            log.exception("Intraday NWP (shadow) failed - PV forecast continues unchanged")

    local_now = now.astimezone(tz)
    if accuracy is not None:
        if local_now.hour >= cfg.influx_snapshot_hour:
            e = energy["tomorrow"]
            if e["source"] in ("ml", "solcast"):
                accuracy.note_forecast(tomorrow, e["kwh"], e["solcast_kwh"], e["source"])
            if local_tomorrow is not None and calib > 0:
                accuracy.note_local(tomorrow, local_tomorrow, local_tomorrow / calib)
        accuracy.add(now, local_now.date(), actual, 2 * cfg.poll_interval + 60, curtailed, low_output,
                     potential_w=potential_now)
        accuracy.save()
        accuracy.publish(ha)

    if influx is None:
        return
    influx.write([line("ml_layer_pv", {
        "solcast_p50_w": _r(x_now["solcast_p50"]) if x_now else None,
        "solcast_p10_w": _r(x_now["solcast_p10"]) if x_now else None,
        "solcast_p90_w": _r(x_now["solcast_p90"]) if x_now else None,
        "secondary_today_kwh": _r(secondary_day[today], 2),
        "dayahead_w": _r(dayahead_now),
        "nowcast_w": _r(nowcast_now),
        "nowcast_factor": _r(factor, 3),
        "published_w": _r(corrected_now),
        "actual_w": _r(actual),
        "target_w": _r(target),
        "curtailed": curtailed,
        "low_output": low_output,
        "irradiance_w_m2": _r(irradiance),
        "reference_irradiance_w_m2": _r(reference),
        "station_potential_w": _r(potential_now),
        "potential_station_w": _r(potential_station),
        "potential_reference_w": _r(potential_reference),
        "potential_source": potential_source,
        "own_sensor_low": own_low,
        "station_w_per_w_m2": _r(station.ratio, 4) if station else None,
        "irradiance_vs_reference": _r(station.ref_ratio, 4) if station else None,
        "irradiance_corrected_w_m2": _r(irr_corr.corrected(irradiance, ghi_now, elev_now))
        if irr_corr is not None and irradiance is not None else None,
        "clear_sky_ghi_w_m2": _r(ghi_now),
        "elevation_deg": _r(elev_now, 2),
        "azimuth_deg": _r(azi_now, 1),
        "mae_dayahead_w": _r(dayahead.current_mae),
        "mae_solcast_w": _r(dayahead.baseline_mae),
        "mae_nowcast_w": _r(nowcast.current_mae),
        "dayahead_active": dayahead.active,
        "nowcast_active": nowcast.active,
        "fallback_slots": n_station,
        "forecast_source": forecast_source,
        "tomorrow_kwh": _r(energy["tomorrow"]["kwh"], 2),
        "tomorrow_solcast_kwh": _r(energy["tomorrow"]["solcast_kwh"], 2),
        "today_remaining_kwh": _r(energy["today_remaining"]["kwh"], 2),
        "pressure_hpa": _r(pressure_hpa, 2),
        "local_weather_csi_forecast": _r((weather.pending or {}).get("model"), 4) if weather else None,
    }, ts=now)])

    # once per evening: what EMHASS plans with for tomorrow (raw forecasts + ML curve)
    if snapshot is not None and local_now.hour >= cfg.influx_snapshot_hour \
            and snapshot.get("date") != local_now.date():
        tomorrow = local_now.date() + timedelta(days=1)
        rows_tm = [r for r in rows if r[0].astimezone(tz).date() == tomorrow]
        if rows_tm:
            mids_tm = [r[0] + SLOT_MID for r in rows_tm]
            ghi_tm, elev_tm, _azi_tm = solar_position(mids_tm)
            lines = []
            for (s0, p50, p10, p90), m, g, e in zip(rows_tm, mids_tm, ghi_tm, elev_tm):
                ml = dayahead.predict_or_solcast(dayahead_features(m, p50, p10, p90, g, e, day_ctx(s0)))
                lines.append(line("ml_layer_dayahead", {
                    "solcast_p50_w": _r(p50), "solcast_p10_w": _r(p10), "solcast_p90_w": _r(p90),
                    "secondary_day_kwh": _r(secondary_day.get(tomorrow), 2),
                    "ml_dayahead_w": _r(ml),
                }, tags={"issued": local_now.date().isoformat()}, ts=s0))
            if influx.write(lines):
                snapshot["date"] = local_now.date()
                log.info("InfluxDB: day-ahead snapshot for %s written (%d slots)", tomorrow, len(lines))


def log_influx_inventory(influx, cfg, log):
    """Once at start: which history of the configured sensors is in InfluxDB
    (read-only). Basis for learning from history."""
    entities = [cfg.pv_solcast_today, cfg.pv_solcast_tomorrow, cfg.pv_actual_power,
                cfg.pv_actual_power_fallback, cfg.pv_irradiance, cfg.pv_curtailed,
                cfg.pv_reference_irradiance, cfg.thermal_outdoor_temp] \
        + cfg.pv_secondary_today + cfg.pv_secondary_tomorrow \
        + [f["temp"] for f in cfg.thermal_floors]
    for e in [e for e in dict.fromkeys(entities) if e]:
        inv = influx.inventory(e)
        if inv is None:
            log.warning("InfluxDB history check: query failed for %s (see InfluxDB warning above)", e)
            return
        if not inv:
            log.info("InfluxDB history: %s -> no data", e)
        for m in inv:
            days = (m["last"] - m["first"]) / 86400 if m.get("first") and m.get("last") else 0
            curve = any("detailedforecast" in f.lower() for f in m["fields"])
            log.info("InfluxDB history: %s -> '%s' %s .. %s (%.0f days), fields: %s%s",
                     e, m["measurement"],
                     datetime.fromtimestamp(m["first"], timezone.utc).date() if m.get("first") else "?",
                     datetime.fromtimestamp(m["last"], timezone.utc).date() if m.get("last") else "?",
                     days, ", ".join(m["fields"][:8]),
                     " | Solcast 30-min curve stored: YES" if curve else
                     (" | Solcast 30-min curve stored: no" if "solcast" in e else ""))


def run():
    cfg = Config()
    logging.basicConfig(level=cfg.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    log = logging.getLogger("main")
    for problem in cfg.problems:
        log.error("Configuration: %s", problem)

    if not cfg.pv_enabled and not cfg.thermal_enabled:
        log.info("All models disabled (add-on option), exiting.")
        return

    ha = Publisher(HAClient(cfg.ha_url, cfg.token),
                   ENTITY_OUTPUT_CURVE if cfg.pv_enabled else EMHASS_SENSOR)
    if None in (cfg.latitude, cfg.longitude, cfg.timezone):
        while True:
            try:
                cfg.resolve_site(ha.get_config())
                break
            except Exception as exc:
                log.warning("Could not read location from Home Assistant (%s), retrying in 60 s", exc)
                time.sleep(60)
    set_location(cfg.latitude, cfg.longitude, cfg.timezone)
    dayahead = DayAheadModel() if cfg.pv_enabled else None
    nowcast = NowcastModel() if cfg.pv_enabled else None
    slot_acc = SlotAccumulator(
        max(1, round(MIN_SLOT_COVERAGE * SLOT.total_seconds() / cfg.poll_interval)))
    station = StationModel(poll_s=cfg.poll_interval) if cfg.pv_enabled and cfg.pv_irradiance else None
    thermal = BuildingThermalModel(cfg, max_gap_s=2 * cfg.poll_interval + 60) if cfg.thermal_enabled else None
    prior = None
    if station is not None and cfg.weather_reference_history:
        try:
            prior = ReferencePrior(cfg.weather_reference_history, cfg.timezone, cfg.influx_snapshot_hour).load()
        except Exception as exc:
            log.warning("Reference prior not available (%s): local weather outlook without it", exc)
    weather = LocalWeatherModel(bool(cfg.weather_pressure), bool(cfg.weather_humidity), cfg.timezone,
                                cfg.influx_snapshot_hour, use_temperature=bool(cfg.thermal_outdoor_temp),
                                prior=prior) if station is not None else None
    irr_corr = IrradianceCorrection() if station is not None and cfg.pv_reference_irradiance else None
    ref_plant = ReferencePlantModel(peak_w=cfg.pv_peak_power_kw * 1000.0 if cfg.pv_peak_power_kw else None) \
        if cfg.pv_enabled and cfg.pv_reference_irradiance else None
    own_check = OwnSensorCheck() if ref_plant is not None and station is not None else None

    influx = None
    if cfg.influx_enabled:
        influx = InfluxWriter(cfg.influx_host, cfg.influx_port, cfg.influx_database,
                              cfg.influx_username, cfg.influx_password, cfg.influx_ssl)
        log.info("InfluxDB enabled: %s", influx.describe())
        log_influx_inventory(influx, cfg, log)
        if thermal is not None:
            try:
                thermal.backfill(influx, ha=ha)
            except Exception:
                log.exception("Thermal history: rebuilding from InfluxDB failed, live learning continues")
        if weather is not None:
            try:
                weather.backfill(influx, cfg.pv_irradiance, cfg.weather_pressure, cfg.weather_humidity,
                                 temperature_entity=cfg.thermal_outdoor_temp,
                                 reference_entity=cfg.pv_reference_irradiance)
            except Exception:
                log.exception("Local weather history: rebuilding from InfluxDB failed, live learning continues")
        if ref_plant is not None:
            try:
                reference_backfill(influx, ref_plant, own_check, cfg.pv_actual_power, cfg.pv_irradiance,
                                   cfg.pv_reference_irradiance, cfg.pv_curtailed, station=station,
                                   tz_name=cfg.timezone)
            except Exception:
                log.exception("Reference plant model: learning from InfluxDB failed, live learning continues")
        if irr_corr is not None:
            try:
                irr_corr.backfill(influx, cfg.pv_irradiance, cfg.pv_reference_irradiance)
            except Exception:
                log.exception("Irradiance correction: learning from InfluxDB failed, live learning continues")
        if dayahead is not None and cfg.influx_learn_history:
            try:
                dayahead = learn_from_history(influx, cfg, station, dayahead)
            except Exception:
                log.exception("History: learning from InfluxDB failed, live learning continues")
    nwp = None
    if cfg.pv_enabled and cfg.pv_nwp_intraday:
        try:
            home = ha.get_config()       # Open-Meteo at the Home Assistant home location
            lat, lon = float(home["latitude"]), float(home["longitude"])
        except Exception as exc:
            log.warning("Intraday NWP: home location not readable (%s), using the add-on location", exc)
            lat, lon = cfg.latitude, cfg.longitude
        nwp = IntradayNWP(cfg.timezone, lat, lon, lambda ts: solar_position(ts)[0])
        if influx is not None:
            try:
                nwp.backfill(influx, cfg.pv_actual_power, cfg.pv_curtailed, start=cfg.influx_history_start)
            except Exception:
                log.exception("Intraday NWP: learning from history failed, live learning continues")
    snapshot = {}
    accuracy = DailyAccuracy() if cfg.pv_enabled else None
    low = {}

    log.info("ha-ml-layer started. Poll interval: %ss | pv=%s thermal=%s influx=%s station=%s "
             "second provider=%s curtailment=%s reference=%s local weather=%s intraday nwp=%s | site %.3f/%.3f %s",
             cfg.poll_interval, cfg.pv_enabled, cfg.thermal_enabled, cfg.influx_enabled,
             station is not None, bool(cfg.pv_secondary_today), bool(cfg.pv_curtailed),
             bool(cfg.pv_reference_irradiance),
             "off" if weather is None else "+".join(weather.features), nwp is not None,
             cfg.latitude, cfg.longitude, cfg.timezone)

    next_cycle = time.monotonic()
    while True:
        if time.monotonic() >= next_cycle:
            next_cycle = time.monotonic() + cfg.poll_interval
            if thermal is not None:
                try:
                    thermal.update(ha)
                except Exception:
                    log.exception("Error in building_thermal cycle, retrying next interval.")

            if dayahead is not None:
                try:
                    pv_cycle(ha, cfg, dayahead, nowcast, slot_acc, log, influx, snapshot, station,
                             accuracy, low, weather, irr_corr, ref_plant, own_check, nwp)
                except Exception:
                    log.exception("Error in PV cycle, retrying next interval.")
        else:
            # between cycles: bring the sensors back right after an HA restart
            try:
                ha.ensure()
            except Exception:
                log.exception("Error while checking the published sensors")
        time.sleep(max(1.0, min(WATCH_INTERVAL_S, next_cycle - time.monotonic())))


if __name__ == "__main__":
    run()