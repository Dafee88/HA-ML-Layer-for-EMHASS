"""Daily check of the forecast error (sensor.pv_ml_forecast_accuracy).

Every evening at the snapshot hour (default 20:00, before the EMHASS
day-ahead run) the add-on notes tomorrow's forecast in kWh -- ML and raw
Solcast, i.e. what EMHASS plans with. After midnight the day is closed with
the measured PV energy (sum of the readings of every cycle) and both errors
are published. Days with too few readings are not scored.
"""
import json
import logging
import os
from datetime import date
from pathlib import Path

log = logging.getLogger("accuracy")

STATE_PATH = Path("/data/pv_accuracy_v1.json")
ENTITY = "sensor.pv_ml_forecast_accuracy"
KEEP_DAYS = 30
WINDOW_DAYS = 7
MIN_COVERAGE = 0.9        # share of the day that must be covered by readings
CALIB_DAYS = 14           # scored days used for the local model's calibration
CALIB_MIN_DAYS = 5
CALIB_CLIP = (0.5, 2.0)
LOW_OUTPUT_MAX_H = 1.0    # fallback (days without potential energy): low output for at least this long ...
EXCLUDE_VS_FORECAST = 0.5  # ... and actual below half the ML forecast -> not scored
EXCLUDE_VS_POTENTIAL = 0.3  # actual below 30 % of the station's potential energy -> snow/fault day, not scored
EXCLUDE_NEAR_ZERO = 0.2    # without potential: actual below 20 % of the forecast -> not scored
MIN_DAY_KWH = 0.5


