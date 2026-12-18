"""Intraday PV forecast for the rest of today from a fresh weather model run (1.0.0, shadow mode).

Why: on fog and low-stratus days the day-ahead curve (Solcast + ML) stays far
too high (example 16.12.2026: actual 1.25 kWh, ML 5.1 kWh). Backtest
21.10.-17.12.2026 (41 days, rest of the day from 07 UTC, energy-weighted
error): ML 0.24 overall / 0.83 on dark days; Open-Meteo shortwave radiation +
low cloud cover with a non-linear calibration 0.19 / 0.36. A linear
calibration alone brings nothing; the gain comes from the non-linear part and
the low cloud cover.

What it does
    Every 30 min it fetches the Open-Meteo forecast (hourly shortwave_radiation
    = preceding-hour mean GHI, cloud_cover_low = instant value, both for the
    Home Assistant home location) and predicts the PV energy of the rest of
    today:
        kt   = forecast GHI rest of day / clear-sky GHI rest of day
        y    = f(kt) x g(low cloud)        (PV Wh per clear-sky Wh/m2)
        kWh  = y x clear-sky GHI rest of day / 1000
    f is an isotonic (monotone) fit, g a multiplier per low-cloud band
    (< 30 %, 30-70 %, >= 70 %). Both are fitted on samples "rest of the day
    from hour t0" (t0 = 07..13 UTC): at start from InfluxDB history (actual PV)
    plus the Open-Meteo historical forecast archive, then every evening from
    the day's own fetches. The non-linear model is used only while its
    leave-one-day-out error beats the linear one (one ratio), else linear.

Shadow mode
    The result is published only as sensor.pv_nwp_intraday_remaining_kwh
    (+ the rest-of-day curve as attribute) and written to InfluxDB
    (ml_layer_nwp). Nothing else uses it: the EMHASS curve and all other
    sensors are unchanged. Without internet the value turns unavailable after
    2 h (never an old value), the add-on continues as before.
"""
import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("intraday_nwp")

ENTITY = "sensor.pv_nwp_intraday_remaining_kwh"
STORE_PATH = Path(os.environ.get("NWP_STORE", "/data/nwp_intraday_v1.json"))

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"
VARIABLES = "shortwave_radiation,cloud_cover_low"
FETCH_INTERVAL_S = 1800
FETCH_RETRY_S = 300            # after a failed fetch
MAX_AGE_S = 7200               # older forecast -> unavailable (never publish an old value)
HTTP_TIMEOUT_S = 20

HISTORY_DAYS = 60
T0_HOURS_UTC = range(7, 14)    # sample starts "rest of the day from t0"
MIN_CS_REST_WH = 200.0         # samples with less clear-sky energy left are not learned
MIN_HOUR_BUCKETS = 10          # of 12 five-minute buckets per hour (history)
MIN_DAY_COVERAGE = 0.9         # share of daylight cycles with an actual value (live)
LOW_OUTPUT_MAX_S = 3600        # a day with >= 1 h low output (snow, fault) is not learned
MAX_SAMPLES = 3000
MIN_FIT_DAYS = 10
MIN_FIT_SAMPLES = 30
CLOUD_EDGES = (30.0, 70.0)
CLOUD_SHRINK = 5.0             # pseudo-samples pulling a cloud multiplier to 1
Y_MAX = 12.0                   # W per W/m2 ~ 1.8 x kWp; caps outliers in the fit


# --- small numeric helpers ------------------------------------------------------
def _isotonic_fit(xs, ys, ws):
    """Weighted pool-adjacent-violators. Returns (x_knots, y_knots) for interpolation."""
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    blocks = []  # [sum_w, sum_wy, sum_wx]
    for i in order:
        w = max(ws[i], 1e-9)
        blocks.append([w, w * ys[i], w * xs[i]])
        while len(blocks) > 1 and blocks[-2][1] / blocks[-2][0] > blocks[-1][1] / blocks[-1][0]:
            w2, wy2, wx2 = blocks.pop()
            blocks[-1][0] += w2
            blocks[-1][1] += wy2
            blocks[-1][2] += wx2
    return [b[2] / b[0] for b in blocks], [b[1] / b[0] for b in blocks]


