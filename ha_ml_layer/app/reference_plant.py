"""Plant model on the reference irradiance + plausibility check of the own sensor (0.10.3).

Online, the irradiance of a nearby reference station (e.g. GeoSphere
Gumpoldskirchen, a real pyranometer) describes what the PV plant can deliver
better than a lux-based hobby sensor. Replay 29.10.-13.12.2026 (10-min means,
walk-forward, curtailed and snow days excluded): error of the potential PV
power summed over the day 10.6 % with the reference vs 16.4 % with the own
station model, in December 38 % vs 53 % per slot.

ReferencePlantModel
    potential PV power = learned ratio (W per W/m2) x reference irradiance;
    one ratio per cell sun elevation (5 deg) x sun azimuth (20 deg) x
    clearness (reference / clear-sky GHI: < 0.3 / < 0.6 / above), EMA, cells
    with too few samples use the overall ratio. Learns only from samples that
    are neither curtailed nor low output. Used while the reference value is
    fresh; otherwise the own station model takes over (offline, blackout).

OwnSensorCheck
    typical ratio own sensor / reference per sun elevation x azimuth. A sample
    below half of the typical ratio is "low" (snow, frost, dirt on the own
    sensor): the own sensor is not learned from in that cycle (station model,
    typical cloudiness, irradiance correction, local weather, nowcast).
    Low for >= 2 h -> "blocked" (published as an attribute). Replay
    19.10.-13.12.2026: only the snow start 26.11. was flagged.
"""
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("reference_plant")

PLANT_PATH = Path("/data/pv_reference_plant_v1.json")
CHECK_PATH = Path("/data/own_sensor_check_v1.json")

ELEV_STEP = 5.0
AZ_STEP = 20.0
KT_EDGES = (0.3, 0.6)
CELL_ALPHA = 0.15
GLOBAL_ALPHA = 0.02
CELL_MIN = 3
MIN_LEARN_ELEVATION = 5.0
MIN_LEARN_W_M2 = 20.0
READY_SAMPLES = 30
MAX_REFERENCE_AGE_S = 3600        # GeoSphere: 10-min values, measurement time ("updated") ~10-25 min old in HA
HISTORY_DAYS = 60

CHECK_ALPHA = 0.1
CHECK_MIN = 6
CHECK_MIN_ELEVATION = 8.0
CHECK_MIN_REFERENCE = 50.0
CHECK_LOW_RATIO = 0.5
CHECK_BLOCKED_S = 7200

# plausibility cap for any potential power: never above 1.1 x peak, never above
# CAP_W_PER_W_M2 x irradiance (+ offset). Data 21.10.-13.12.2026: actual PV above
# 35 W per W/m2 of the lux sensor in 0.8 % of the daylight samples, above 30 W
# per W/m2 of the reference in 0.5 %.
CAP_OWN_W_PER_W_M2 = 35.0
CAP_REF_W_PER_W_M2 = 30.0
CAP_OFFSET_W = 50.0


def cap_potential(value, irradiance, peak_w, w_per_w_m2):
    if value is None:
        return None
    caps = [max(irradiance, 0.0) * w_per_w_m2 + CAP_OFFSET_W]
    if peak_w:
        caps.append(1.1 * peak_w)
    return max(0.0, min([value] + caps))


def _cell(elevation, azimuth, kt=None):
    k = f"{int(elevation // ELEV_STEP)},{int(azimuth // AZ_STEP)}"
    if kt is None:
        return k
    return k + "," + str(sum(kt >= e for e in KT_EDGES))


def _save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def _load(path):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            log.exception("Could not read %s, starting fresh", path)
    return {}


class ReferencePlantModel:
    def __init__(self, path=PLANT_PATH, peak_w=None):
        self.path = path
        self.peak_w = peak_w
        s = _load(path)
        self.cells = s.get("cells", {})          # key -> [ratio, n]
        self.ratio = s.get("ratio")
        self.n = s.get("n", 0)
        self.history_key = s.get("history_key")

    def save(self):
        _save(self.path, {"cells": self.cells, "ratio": self.ratio, "n": self.n, "history_key": self.history_key})

    @property
    def ready(self):
        return self.ratio is not None and self.n >= READY_SAMPLES

    def potential(self, reference, clear_sky_ghi, elevation, azimuth):
        if reference is None or elevation is None or not self.ready:
            return None
        if elevation <= 0:
            return 0.0
        c = self.cells.get(_cell(elevation, azimuth, reference / max(clear_sky_ghi, 1.0)))
        ratio = c[0] if c is not None and c[1] >= CELL_MIN else self.ratio
        return cap_potential(ratio * reference, reference, self.peak_w, CAP_REF_W_PER_W_M2)

    def learn(self, reference, clear_sky_ghi, elevation, azimuth, actual):
        if reference is None or actual is None or elevation is None:
            return
        if elevation < MIN_LEARN_ELEVATION or reference < MIN_LEARN_W_M2:
            return
        r = actual / reference
        self.ratio = r if self.ratio is None else (1 - GLOBAL_ALPHA) * self.ratio + GLOBAL_ALPHA * r
        self.n += 1
        key = _cell(elevation, azimuth, reference / max(clear_sky_ghi, 1.0))
        c = self.cells.get(key)
        if c is None:
            self.cells[key] = [r, 1]
        else:
            c[0] = (1 - CELL_ALPHA) * c[0] + CELL_ALPHA * r
            c[1] += 1

    def attributes(self):
        return {"ready": self.ready, "w_per_w_m2": None if self.ratio is None else round(self.ratio, 3),
                "samples": self.n, "cells": sum(1 for c in self.cells.values() if c[1] >= CELL_MIN)}