class DailyAccuracy:
    def __init__(self, path=STATE_PATH):
        self.path = path
        self.forecasts = {}       # "YYYY-MM-DD" -> {"ml_kwh", "solcast_kwh", "source"}
        self.day = None           # running day "YYYY-MM-DD"
        self.energy_wh = 0.0
        self.covered_s = 0.0
        self.curtailed_s = 0.0
        self.low_output_s = 0.0
        self.potential_wh = 0.0
        self.potential_s = 0.0
        self.last_ts = None
        self.history = []         # list of scored days (dicts), newest last
        if path.exists():
            try:
                s = json.loads(path.read_text())
                self.forecasts = s.get("forecasts", {})
                self.day = s.get("day")
                self.energy_wh = s.get("energy_wh", 0.0)
                self.covered_s = s.get("covered_s", 0.0)
                self.curtailed_s = s.get("curtailed_s", 0.0)
                self.low_output_s = s.get("low_output_s", 0.0)
                self.potential_wh = s.get("potential_wh", 0.0)
                self.potential_s = s.get("potential_s", 0.0)
                self.history = s.get("history", [])
            except Exception:
                log.exception("Could not load %s, starting fresh", path)

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "forecasts": self.forecasts, "day": self.day, "energy_wh": self.energy_wh,
            "covered_s": self.covered_s, "curtailed_s": self.curtailed_s,
            "low_output_s": self.low_output_s, "potential_wh": self.potential_wh,
            "potential_s": self.potential_s, "history": self.history}))
        os.replace(tmp, self.path)

    def note_forecast(self, day, ml_kwh, solcast_kwh, source):
        """Tomorrow's forecast as known in the evening (first call per day wins)."""
        key = day.isoformat()
        if ml_kwh is not None and "ml_kwh" not in self.forecasts.get(key, {}):
            self.forecasts.setdefault(key, {}).update({
                "ml_kwh": round(ml_kwh, 3),
                "solcast_kwh": None if solcast_kwh is None else round(solcast_kwh, 3),
                "source": source})

    def note_local(self, day, local_kwh, local_raw_kwh):
        """Tomorrow's forecast of the local station model alone (no internet data):
        calibrated (published) and raw (basis of the calibration)."""
        key = day.isoformat()
        if local_kwh is not None and "local_kwh" not in self.forecasts.get(key, {}):
            self.forecasts.setdefault(key, {}).update({
                "local_kwh": round(local_kwh, 3), "local_raw_kwh": round(local_raw_kwh, 3)})

    @staticmethod
    def excluded(r):
        """Snow on the panels / fault day: the measured energy says nothing about the
        forecast. Decided on the day's energy, not on hours of low output: in the snow
        of 26.11.-7.12.2026 the low-output hours missed dull snow days (26.11. 0 kWh
        scored) and hit a good day (11.12. 1.2 h at low sun, ML error 3.8 % excluded)."""
        a = r.get("actual_kwh") or 0.0
        pot = r.get("potential_kwh")
        if pot is not None and pot >= MIN_DAY_KWH:
            return a < EXCLUDE_VS_POTENTIAL * pot
        ref = r.get("ml_kwh") or r.get("solcast_kwh") or 0.0
        if ref >= MIN_DAY_KWH and a < EXCLUDE_NEAR_ZERO * ref:
            return True
        return (r.get("low_output_h") or 0.0) >= LOW_OUTPUT_MAX_H and a < EXCLUDE_VS_FORECAST * ref

    def scored(self):
        """Days that count for errors and calibration (snow/fault days excluded)."""
        return [r for r in self.history if not self.excluded(r)]

    def local_calibration(self):
        """Median of the daily ratios actual / raw local forecast over the last scored
        days (1.0 until CALIB_MIN_DAYS days are scored). The median, not the energy
        ratio: one fog day with a 7x too high raw forecast (25.11.2026: 14.3 vs 2.0 kWh)
        dominated the sum for two weeks. Learned from the raw forecast, so applying it
        does not feed back into itself."""
        ratios = sorted(r["actual_kwh"] / r["local_raw_kwh"] for r in self.scored()[-CALIB_DAYS:]
                        if (r.get("local_raw_kwh") or 0.0) >= MIN_DAY_KWH)
        if len(ratios) < CALIB_MIN_DAYS:
            return 1.0
        n = len(ratios)
        med = ratios[n // 2] if n % 2 else (ratios[n // 2 - 1] + ratios[n // 2]) / 2.0
        return round(min(max(med, CALIB_CLIP[0]), CALIB_CLIP[1]), 3)

    def add(self, now, local_day, actual_w, max_gap_s, curtailed=False, low_output=False, potential_w=None):
        """One cycle. Integrates the actual power; closes the previous day at midnight."""
        key = local_day.isoformat()
        if self.day != key:
            if self.day is not None:
                self._close()
            self.day, self.energy_wh, self.covered_s = key, 0.0, 0.0
            self.curtailed_s = self.low_output_s = 0.0
            self.potential_wh = self.potential_s = 0.0
            self.last_ts = None
        if self.last_ts is not None and actual_w is not None:
            dt = (now - self.last_ts).total_seconds()
            if 0 < dt <= max_gap_s:
                self.energy_wh += actual_w * dt / 3600.0
                self.covered_s += dt
                if curtailed:
                    self.curtailed_s += dt
                if low_output:
                    self.low_output_s += dt
                if potential_w is not None:
                    self.potential_wh += potential_w * dt / 3600.0
                    self.potential_s += dt
        self.last_ts = now if actual_w is not None else None

    def _close(self):
        fc = self.forecasts.pop(self.day, None)
        coverage = self.covered_s / 86400.0
        if not fc or coverage < MIN_COVERAGE:
            log.info("Accuracy: %s not scored (forecast noted: %s, coverage %.0f %%)",
                     self.day, fc is not None, coverage * 100)
            return
        actual = self.energy_wh / 1000.0
        rec = {"date": self.day, "actual_kwh": round(actual, 2),
               "ml_kwh": None if fc.get("ml_kwh") is None else round(fc["ml_kwh"], 2),
               "solcast_kwh": None if fc.get("solcast_kwh") is None else round(fc["solcast_kwh"], 2),
               "local_kwh": None if fc.get("local_kwh") is None else round(fc["local_kwh"], 2),
               "local_raw_kwh": None if fc.get("local_raw_kwh") is None else round(fc["local_raw_kwh"], 2),
               "ml_source": fc.get("source"),
               "curtailed_h": round(self.curtailed_s / 3600.0, 1),
               "low_output_h": round(self.low_output_s / 3600.0, 1),
               # the station's potential energy (only if it was known for most of the daylight)
               "potential_kwh": round(self.potential_wh / 1000.0, 2) if self.potential_s >= 4 * 3600 else None}
        rec["ml_error_kwh"] = None if rec["ml_kwh"] is None else round(rec["ml_kwh"] - actual, 2)
        rec["local_error_kwh"] = None if rec["local_kwh"] is None else round(rec["local_kwh"] - actual, 2)
        rec["solcast_error_kwh"] = None if rec["solcast_kwh"] is None else round(rec["solcast_kwh"] - actual, 2)
        self.history = (self.history + [rec])[-KEEP_DAYS:]
        log.info("Accuracy: %s actual %.2f kWh | ML %s kWh (%s) | Solcast %s kWh (%s) | local %s kWh (%s) | curtailed %.1f h",
                 self.day, actual, rec["ml_kwh"], rec["ml_error_kwh"], rec["solcast_kwh"],
                 rec["solcast_error_kwh"], rec["local_kwh"], rec["local_error_kwh"], rec["curtailed_h"])
        # forecasts for days that can no longer be scored
        today = date.fromisoformat(self.day)
        self.forecasts = {k: v for k, v in self.forecasts.items() if date.fromisoformat(k) > today}

    def publish_value(self, error_key):
        """Energy-weighted error in % of one forecast over the last WINDOW_DAYS scored days."""
        p = [(r[error_key], r["actual_kwh"]) for r in self.scored()[-WINDOW_DAYS:] if r.get(error_key) is not None]
        total = sum(a for _, a in p)
        return None if not p or total <= 0.5 else round(100.0 * sum(abs(e) for e, _ in p) / total, 1)

    @staticmethod
    def _pct(err, actual):
        return None if err is None or actual <= 0.5 else round(100.0 * err / actual, 1)

    def publish(self, ha):
        """State = energy-weighted ML error of the last WINDOW_DAYS scored days:
        sum(|forecast - actual|) / sum(actual) in %. A single bad dull day does not
        dominate it (unlike a mean of daily percentages)."""
        last = self.history[-1] if self.history else None
        win = self.scored()[-WINDOW_DAYS:]
        excluded = [r["date"] for r in self.history[-KEEP_DAYS:] if self.excluded(r)]

        def pairs(key):
            return [(r[key], r["actual_kwh"]) for r in win if r.get(key) is not None]

        def mean_abs(key):
            vals = [abs(e) for e, _ in pairs(key)]
            return round(sum(vals) / len(vals), 2) if vals else None

        def bias(key):
            vals = [e for e, _ in pairs(key)]
            return round(sum(vals) / len(vals), 2) if vals else None

        def weighted_pct(key):
            p = pairs(key)
            total = sum(a for _, a in p)
            return None if not p or total <= 0.5 else round(100.0 * sum(abs(e) for e, _ in p) / total, 1)

        state = weighted_pct("ml_error_kwh")
        ha.set_state(ENTITY, "unknown" if state is None else state, attributes={
            "unit_of_measurement": "%",
            "state_class": "measurement",
            "friendly_name": "PV Forecast Error (ML vs actual)",
            "days": len(win),
            "error_ml_pct": state,
            "error_solcast_pct": weighted_pct("solcast_error_kwh"),
            "mean_abs_error_ml_kwh": mean_abs("ml_error_kwh"),
            "mean_abs_error_solcast_kwh": mean_abs("solcast_error_kwh"),
            "bias_ml_kwh": bias("ml_error_kwh"),
            "bias_solcast_kwh": bias("solcast_error_kwh"),
            "error_local_pct": weighted_pct("local_error_kwh"),
            "mean_abs_error_local_kwh": mean_abs("local_error_kwh"),
            "bias_local_kwh": bias("local_error_kwh"),
            "local_calibration": round(self.local_calibration(), 3),
            "yesterday_date": last["date"] if last else None,
            "yesterday_actual_kwh": last["actual_kwh"] if last else None,
            "yesterday_ml_kwh": last["ml_kwh"] if last else None,
            "yesterday_solcast_kwh": last["solcast_kwh"] if last else None,
            "yesterday_local_kwh": last.get("local_kwh") if last else None,
            "yesterday_ml_error_pct": self._pct(last["ml_error_kwh"], last["actual_kwh"]) if last else None,
            "yesterday_solcast_error_pct": self._pct(last["solcast_error_kwh"], last["actual_kwh"]) if last else None,
            "yesterday_curtailed_h": last["curtailed_h"] if last else None,
            "yesterday_low_output_h": last.get("low_output_h") if last else None,
            "history": win,
            "excluded_low_output_days": excluded[-WINDOW_DAYS:],
            "source": "ha-ml-layer / forecast noted at the snapshot hour vs measured PV energy, "
                      "energy-weighted over the last %d scored days (snow/fault days - actual below 30 %% of the "
                      "station's potential energy - are not scored)" % WINDOW_DAYS,
        })