def _interp(x, xk, yk):
    if not xk:
        return None
    if x <= xk[0]:
        return yk[0]
    if x >= xk[-1]:
        return yk[-1]
    lo, hi = 0, len(xk) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if xk[mid] <= x:
            lo = mid
        else:
            hi = mid
    if xk[hi] == xk[lo]:
        return yk[lo]
    return yk[lo] + (yk[hi] - yk[lo]) * (x - xk[lo]) / (xk[hi] - xk[lo])


def _weighted_median(values, weights):
    pairs = sorted(zip(values, weights))
    total = sum(w for _, w in pairs)
    if total <= 0:
        return None
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= total / 2:
            return v
    return pairs[-1][0]


def _cloud_band(cl):
    if cl is None:
        return 1
    return 0 if cl < CLOUD_EDGES[0] else (1 if cl < CLOUD_EDGES[1] else 2)


class Calibration:
    """y = f(kt) x g(cloud band), or the linear model y = ratio x kt."""

    def __init__(self):
        self.xk, self.yk, self.mult, self.ratio = [], [], [1.0, 1.0, 1.0], None

    def fit(self, samples):
        if not samples:
            return self
        ws = [s["cs"] for s in samples]
        kt = [s["kt"] for s in samples]
        y = [min(s["y"], Y_MAX) for s in samples]
        # linear: one ratio y/kt (energy-weighted, through the origin)
        num = sum(w * k * v for w, k, v in zip(ws, kt, y))
        den = sum(w * k * k for w, k in zip(ws, kt))
        self.ratio = num / den if den > 0 else None
        self.xk, self.yk = _isotonic_fit(kt, y, ws)
        mult = []
        for band in range(3):
            r, w = [], []
            for s, yi in zip(samples, y):
                f = _interp(s["kt"], self.xk, self.yk)
                if _cloud_band(s.get("cl")) == band and f and f > 1e-6:
                    r.append(yi / f)
                    w.append(s["cs"])
            med = _weighted_median(r, w) if r else None
            n = len(set(s["d"] for s in samples if _cloud_band(s.get("cl")) == band))
            mult.append(1.0 if med is None else (n * med + CLOUD_SHRINK) / (n + CLOUD_SHRINK))
        self.mult = mult
        return self

    def predict(self, kt, cl, linear=False):
        if linear or not self.xk:
            return None if self.ratio is None else max(self.ratio * kt, 0.0)
        f = _interp(kt, self.xk, self.yk)
        return max(f * self.mult[_cloud_band(cl)], 0.0)


def leave_one_day_out(samples):
    """Energy-weighted rest-of-day error (sum |pred - actual| / sum actual) of the
    non-linear and the linear model, each fitted without the day it predicts."""
    days = sorted(set(s["d"] for s in samples))
    err = {"iso": 0.0, "lin": 0.0}
    total = 0.0
    for d in days:
        train = [s for s in samples if s["d"] != d]
        test = [s for s in samples if s["d"] == d]
        if len(set(s["d"] for s in train)) < 3:
            continue
        cal = Calibration().fit(train)
        for s in test:
            act = s["y"] * s["cs"]
            total += act
            for key, lin in (("iso", False), ("lin", True)):
                p = cal.predict(s["kt"], s.get("cl"), linear=lin)
                err[key] += abs((p if p is not None else 0.0) * s["cs"] - act)
    if total <= 0:
        return None, None
    return err["iso"] / total, err["lin"] / total


# --- forecast parsing ---------------------------------------------------------
def parse_hourly(payload):
    """{interval_end_epoch: (ghi_w_m2, low_cloud_pct)} from an Open-Meteo response
    (timeformat=unixtime). shortwave_radiation at time T = mean over (T-1h, T]."""
    hourly = (payload or {}).get("hourly") or {}
    times = hourly.get("time") or []
    sw = hourly.get("shortwave_radiation") or []
    cl = hourly.get("cloud_cover_low") or []
    out = {}
    for i, t in enumerate(times):
        g = sw[i] if i < len(sw) else None
        if g is None:
            continue
        c = cl[i] if i < len(cl) else None
        out[int(t)] = (max(float(g), 0.0), None if c is None else float(c))
    return out