class OwnSensorCheck:
    def __init__(self, path=CHECK_PATH):
        self.path = path
        s = _load(path)
        self.cells = s.get("cells", {})          # key -> [ratio own/reference, n]
        self.low_since = s.get("low_since")      # epoch s
        self.history_key = s.get("history_key")
        self.low = False

    def save(self):
        _save(self.path, {"cells": self.cells, "low_since": self.low_since, "history_key": self.history_key})

    def update(self, ts, own, reference, elevation, azimuth):
        """One sample; returns True while the own sensor reads far too low."""
        self.low = False
        if own is None or reference is None or elevation is None or azimuth is None \
                or elevation < CHECK_MIN_ELEVATION or reference < CHECK_MIN_REFERENCE:
            # no judgement possible: keep the episode open, but do not extend it
            return False
        key = _cell(elevation, azimuth)
        q = max(own, 0.0) / reference
        c = self.cells.get(key)
        self.low = c is not None and c[1] >= CHECK_MIN and q < CHECK_LOW_RATIO * c[0]
        t = ts.timestamp()
        if self.low:
            if self.low_since is None:
                self.low_since = t
        else:
            self.low_since = None
            if c is None:
                self.cells[key] = [q, 1]
            else:
                c[0] = (1 - CHECK_ALPHA) * c[0] + CHECK_ALPHA * q
                c[1] += 1
        return self.low

    def blocked(self, ts):
        return self.low_since is not None and ts.timestamp() - self.low_since >= CHECK_BLOCKED_S


def backfill(influx, ref_plant, check, actual_entity, own_entity, reference_entity, curtailed_entity,
             station=None, tz_name="UTC", now=None):
    """Learn from InfluxDB history once (read-only). Order like live: check the
    own sensor, predict, judge low output, learn. With a fresh station model
    (new file version) it is rebuilt in the same pass from the own sensor:
    W per W/m2, plant model and typical cloudiness, without samples where the
    own sensor read far too low, curtailed or low-output samples."""
    from history import _buckets
    from pv_model import is_low_output, solar_position
    from ecowitt_model import csi, local_hour, plant_features
    key = f"{actual_entity}|{own_entity}|{reference_entity}|v1"
    rebuild_station = station is not None and station.fresh and own_entity
    if ref_plant.history_key == key and (check is None or check.history_key == key) and not rebuild_station:
        return
    end = now or datetime.now(timezone.utc)
    start = (end - timedelta(days=HISTORY_DAYS)).replace(minute=0, second=0, microsecond=0)
    actual = _buckets(influx, actual_entity, start, end, max_carry=900)
    ref = _buckets(influx, reference_entity, start, end, max_carry=1800)
    own = _buckets(influx, own_entity, start, end, max_carry=1800) if own_entity else {}
    curt = _buckets(influx, curtailed_entity, start, end) if curtailed_entity else {}
    epochs = sorted(set(actual) & set(ref))
    ref_plant.cells, ref_plant.ratio, ref_plant.n = {}, None, 0
    if check is not None:
        check.cells, check.low_since = {}, None
    stats = {"learned": 0, "curtailed": 0, "low_output": 0, "own_low": 0, "station_learned": 0}
    if epochs:
        ghi, elev, azi = solar_position([datetime.fromtimestamp(t + 150, timezone.utc) for t in epochs])
        for t, g, e, a in zip(epochs, ghi, elev, azi):
            if e < MIN_LEARN_ELEVATION:
                continue
            ts = datetime.fromtimestamp(t, timezone.utc)
            own_low = check is not None and check.update(ts, own.get(t), ref[t], e, a)
            if own_low:
                stats["own_low"] += 1
            o = own.get(t)
            if rebuild_station and not own_low and o is not None and o >= 0:
                station.update_csi(local_hour(ts, tz_name), csi(o, g))
            if (curt.get(t) or 0) > 0:
                stats["curtailed"] += 1
                continue
            pot = ref_plant.potential(ref[t], g, e, a)
            if is_low_output(actual[t], pot):
                stats["low_output"] += 1
                continue
            ref_plant.learn(ref[t], g, e, a, actual[t])
            stats["learned"] += 1
            if rebuild_station and not own_low and o is not None and o >= 0:
                station.learn(plant_features(o, g, e, a, ts), actual[t])
                stats["station_learned"] += 1
    ref_plant.history_key = key
    ref_plant.save()
    if check is not None:
        check.history_key = key
        check.low_since = None
        check.save()
    if rebuild_station:
        station.fresh = False
        station.save()
        log.info("Station model rebuilt from InfluxDB: %.3f W per W/m2 (n=%d), plant model active=%s",
                 station.ratio or 0.0, station.n_ratio, station.plant.active)
    log.info("Reference plant model: %s from InfluxDB (%d days), %s", stats, HISTORY_DAYS, ref_plant.attributes())