def rest_features(hours, t0, day_end, clear_sky):
    """(cs_rest_wh, sw_rest_wh, kt, cloud_low) of the intervals after t0 until day_end.
    hours: {end_epoch: (ghi, cl)}; clear_sky: callable(list of datetimes) -> list of GHI.
    The running interval counts with its remaining share."""
    ends = sorted(T for T in hours if T > t0 and T - 3600 < day_end)
    if not ends:
        return 0.0, 0.0, None, None
    mids = [datetime.fromtimestamp(T - 1800, timezone.utc) for T in ends]
    cs = clear_sky(mids)
    cs_sum = sw_sum = cl_w = cl_sum = 0.0
    for T, c in zip(ends, cs):
        share = min(1.0, (T - t0) / 3600.0, (day_end - (T - 3600)) / 3600.0)
        if share <= 0 or c is None or c <= 0:
            continue
        g, cl = hours[T]
        cs_sum += c * share
        sw_sum += g * share
        if cl is not None:
            cl_sum += cl * c * share
            cl_w += c * share
    kt = sw_sum / cs_sum if cs_sum > 0 else None
    return cs_sum, sw_sum, kt, (cl_sum / cl_w if cl_w > 0 else None)


# --- main class ---------------------------------------------------------------
class IntradayNWP:
    def __init__(self, tz_name, latitude, longitude, clear_sky, session=None, store=STORE_PATH):
        self.tz = ZoneInfo(tz_name)
        self.lat, self.lon = round(float(latitude), 4), round(float(longitude), 4)
        self._clear_sky = clear_sky         # callable(list[datetime]) -> list of clear-sky GHI
        self._cs_cache = {}
        self.http = session or requests
        self.store = Path(store)
        self.samples = []
        self.history_key = None
        self.hours, self.fetched_at, self.next_fetch = {}, None, 0.0
        self.fetch_error = None
        self.cal, self.model, self.err_iso, self.err_lin = Calibration(), "none", None, None
        self.day = None                     # live accumulation of the running day
        self._load()
        self._refit()

    def clear_sky(self, ts):
        """Clear-sky GHI with a cache (pvlib is slow per call; misses are computed in one batch)."""
        miss = sorted({int(t.timestamp()) for t in ts} - self._cs_cache.keys())
        if miss:
            vals = self._clear_sky([datetime.fromtimestamp(k, timezone.utc) for k in miss])
            self._cs_cache.update(zip(miss, (float(v) for v in vals)))
            if len(self._cs_cache) > 20000:
                keep = sorted(self._cs_cache)[-5000:]
                self._cs_cache = {k: self._cs_cache[k] for k in keep}
        return [self._cs_cache[int(t.timestamp())] for t in ts]

    # --- persistence ---
    def _load(self):
        try:
            data = json.loads(self.store.read_text())
            self.samples = data.get("samples", [])
            self.history_key = data.get("history_key")
            self.day = data.get("day")
        except (OSError, ValueError):
            pass

    def save(self):
        try:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.store.with_suffix(".tmp")
            tmp.write_text(json.dumps({"samples": self.samples[-MAX_SAMPLES:], "history_key": self.history_key,
                                       "day": self.day}))
            tmp.replace(self.store)
        except OSError as exc:
            log.warning("Could not save %s: %s", self.store, exc)

    def _refit(self):
        days = len(set(s["d"] for s in self.samples))
        if len(self.samples) < MIN_FIT_SAMPLES or days < MIN_FIT_DAYS:
            self.cal, self.model, self.err_iso, self.err_lin = Calibration().fit(self.samples), \
                ("linear" if self.samples else "none"), None, None
            return
        self.cal = Calibration().fit(self.samples)
        self.err_iso, self.err_lin = leave_one_day_out(self.samples)
        use_iso = self.err_iso is not None and self.err_lin is not None and self.err_iso < self.err_lin
        self.model = "isotonic+low cloud" if use_iso else "linear"
        log.info("Intraday NWP calibration: %d samples / %d days, leave-one-day-out error %s (non-linear) vs "
                 "%s (linear) -> %s", len(self.samples), days,
                 "-" if self.err_iso is None else f"{100 * self.err_iso:.1f} %",
                 "-" if self.err_lin is None else f"{100 * self.err_lin:.1f} %", self.model)

    # --- day helpers ---
    def _day_bounds(self, date):
        start = datetime(date.year, date.month, date.day, tzinfo=self.tz)
        return int(start.timestamp()), int((start + timedelta(days=1)).timestamp())

    # --- Open-Meteo ---
    def _get(self, url, params):
        r = self.http.get(url, params=params, timeout=HTTP_TIMEOUT_S)
        r.raise_for_status()
        return r.json()

    def fetch(self, now):
        params = {"latitude": self.lat, "longitude": self.lon, "hourly": VARIABLES, "forecast_days": 2,
                  "past_days": 1, "timezone": "GMT", "timeformat": "unixtime"}
        try:
            hours = parse_hourly(self._get(FORECAST_URL, params))
            if not hours:
                raise ValueError("no hourly values")
            self.hours, self.fetched_at, self.fetch_error = hours, now, None
            self.next_fetch = now.timestamp() + FETCH_INTERVAL_S
            return True
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            if self.fetch_error is None:
                log.warning("Open-Meteo fetch failed (%s: %s) - retrying every %d min, shadow value turns "
                            "unavailable after %d h", type(exc).__name__, exc, FETCH_RETRY_S // 60,
                            MAX_AGE_S // 3600)
            self.fetch_error = f"{type(exc).__name__}: {exc}"[:200]
            self.next_fetch = now.timestamp() + FETCH_RETRY_S
            return False

    # --- learning from history (once) ---
    def backfill(self, influx, actual_entity, curtailed_entity=None, start=None, now=None):
        from history import _buckets
        key = f"{actual_entity}|{self.lat}|{self.lon}|v1"
        if self.history_key == key:
            return
        now = now or datetime.now(timezone.utc)
        end_day = now.astimezone(self.tz).date()                      # today is not complete -> excluded
        first_day = end_day - timedelta(days=HISTORY_DAYS)
        if start is not None:
            first_day = max(first_day, start.astimezone(self.tz).date())
        t_start, _ = self._day_bounds(first_day)
        t_end, _ = self._day_bounds(end_day)
        s_dt, e_dt = datetime.fromtimestamp(t_start, timezone.utc), datetime.fromtimestamp(t_end, timezone.utc)
        actual = _buckets(influx, actual_entity, s_dt, e_dt, max_carry=900)
        curt = _buckets(influx, curtailed_entity, s_dt, e_dt) if curtailed_entity else {}
        low_days = set()
        series = influx.query(f"SELECT count(low_output) FROM ml_layer_pv WHERE low_output = true AND "
                              f"time >= {t_start}s AND time < {t_end}s GROUP BY time(5m) fill(none)")
        low_counts = {}
        for s in series or []:
            for row in s.get("values", []):
                if row[1]:
                    d = datetime.fromtimestamp(int(row[0]), timezone.utc).astimezone(self.tz).date()
                    low_counts[d] = low_counts.get(d, 0) + 300
        low_days = {d for d, sec in low_counts.items() if sec >= LOW_OUTPUT_MAX_S}
        try:
            payload = self._get(ARCHIVE_URL, {"latitude": self.lat, "longitude": self.lon, "hourly": VARIABLES,
                                              "start_date": first_day.isoformat(),
                                              "end_date": (end_day - timedelta(days=1)).isoformat(),
                                              "timezone": "GMT", "timeformat": "unixtime"})
        except (requests.RequestException, ValueError) as exc:
            log.warning("Intraday NWP: Open-Meteo archive not reachable (%s) - learning only from live days", exc)
            return
        hours = parse_hourly(payload)
        self.clear_sky([datetime.fromtimestamp(T - 1800, timezone.utc) for T in range(t_start + 3600, t_end + 1, 3600)])
        samples, stats = [], {"days": 0, "low_output": 0, "curtailed": 0, "gaps": 0}
        d = first_day
        while d < end_day:
            day_start, day_end = self._day_bounds(d)
            d_iso = d.isoformat()
            if d in low_days:
                stats["low_output"] += 1
                d += timedelta(days=1)
                continue
            # hourly actual energy (Wh) per interval end
            act_h, bad = {}, False
            for T in range(day_start + 3600, day_end + 1, 3600):
                vals = [actual.get(t) for t in range(T - 3600, T, 300)]
                n = sum(1 for v in vals if v is not None)
                if any((curt.get(t) or 0) > 0 for t in range(T - 3600, T, 300)):
                    act_h[T] = None
                    continue
                act_h[T] = sum(v for v in vals if v is not None) / n if n >= MIN_HOUR_BUCKETS else None
            day_new = 0
            for h in T0_HOURS_UTC:
                t0 = int(datetime(d.year, d.month, d.day, h, tzinfo=timezone.utc).timestamp())
                if not day_start <= t0 < day_end:
                    continue
                cs, sw, kt, cl = rest_features(hours, t0, day_end, self.clear_sky)
                if kt is None or cs < MIN_CS_REST_WH:
                    continue
                ends = [T for T in act_h if T > t0]
                vals = [act_h[T] for T in ends]
                # every interval with sun must be known (night intervals may miss)
                cs_ends = self.clear_sky([datetime.fromtimestamp(T - 1800, timezone.utc) for T in ends])
                if any(v is None and c > 20 for v, c in zip(vals, cs_ends)):
                    stats["gaps"] += 1
                    continue
                act_wh = sum(v for v in vals if v is not None)
                samples.append({"d": d_iso, "t0": t0, "cs": round(cs, 1), "kt": round(kt, 4),
                                "cl": None if cl is None else round(cl, 1), "y": round(act_wh / cs, 4)})
                day_new += 1
            if day_new:
                stats["days"] += 1
            d += timedelta(days=1)
        live = [s for s in self.samples if s.get("live")]
        hist_days = {s["d"] for s in samples}
        self.samples = samples + [s for s in live if s["d"] not in hist_days]
        self.history_key = key
        log.info("Intraday NWP: learned %d samples from %d days of history (%s .. %s); skipped days: low output %d; "
                 "skipped samples: gaps %d", len(samples), stats["days"], first_day, end_day - timedelta(days=1),
                 stats["low_output"], stats["gaps"])
        self._refit()
        self.save()

    # --- live ---
    def _day_state(self, now):
        date = now.astimezone(self.tz).date().isoformat()
        if self.day is None or self.day.get("date") != date:
            self._finish_day()
            self.day = {"date": date, "wh": 0.0, "sun_cycles": 0, "seen_cycles": 0, "low_s": 0.0, "curt_s": 0.0,
                        "snaps": [], "last": None}
        return self.day

    def _finish_day(self):
        """Turn yesterday's fetch snapshots into samples (rest of the day from each snapshot)."""
        day = self.day
        if not day or not day.get("snaps"):
            return
        ok = (day["sun_cycles"] > 0 and day["seen_cycles"] / day["sun_cycles"] >= MIN_DAY_COVERAGE
              and day["low_s"] < LOW_OUTPUT_MAX_S)
        if not ok:
            log.info("Intraday NWP: %s not learned (coverage %d/%d cycles, low output %.0f min)", day["date"],
                     day["seen_cycles"], day["sun_cycles"], day["low_s"] / 60)
            return
        added = 0
        for snap in day["snaps"]:
            if snap["curt"] or snap["cs"] < MIN_CS_REST_WH or snap["kt"] is None:
                continue
            rest_wh = max(day["wh"] - snap["wh"], 0.0)
            self.samples.append({"d": day["date"], "t0": snap["t0"], "cs": snap["cs"], "kt": snap["kt"],
                                 "cl": snap["cl"], "y": round(rest_wh / snap["cs"], 4), "live": True})
            added += 1
        if added:
            self.samples = self.samples[-MAX_SAMPLES:]
            log.info("Intraday NWP: %d samples learned from %s (%.2f kWh)", added, day["date"], day["wh"] / 1000)
            self._refit()

    def cycle(self, now, actual_w, elevation, curtailed, low_output, poll_s):
        """Accumulate the actual PV of today, fetch when due. Returns the prediction dict or None."""
        day = self._day_state(now)
        if elevation > 0:
            day["sun_cycles"] += 1
            if actual_w is not None:
                day["seen_cycles"] += 1
                day["wh"] += actual_w * poll_s / 3600.0
            if low_output:
                day["low_s"] += poll_s
            if curtailed:
                day["curt_s"] += poll_s
        if now.timestamp() >= self.next_fetch:
            if self.fetch(now) and elevation > 0:
                pred = self.predict(now)
                if pred is not None and pred["cs_rest_wh"] >= MIN_CS_REST_WH:
                    day["snaps"].append({"t0": int(now.timestamp()), "wh": round(day["wh"], 1),
                                         "cs": round(pred["cs_rest_wh"], 1), "kt": pred["kt"], "cl": pred["cl"],
                                         "curt": bool(curtailed)})
        if curtailed:
            for snap in day["snaps"]:           # capped actual lies in the rest of every earlier snapshot
                snap["curt"] = True
        self.save()
        return self.predict(now)

    def predict(self, now):
        if self.fetched_at is None or (now - self.fetched_at).total_seconds() > MAX_AGE_S:
            return None
        _, day_end = self._day_bounds(now.astimezone(self.tz).date())
        t0 = int(now.timestamp())
        cs, sw, kt, cl = rest_features(self.hours, t0, day_end, self.clear_sky)
        if kt is None:
            return {"kwh": 0.0, "cs_rest_wh": cs, "sw_rest_wh": sw, "kt": None, "cl": None, "curve": [],
                    "model": self.model}
        y = self.cal.predict(kt, cl, linear=self.model != "isotonic+low cloud")
        if y is None:                        # nothing learned yet
            return {"kwh": None, "cs_rest_wh": cs, "sw_rest_wh": sw, "kt": round(kt, 4),
                    "cl": None if cl is None else round(cl, 1), "curve": [], "model": "none"}
        kwh = y * cs / 1000.0
        # curve: 30-min slots of the rest of today, shaped like the forecast GHI
        slot0 = t0 // 1800 * 1800
        slots = list(range(slot0, day_end, 1800))
        ghi_slot = [self.hours.get((s // 3600 + 1) * 3600, (0.0, None))[0] for s in slots]
        energy_shape = sum(g * min(1.0, max((s + 1800 - t0) / 1800.0, 0.0)) * 0.5 for s, g in zip(slots, ghi_slot))
        scale = kwh * 1000.0 / energy_shape if energy_shape > 0 else 0.0
        curve = [{"date": datetime.fromtimestamp(s, timezone.utc).isoformat(), "p_pv_forecast": round(g * scale, 1)}
                 for s, g in zip(slots, ghi_slot)]
        return {"kwh": kwh, "cs_rest_wh": cs, "sw_rest_wh": sw, "kt": round(kt, 4),
                "cl": None if cl is None else round(cl, 1), "curve": curve, "model": self.model}

    def publish(self, ha, now, pred, ml_remaining_kwh=None):
        age = None if self.fetched_at is None else round((now - self.fetched_at).total_seconds())
        attrs = {
            "unit_of_measurement": "kWh", "device_class": "energy",
            "friendly_name": "PV Forecast Today Remaining (Open-Meteo intraday, shadow)",
            "source": "open-meteo" if pred is not None else "none",
            "model": pred["model"] if pred else self.model,
            "fetched_at": self.fetched_at.isoformat() if self.fetched_at else None,
            "age_s": age,
            "fetch_error": self.fetch_error,
            "kt_forecast": pred["kt"] if pred else None,
            "cloud_low_pct": pred["cl"] if pred else None,
            "clear_sky_rest_wh_m2": None if not pred else round(pred["cs_rest_wh"], 1),
            "forecast_ghi_rest_wh_m2": None if not pred else round(pred["sw_rest_wh"], 1),
            "ml_remaining_kwh": None if ml_remaining_kwh is None else round(ml_remaining_kwh, 2),
            "samples": len(self.samples),
            "days": len(set(s["d"] for s in self.samples)),
            "error_nonlinear_pct": None if self.err_iso is None else round(100 * self.err_iso, 1),
            "error_linear_pct": None if self.err_lin is None else round(100 * self.err_lin, 1),
            "curve": pred["curve"] if pred else [],
            "location": f"{self.lat}/{self.lon}",
            "note": "shadow mode - not used by EMHASS",
        }
        if pred is None or pred["kwh"] is None:
            state = "unavailable"
        else:
            state = round(pred["kwh"], 2)
        ha.set_state(ENTITY, state, attributes=attrs)
        return state

    @staticmethod
    def influx_fields(pred, ml_remaining_kwh, age_s):
        if pred is None:
            return None
        return {"remaining_kwh": None if pred["kwh"] is None else round(pred["kwh"], 3),
                "ml_remaining_kwh": None if ml_remaining_kwh is None else round(ml_remaining_kwh, 3),
                "kt_forecast": pred["kt"], "cloud_low_pct": pred["cl"],
                "clear_sky_rest_wh_m2": round(pred["cs_rest_wh"], 1), "age_s": age_s, "model": pred["model"]}
