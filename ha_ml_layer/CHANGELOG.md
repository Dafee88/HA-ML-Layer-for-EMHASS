# Changelog

## 1.0.0 — 2026-12-18

### Intraday-Prognose Rest des Tages aus Open-Meteo (Schattenbetrieb)
- Neue Option `pv_nwp_intraday` (Standard aus). Alle 30 Min wird die
  Open-Meteo-Prognose (stündlich `shortwave_radiation` = Mittel der
  vorigen Stunde, `cloud_cover_low`) für den Home-Standort von Home
  Assistant geholt und die PV-Energie des restlichen Tages berechnet:
  kt = Prognose-GHI / Clear-Sky-GHI des Resttags; Energie je Clear-Sky-W/m²
  = monotone (isotonische) Funktion von kt x Faktor je Band tiefe Wolken
  (< 30 %, 30-70 %, >= 70 %).
- Lernen: einmalig 60 Tage aus InfluxDB (PV-Ist) + Open-Meteo-Archiv
  (historical forecast), danach jeden Abend aus den eigenen Abrufen des
  Tages; Tage mit >= 1 h Minderertrag und abgeregelte Abrufe werden nicht
  gelernt. Das nichtlineare Modell gilt nur, solange sein
  Leave-one-day-out-Fehler kleiner ist als der eines festen Verhältnisses.
- Ausgabe nur als neuer Sensor `sensor.pv_nwp_intraday_remaining_kwh`
  (Attribute `curve`, `fetched_at`, `age_s`, `kt_forecast`, `cloud_low_pct`,
  `ml_remaining_kwh`, `error_nonlinear_pct`, `error_linear_pct`, ...) und
  InfluxDB-Messung `ml_layer_nwp`. EMHASS-Kurve und alle anderen Sensoren
  unverändert. Ohne erfolgreichen Abruf seit 2 h: Zustand `unavailable`
  (nie ein alter Wert); ohne Internet läuft das Add-on wie bisher.
- Grund: Backtest 21.10.-17.12.2026 (41 Tage, Rest des Tages ab 07 UTC,
  energiegewichtet): ML 0,24 gesamt / 0,83 an dunklen Tagen, Open-Meteo +
  tiefe Wolken nichtlinear kalibriert 0,19 / 0,36. Vorbehalt: das Archiv
  setzt spätere Modellläufe zusammen - der Schattenbetrieb misst den echten
  Vorteil.

## 0.10.3 — 2026-12-13

### Referenzstation als Online-Basis für das PV-Potenzial
- Mit `pv_reference_irradiance` (z. B. GeoSphere Gumpoldskirchen) kommt das
  Potenzial (Ersatzwert bei Abregelung, Minderertrag-Erkennung,
  Tageswertung) aus einem Anlagenmodell auf der Referenzstrahlung: ein
  gelerntes Verhältnis W je W/m² je Zelle Sonnenhöhe (5°) x Azimut (20°) x
  Klarheit, sonst das Gesamtverhältnis; lernt nur nicht abgeregelte Werte
  ohne Minderertrag; beim ersten Start 60 Tage aus InfluxDB.
- Eigene Station übernimmt, wenn die Referenz fehlt oder ihr Messzeitpunkt (Attribut `updated`) älter als 60 Min
  ist (offline, Blackout), und lernt parallel weiter.
- Replay 29.10.-13.12.2026 (10-Min-Mittel, walk-forward, ohne Abregelung
  und Schnee): Tagesenergie-Fehler des Potenzials 10,6 % (Referenz) statt
  16,4 % (Station 0.10.2), Dezember je Slot 38 % statt 53 %, Sonnenhöhe
  < 15° 40 % statt 42 %; Oktober (146 Slots) schlechter (29 % statt 18 %).

### Eigener Sensor verdeckt: nicht lernen
- Typisches Verhältnis eigener Sensor / Referenz je Sonnenhöhe x Azimut;
  unter der Hälfte davon lernen Stationsmodell, typische Bewölkung,
  Strahlungskorrektur, lokale Wetterprognose und Nowcast nicht
  (`own_sensor_low`, nach 2 h `own_sensor_blocked`). Replay 19.10.-13.12.:
  nur der Schneebeginn 26.11. erkannt, keine Fehlauslösung.

### Plausibilitätsdeckel, Neuaufbau Stationsmodell
- Potenzial höchstens 1,1 x Peak und 35 W (eigener Sensor) bzw. 30 W
  (Referenz) je W/m² + 50 W (vorher z. B. 7 W/m² -> 864 W am 12.12.).
- Stationsmodell-Dateien `*_v2`: einmaliger Neuaufbau aus InfluxDB ohne
  verdeckten Sensor, Abregelung und Minderertrag (Faktor war durch Schnee
  auf dem Sensor von ~6,7 auf 8,5 W je W/m² gestiegen).

## 0.10.2 — 2026-12-12

### Schnee nicht mehr lernen, Day-ahead-Modell einmal neu aufbauen
- Minderertrag wird auch bei schwachem Licht erkannt (gemeinsame Regel
  `is_low_output`): bisher nur ab 300 W Stationspotenzial (Ist < 50 %). Neu
  zusätzlich: Potenzial 50-300 W und Ist < max(20 % Potenzial, 30 W), sowie
  Station dunkel (< 50 W), Ist < 30 W, aber Solcast erwartet >= 150 W
  (Schnee auf Modulen und Station). Solche Messwerte lernen Day-ahead- und
  Nowcast-Modell nicht.
- Grund: In der Schneephase 26.11.-7.12.2026 sah die Station meist nur
  30-170 W; ~480 Zyklen mit ~0 W wurden als "Solcast ist zu hoch" gelernt.
  Danach unterschätzte das Modell (8.-11.12. Ist 3,2/2,6/3,7/6,0 kWh,
  Modell 1,4/1,5/2,6/3,1 kWh).
- Einmaliger Neuaufbau aus InfluxDB (Marker `dayahead_history_v3.json`):
  eigene Slots ohne Minderertrag, mit dem gespeicherten Stationspotenzial.
- Replay mit den echten 717 Slots (20.10.-12.12., 5 Zufallsstartwerte,
  prequential wie live): Woche nach dem Schnee (8.-12.12.) Slotfehler
  57,0 -> 47,6 %, Tagesfehler 46,3 -> 29,2 % (Solcast 46,4 / 26,0 %);
  Oktober/November unverändert (Slot 35,9 %, Tag 17,9 %; Solcast 48,2 /
  32,7 %). Die Regel lässt 5 von 87 Schnee-Slots durch und lernt 18 von 630
  normalen Slots (Dämmerung) zusätzlich nicht. Im Dezember liegt das Modell
  damit wieder auf Solcast-Niveau, noch nicht darunter (Restfehler: im
  November gelernte Solcast-Überschätzung).

### Tageswertung und lokale Kalibrierung
- Ein Tag wird nicht gewertet, wenn die gemessene Energie unter 30 % der
  Potenzialenergie der Station liegt (neues Feld `potential_kwh`). Ältere
  Tage ohne dieses Feld: unter 20 % der ML-Prognose oder >= 1 h Minderertrag
  und unter 50 % der Prognose. Bisher entschied allein ">= 1 h Minderertrag":
  26.11. (0 kWh) und 6.12. (0,09 kWh) wurden gewertet, 11.12. (ML-Fehler
  3,8 %) nicht. Nachgerechnet: 7-Tage-Fehler 30,5 % -> 15,7 % (Solcast
  58,9 % -> 37,0 %).
- `local_calibration` = Median der Tagesverhältnisse Ist/Rohprognose statt
  Energieverhältnis, Grenzen 0,5-2,0 (bisher 1,5). Ein Nebeltag (25.11.:
  roh 14,3 vs Ist 2,0 kWh) bestimmte bisher zwei Wochen lang die Kalibrierung.

## 0.10.1 — 2026-12-09

### Fehlerwertung und lokale Kalibrierung ohne Schneetage
- Tage mit mindestens 1 h Minderertrag (`low_output`, z. B. Schnee auf den
  Modulen) werden weiter in `history` gespeichert, aber nicht mehr gewertet:
  nicht im Zustand von `sensor.pv_ml_forecast_accuracy`, nicht in
  `error_*_pct`, `mean_abs_error_*`, `bias_*` und nicht in der Kalibrierung des
  lokalen Stationsmodells (`local_calibration`). Neues Attribut
  `excluded_low_output_days`.
- Grund: Schneephase 26.11.-7.12.2026 - gemessen ~0 kWh gegen eine normale
  Prognose ergab 500-1200 % Fehler und drückte `local_calibration` auf die
  Untergrenze 0,5; damit war die lokale Kurve (und jeder Stations-Slot der
  ML-Kurve, also der Rückfall ohne Internet) halbiert.

### Typische Bewölkung unabhängig vom Abfrageintervall
- Die typische Bewölkung je Stunde (Stations-Rückfall) wurde pro Abfrage mit
  0,05 nachgeführt, d. h. bei 300 s nach ~1,7 Tagen, bei 60 s nach ~20 Minuten
  vergessen - eher "wie gestern" als typisch. Jetzt zählt jeder Tag mit 0,1
  (~10 Tage Gedächtnis), egal wie oft abgefragt wird. Test: 20 Sonnentage +
  1 Nebeltag -> 0,82 (vorher 0,53 bei 300 s, 0,14 bei 60 s).

### Log
- Jede Zeile mit Zeitstempel, Level und Modul.
- Die "now:"-Zeile jedes Zyklus erscheint auf INFO höchstens alle 10 Minuten,
  sofort bei Wechsel der Prognosequelle oder wenn sich der Nowcast-Faktor um
  mindestens 0,1 ändert; sonst auf DEBUG.

## 0.10.0 — 2026-11-19

### Lokale Wetterprognose: Vortraining mit Referenzstation
- Neue Option `weather_reference_history` (Pfad/Glob zu Stunden-CSV einer
  nahen Profi-Station, GeoSphere `klima-v2-1h`). Das Modell wird einmalig auf
  Jahren Historie trainiert (Index heute, Druckänderung/-anomalie, Feuchte,
  Abendabkühlung, Tagesspanne, Saison), die eigene Station speist es über ein
  gelerntes lineares Mapping pro Merkmal (ab 20 gemeinsamen Tagen).
- Bewertung wie bisher gegen Klimatologie; genutzt nur wenn besser
  (`forecast_method: reference prior`). Neue Attribute an
  `sensor.pv_ml_local_weather`. Cache `/data/reference_prior_v1.json`.
- Temperatur (`thermal_outdoor_temp`) fließt in die Merkmale ein.
- Backtest: 8 Jahre Referenzstation +14-18 % gegen Klimatologie; mit den
  Eingängen der eigenen Station (4 km entfernt) +13,7 % (53 Tage) bzw.
  +18,1 % (Testhälfte). Ohne Option unverändert.

### Strahlung der eigenen Station korrigiert
- Neuer Sensor `sensor.pv_ml_irradiance_corrected` (braucht `pv_irradiance`
  und `pv_reference_irradiance`): eigene Strahlung, korrigiert gegen die
  Referenzstation mit einer gelernten Tabelle Verhältnis Referenz/eigen nach
  Bewölkung (CSI) x Sonnenhöhe. Grund: Lux-Sensoren (Ecowitt) rechnen mit einem
  festen Faktor, der bei Sonne und Wolken unterschiedlich passt; ein Gain in
  der Station verschiebt nur das Niveau.
- Jede Stunde wird vor dem Lernen gewertet; genutzt wird die Methode mit dem
  kleinsten Fehler (roh / Gain / Tabelle). Ohne Internet bleibt die Tabelle
  aktiv. Mit InfluxDB werden beim ersten Start 60 Tage nachgelernt.
- Nachgerechnet (Ecowitt vs Gumpoldskirchen, 21.09.-16.11.2026, laufend
  gelernt): MAE roh 71,9 / Gain 53,7 / Tabelle 52,4 W/m²; Test 03.-16.11.
  Korrelation mit der PV pro Stunde 0,925 -> 0,943.
- Die Prognosemodelle nutzen weiter den Rohwert (sie haben dessen Skala
  gelernt); Umstellung erst nach Live-Prüfung.

- Enthält 0.9.4.

## 0.9.4 — 2026-11-17

### Gebäudemodell: kurze Lücken überbrücken
- Lücken bis 2 h (HA-Neustart, kurzer Sensor-Aussetzer) werden für den Fit
  linear überbrückt; längere Ausfälle bleiben ausgeschlossen. Grund: seit 0.9.2
  wird jede `unavailable`-Phase entfernt, und jeder fehlende 30-min-Slot machte
  alle 30-h-Fenster (24 h + Trägheit) darüber unbrauchbar - live gab es seit
  ~11.11. kein vollständiges Fenster mehr ("collecting data, last complete
  24 h window ended 5.9 days ago").
- Neues Attribut `gap_stats` (überbrückte Werte, fehlende Slots, längste
  Lücke) an `sensor.building_thermal_emhass`, auch im Log der Fit-Zeile.
- Nachgerechnet mit echten Daten 27.10.-16.11. (Pi-Ausfall entfernt + 2
  bekannte HA-Neustarts + 26 kurze Heizleistungs-, 8 Eve- und 10
  Außentemperatur-Aussetzer, 10 Zufallsvarianten): 0.9.3 in 10/10 "collecting
  data" (wie live), 0.9.4 in 10/10 gültig, `heating_rate` 0,315-0,327,
  `thermal_inertia` 4,5 h, `rmse_24h` ~0,38 K gegen ~0,43 K.

## 0.9.3 — 2026-11-17

### Gebäudemodell: robuster nach Datenlücken
- Testtage = die jüngsten vollständigen 24-h-Fenster (ohne Lücke genau wie
  bisher "die letzten 2 Tage"). Nach einer Lücke werden die sauberen Tage davor
  genutzt, solange das Fenster höchstens 4 Tage alt ist. Bisher blieb das Modell
  nach jedem Ausfall ~1,5 Tage "collecting data" und EMHASS bekam keinen
  gültigen Wert.
- Nachgerechnet mit den echten Daten 27.10.-16.11. (Ausfall 13.-15.11.
  entfernt): 0.9.2 "collecting data", 0.9.3 sofort gültig mit `heating_rate`
  0,326, `cooling_constant` 0,00543, `thermal_inertia` 4,5 h, `rmse_24h`
  0,40 K gegen 0,45 K. Ohne Lücke identisch zu 0.9.2.
- Slots, die wegen eines im Recorder `unavailable` geführten Sensors nicht
  gebaut wurden, werden gemerkt: wenn der Recorder diese Zeit später gelöscht
  hat, füllt InfluxDB allein sie sonst wieder mit dem letzten Wert auf.
- Die Recorder-Abfrage beim Start wird bis zu 3× im Abstand von 30 s
  wiederholt (HA startet nach einem Host-Neustart evtl. später als das Add-on).

## 0.9.2 — 2026-11-16

### Fix: Gebäudemodell lernt Ausfallzeiten der Heizungsdaten nicht mehr als "0 W"
- Ursache: Fiel der Heizleistungssensor aus (Optolink/Raspberry Pi 13.-15.11.,
  ~46 h `unavailable`), hat InfluxDB dafür keine Punkte (HA schreibt nur
  Änderungen und nie "unavailable"). Beim Neustart füllte der Rebuild aus der
  Historie die Lücke mit dem letzten Wert (0 W), obwohl die Wärmepumpe
  weiterheizte: das Modell lernte ein Haus, das ohne Heizung warm bleibt.
- Neu: beim Rebuild werden die Zeiten entfernt, in denen der HA-Recorder einen
  Eingangssensor als `unavailable`/`unknown` führt (REST `/api/history`,
  soweit der Recorder Historie hat, Standard 10 Tage). Echte lange 0-W-Phasen
  (Heizung aus) bleiben im Training.
- Slots, in denen der Live-Poll keine brauchbaren Daten hatte, werden gemerkt
  und beim Rebuild nicht aus der Historie aufgefüllt.
- Speicher `building_thermal_v7.json`: beim Update werden alle Slots einmal neu
  aus InfluxDB aufgebaut (die verfälschten Slots der v6-Datei entfallen).
- Nachgerechnet mit den echten Daten 27.10.-16.11.: bisher `heating_rate` 0,223,
  `rmse_24h` 1,52 K gegen 1,05 K "Temperatur bleibt" (ungültig, entspricht dem
  Live-Wert); saubere Daten bis zum Ausfall: 0,326 / 0,40 K gegen 0,45 K
  (gültig). Mit Fix ist bis ~17.11. morgens kein vollständiges Testfenster nach
  dem Ausfall da ("collecting data"), danach wird neu bewertet.
- Verworfen: eine starre 12-h-Regel ohne neuen Messpunkt hätte auch echte
  Heizpausen gestrichen (nur noch 7,7 statt 15,6 Trainingstage).

## 0.9.1 — 2026-11-10

### Neu: lokales Stationsmodell läuft immer parallel und wird täglich bewertet
- Neuer Sensor `sensor.pv_local_forecast_curve` ("PV Forecast Curve (local
  station)"): 48 × 30-min-Kurve nur aus der eigenen Wetterstation
  (Anlagenmodell, gemessene und typische Bewölkung, lokale Wetterprognose),
  gleiches Format wie die ML-Kurve (`forecasts` mit `p_pv_forecast`), dazu
  `today_remaining_kwh`, `tomorrow_kwh`, `calibration`, `error_local_pct`.
  Wird in jedem Zyklus berechnet, auch wenn Solcast Daten hat.
- Tägliche Bewertung: die Abendprognose des lokalen Modells für morgen wird wie
  ML und Solcast gegen die gemessene PV-Energie gewertet
  (`sensor.pv_ml_forecast_accuracy`: `error_local_pct`,
  `mean_abs_error_local_kwh`, `bias_local_kwh`, `yesterday_local_kwh`).
- Selbstkalibrierung: Verhältnis Ist ÷ Rohprognose der letzten 14 gewerteten
  Tage (ab 5 Tagen, begrenzt 0,5-1,5, Attribut `local_calibration`). Gelernt
  aus der unkalibrierten Prognose, damit es sich nicht selbst verstärkt.
- Die kalibrierte Stationsprognose füllt weiterhin jeden Slot ohne Solcast-Daten
  in `sensor.pv_ml_corrected_forecast_curve` und in den kWh-Sensoren – das ist
  der Fallback, den EMHASS ohne Internet bekommt.

## 0.9.0 — 2026-11-10

### Neu: lokale Wetterprognose aus der eigenen Wetterstation (ohne Internet)
- Neuer Sensor `sensor.pv_ml_local_weather` ("Local Weather Outlook (station)"):
  Bewölkung für morgen als `sunny` / `partly cloudy` / `cloudy`, dazu
  Luftdruck, 3-h-Drucktendenz (Met-Office-Begriffe) und die Fehler je Methode.
- Jeden Abend (Snapshot-Stunde, Standard 20 Uhr) wird der Tages-Clear-Sky-Index
  von morgen vorhergesagt: Ridge-Regression auf heutigen Index und, wenn
  gesetzt, Druckänderung 3 h / 12 h, Druck gegen 7-Tage-Mittel und Luftfeuchte.
- Ehrliche Freigabe: jede Vorhersage wird am Folgetag gegen den gemessenen Tag
  gewertet, zusammen mit Klimatologie (Mittel der letzten 30 Tage) und
  Persistenz. Nur eine Methode, die die Klimatologie über mindestens 10 Tage
  schlägt, wird genutzt.
- Wirkung nur im Stations-Fallback (keine Solcast-Daten): die typische Bewölkung
  je Stunde wird mit Vorhersage ÷ Klimatologie skaliert (Attribut
  `local_weather_factor` an `sensor.pv_ml_forecast_*_kwh`). Mit Solcast-Daten
  ändert sich nichts.
- Neue Optionen `weather_pressure` (hPa, inHg, mmHg, kPa oder Pa laut
  `unit_of_measurement`) und `weather_humidity` (%), beide optional.
- Mit InfluxDB werden beim ersten Start (und bei geänderten Eingängen) bis zu
  120 Tage aus der Historie nachgebaut. Speicher `/data/local_weather_v1.json`.
- Backtest mit echten Ecowitt-Daten (21.09.-10.11.2026, 37 gewertete Tage):
  Klimatologie MAE 0,131, Persistenz 0,153, Regression 0,131-0,158 je nach
  Merkmalen - im Herbst (Hochnebel) bringt der Drucktrend noch keinen
  Vorteil. Die Freigabe bleibt daher vorerst zu; sie öffnet sich erst, wenn
  die Regression über mehr Wetterlagen die Klimatologie schlägt.
  Ridge-Dämpfung auf 10 erhöht (weniger Überanpassung bei wenigen Tagen).

## 0.8.4 — 2026-11-06

### Behoben: Heizenergie beim Nachlernen aus InfluxDB bis zu 20-fach zu hoch
- Leere 5-min-Abschnitte bekamen den MITTELWERT des letzten Abschnitts mit
  Daten (InfluxDB `fill(previous)`). Endet ein Heizlauf mitten im Abschnitt
  (z. B. 800 W -> 0 W), wurden ~400 W stundenlang weitergeführt, bis sich der
  Sensor wieder änderte. Echte Daten 29.10.-01.11.: 8-22 kWh/Tag statt
  0,8-1,4 kWh/Tag. Das Gebäudemodell lernte daraus „Heizen wirkt nicht“
  (heating_rate an der Untergrenze, nicht valid).
- Jetzt: Abschnitte mit Daten = Mittelwert, leere Abschnitte = LETZTER
  gemessener Wert (`mean()` + `last()`). Gilt auch für das PV-Nachlernen
  (läuft nur einmal, bestehende Modelle unverändert).
- Speicher neu (`building_thermal_v6.json`).

## 0.8.3 — 2026-11-03

### Behoben: 0.8.2 verwarf beim Nachlernen zu viele Slots
- Home Assistant schreibt nur Änderungen nach InfluxDB; ein Heizleistungs-
  Sensor steht oft stundenlang auf 0 W. Die 12-h-Grenze aus 0.8.2 galt für alle
  Sensoren und warf diese Zeiten weg (live: 270 statt ~330 Slots, nur 1,2
  Trainingstage). Jetzt gilt sie nur für Temperatursensoren mit Ersatzsensor;
  alle anderen Werte gelten weiter, bis sich der Sensor ändert.
- Speicher neu (`building_thermal_v5.json`).

## 0.8.2 — 2026-11-03

### Neu: Ersatz-Temperatursensor pro Etage
- Option `temperature_sensor_fallback` in `thermal_floors` (z. B. der eigene
  Sensor des Thermostats). Ist `temperature_sensor` nicht verfügbar, wird der
  Ersatzsensor plus gelerntem Unterschied beider Sensoren verwendet (Attribut
  `fallback_offset` an `sensor.building_thermal_<etage>`) – vorher wurde jeder
  30-min-Slot verworfen, sobald eine Etage fehlte.

### Behoben: eingefrorene Werte beim Nachlernen aus InfluxDB
- InfluxDB speichert kein „unavailable“; ein letzter Wert wurde bis zum
  Fensterende weitergeführt. Jetzt gilt ein Wert höchstens 12 h weiter.
- Speicher neu (`building_thermal_v4.json`), damit die betroffenen Slots
  sauber neu aufgebaut werden (Fit dauert wenige Sekunden).

## 0.8.1 — 2026-11-03

### Behoben: Gebäudemodell wartete bis zu 24 h auf den ersten Fit
- Solange das Modell nicht `valid` ist, wird nach jedem neuen 30-min-Slot neu
  angepasst (dauert wenige Sekunden), nicht nur alle 24 h. Simulation mit echten
  Daten: Fit nach 6 h statt nach 24 h. Ist es `valid`, bleibt es bei einem Fit
  pro Tag.

## 0.8.0 — 2026-11-03

### Geändert: Gebäude-Wärmemodell neu (Grey-Box statt Phasen/Bilanz)
- Problem: Die Abkühlphasen-/Tagesbilanz-Methode schrieb interne Gewinne
  (Personen, Geräte, Nachbarwohnungen) der Heizung zu. Auf echter Historie
  nachgespielt ergab sie eine 3–6× zu hohe `heating_rate` und sagte die
  Raumtemperatur schlechter voraus als „Temperatur bleibt“.
- Neu: Anpassung der EMHASS-Parameter auf den Fehler von 24-h-Simulationen
  (Start bei gemessener Raumtemperatur, danach nur Außentemperatur, Sonne und
  Heizleistung) mit zusätzlichen Termen für interne Gewinne und Sonne und einer
  Heizverzögerung.
- Neue Attribute: `thermal_inertia` (h, EMHASS-Option), `internal_gain`,
  `solar_gain`, `outdoor_temp_offset`, `rmse_24h`, `rmse_24h_persistence`,
  `train_days`, `heating_kwh`, `info`, `last_fit`, `slots`.
- Nachlernen beim Start aus der InfluxDB-Historie (35 Tage, braucht
  `heating_power_sensor`), danach live in 30-min-Slots; neue Anpassung alle 24 h.
- `valid` nur noch, wenn das Modell auf 2 nicht gelernten Tagen nicht schlechter
  ist als „Temperatur bleibt“ (+ 0,1 K) – statt Anzahl von Phasen.
- Entity-IDs unverändert; alter Speicher `building_thermal_v2.json` wird nicht
  übernommen. Optionen unverändert.

## 0.7.1 — 2026-11-02

### Geändert: Prognose-Fehler-Sensor aussagekräftiger
- `sensor.pv_ml_forecast_accuracy` heißt jetzt „PV Forecast Error (ML vs actual)“.
  Zustand = energiegewichteter ML-Fehler der letzten 7 bewerteten Tage in %
  (Summe |Prognose − Ist| / Summe Ist) statt nur des letzten Tages – ein trüber
  Tag mit wenig Ertrag verzerrt den Wert nicht mehr.
- Neue Attribute: `error_ml_pct`, `error_solcast_pct` (gleiche Rechnung für Solcast),
  `bias_ml_kwh`, `bias_solcast_kwh` (mittlere Abweichung mit Vorzeichen, positiv =
  Prognose zu hoch).
- Werte des letzten Tages bleiben als `yesterday_*`-Attribute erhalten; die alten
  Attributnamen (`date`, `actual_kwh`, `ml_kwh`, …, `mean_abs_error_*_pct`) entfallen.
- Entity-ID unverändert.

## 0.7.0 — 2026-10-27

### Neu: Prognose-Prüfung pro Tag
- `sensor.pv_ml_forecast_accuracy`: Am Abend (Snapshot-Stunde, Standard 20 Uhr)
  wird die Prognose für morgen notiert (ML und Solcast, kWh) – das, womit EMHASS
  plant. Nach Mitternacht wird sie mit der gemessenen PV-Energie verglichen.
  Zustand = ML-Abweichung des letzten Tages in %, Attribute u. a. Ist/ML/Solcast
  in kWh, Abregelungs- und Minderertrags-Stunden, 7-Tage-Mittel beider Fehler,
  Verlauf. Tage mit < 90 % Messwerten werden nicht bewertet.

### Neu: Minderertrag erkennen (Schnee, Verschattung, Störung)
- Liegt die PV-Leistung ohne Abregelung unter 50 % des Stations-Potenzials
  (mind. 300 W Potenzial), lernen die Prognosemodelle diese Werte nicht – sonst
  würde z. B. Schnee auf den Modulen als „Solcast zu hoch“ gelernt.
- Beginnt so eine Phase bei ≤ 4 °C Außentemperatur (unbekannt zählt als kalt),
  lernt auch das Stationsmodell nicht (möglicher Schnee); warme Phasen lernt das
  Anlagenmodell (Verschattung). Nach 60 min Warnung im Log; Attribute `low_output`,
  `low_output_snow_possible`, `low_output_since`.
- Simulation (8 Novembertage, 2 Schneetage mit 5 % Ertrag): Stationsfaktor und
  Modelle bleiben an den Schneetagen unverändert, danach normales Lernen; normale
  Tage (Juni-Simulation) liefern exakt dieselben Ergebnisse wie 0.6.3.

## 0.6.3 — 2026-10-26

### Fix: Zeitumstellung
- In der Nacht der Zeitumstellung (25.10.2026) brach der PV-Zyklus rund 70 min lang
  bei der kWh-Berechnung ab („Tz-aware datetime.datetime cannot be converted …“):
  Die Solcast-Slots desselben Tages hatten gemischte Offsets (+02:00 / +01:00).
  Die 48-Slot-Kurve für EMHASS wurde weiter geschrieben; es fehlten in dieser Zeit
  die kWh-Sensoren und die InfluxDB-Zyklusdaten.
- Sonnenstand/Clear-Sky rechnen jetzt immer in UTC. Getestet mit den Slots
  02:30 +02:00 und 02:00 +01:00 vom 25.10.; Simulation unverändert.

## 0.6.2 — 2026-10-21

### Fix: Historie nur aus der aktuellen Solcast-Einrichtung
- Problem in 0.6.1 (live gesehen): Die Historie enthielt Wochen, in denen Solcast
  anders eingerichtet war (eine statt zwei Dachflächen, Tagesprognosen bis 50 kWh
  bei real ~17 kWh). Das Modell lernte daraus „Solcast liegt ×2,5 zu hoch“ und
  drückte die aktuelle, korrekte Prognose zu stark (Rolling-MAE Solcast 1309 W auf
  den alten Daten).
- Jetzt erkennt das Add-on Änderungen der Solcast-Dachflächen (pro Fläche ein
  Attribut mit der Resource-ID; Fläche hinzugefügt oder entfernt) und lernt nur
  die Historie danach.
- Neue Option `influxdb_history_start` (JJJJ-MM-TT) für andere Änderungen
  (neue Module, geänderte Geometrie/Leistung bei solcast.com).
- Das Modell wird nach dem Update einmal neu aufgebaut (Marker v2); als Backup
  bleibt das ursprüngliche Modell vor dem ersten Nachlernen erhalten.
- Test (echte InfluxDB 1.x): Flächenwechsel korrekt erkannt, nur Slots danach
  gelernt.

## 0.6.1 — 2026-10-21

### Lernen aus der InfluxDB-Historie
- Neu (Option `influxdb_learn_from_history`, Standard an): Beim ersten Start baut
  das Add-on das Day-ahead-Modell einmalig aus der InfluxDB-Historie neu auf –
  Solcast-30-min-Kurven (`detailedForecast`, wie von der HA-InfluxDB-Integration
  gespeichert) und PV-Leistung der letzten bis zu 90 Tage, danach die eigenen
  Slot-Datensätze (`ml_layer_pv_slot`), in zeitlicher Reihenfolge. Damit muss das
  Modell nicht wochenlang live Slots sammeln.
- Je Slot wird die letzte vor Slot-Ende gespeicherte Solcast-Kurve verwendet –
  dieselben Werte, mit denen auch live gelernt wird.
- Abgeregelte Slots werden übersprungen: Abregelungs-Indikator an, oder (mit
  Wetterstation) Ist-Leistung unter 60 % der Stations-Potenzialleistung.
- Die MAE-Schranke gilt unverändert: das Modell ersetzt Solcast nur, wenn es
  nachweislich besser ist. Altes Modell bleibt als `*.pre_history.pkl` erhalten,
  Ergebnis in `/data/dayahead_history_v1.json` und im Log (`History: ...`).
- Test gegen eine echte InfluxDB 1.x mit Daten im Format der HA-Integration
  (Python-Darstellung mit `datetime`/`ZoneInfo`, wie live in InfluxDB gesehen):
  30 Tage, 541 Historien- + 57 eigene Slots, 35 abgeregelte Slots übersprungen.

### Sonstiges
- Add-on-Beschreibung auf Englisch.

## 0.6.0 — 2026-10-21

Das Gebäudemodell lernt nach dem Update neu (`/data/building_thermal_v2.json`);
die alten Werte aus 60-min-Fenstern waren durch die Sensorauflösung zu ungenau.

### Für EMHASS
- Neu: `sensor.pv_ml_forecast_tomorrow_kwh` und `sensor.pv_ml_forecast_today_remaining_kwh`
  (für `soc_final` / Akku-Reserve), mit `source` (`ml`, `solcast`, `station`, `none`)
  und `solcast_kwh` zum Vergleich.
- Neu: `sensor.building_thermal_emhass` mit `cooling_constant` und `heating_rate`
  in EMHASS-Einheiten und `valid`-Flag.
- Nach einem Home-Assistant-Neustart werden alle Sensoren binnen einer Minute neu
  geschrieben (vorher bis zu einem Poll-Intervall, Standard 5 min).

### Gebäudemodell
- Abkühlkonstante aus Abkühlphasen ≥ 3 h mit Ausgleichsgerade, 3 h Sperre nach
  dem Abschalten der Heizung, Qualitätsprüfung (Temperaturänderung, R²).
- Heizrate aus einer Tages-Energiebilanz (Ruhephase zu Ruhephase), normiert auf
  die Nennleistung (`thermal_nominal_power_w`); sonnige Tage werden übersprungen.
- Heizsignal auch über einen Leistungssensor (`heating_power_sensor`, Schwelle
  `thermal_heating_power_threshold_w`).
- Simulation (Haus mit k = 0,005/h, 2,0 K/h bei 1500 W, Fußbodenheizung mit 1,5 h
  Verzögerung, 0,1-K-Sensor): gelernt 0,00484/h und 1,94 K/h. Das alte Verfahren
  über die Heizphase hätte 1,55 K/h (−23 %) ergeben.

### Sonstiges
- Log-Meldungen des HA-Clients auf Englisch.

## 0.5.2 — 2026-10-21

### InfluxDB
- Beim Start (mit `influxdb_enabled`) prüft das Add-on nur lesend, welche Historie
  der eingetragenen Sensoren in InfluxDB liegt, und schreibt pro Sensor eine Zeile
  ins Log: Measurement, erster/letzter Wert, Felder und ob die Solcast-30-min-Kurve
  mitgespeichert wird. Grundlage für das spätere Lernen aus der Historie.
- Fehlermeldungen heißen jetzt „InfluxDB request failed“ (galt auch für Abfragen).
- Getestet gegen eine echte InfluxDB 1.x mit Daten im Format der HA-Integration.

## 0.5.1 — 2026-10-20

### Dokumentation
- Add-on-Seite im Store (`README.md`) listet alle vorher zu installierenden
  Integrationen und Add-ons mit Links (Pflicht und optional).
- Neuer Tab „Documentation“ (`DOCS.md`): Voraussetzungen, Konfiguration,
  Ausgaben, Beispiel-`rest_command` für EMHASS, Beispiel-Abregelungs-Sensor, InfluxDB.
- README auf GitHub mit derselben Liste; Feldbeschreibungen nennen die
  passenden Solcast- und Forecast.Solar-Sensoren.
- Am Code hat sich nichts geändert.

## 0.5.0 — 2026-10-20

PV-Modelle lernen nach dem Update neu (Modelldateien `*_v4.pkl`).

### Wetterstation
- Anlagenmodell Einstrahlung → PV-Leistung (mit Sonnenazimut für mehrere
  Dachrichtungen), gesperrt bis es einen einfachen W-pro-W/m²-Faktor schlägt.
- Ersatz-Istwert bei Abregelung (`pv_curtailed_entity`): die Modelle lernen dann
  die mögliche statt der abgeregelten Leistung.
- Fallback: Slots ohne API-Daten werden aus der Station berechnet (Bewölkung jetzt
  → typische Bewölkung der Uhrzeit). Kurve bleibt bei API-Ausfall vollständig.
- Typische Bewölkung je Uhrzeit wird gelernt; optionaler Referenzsensor
  (`pv_reference_irradiance`) für den Kalibrierfaktor.

### Prognose
- Zweite Prognose (z. B. Forecast.Solar) als Tageswerte im Day-Ahead-Modell,
  mehrere Dachflächen per Komma.
- Festes 48-Slot-Raster; fehlt der aktuelle Solcast-Slot, läuft der Zyklus weiter.
- nMAE in % der Anlagenleistung (`pv_peak_power_kw`).
- Neue Attribute und InfluxDB-Felder: `forecast_source`, `fallback_slots`,
  `station_*`, `curtailed`, `learning_target`, `irradiance_vs_reference`, nMAE.

Simulation (16 Tage, zwei Dachrichtungen, Sensor −18 %, Abregelung, 2 Tage API-Ausfall):
Fehler 3 h voraus 208 W normal, 321 W im Ausfall (vorher keine Kurve);
mit Abregelungs-Sensor 208 W statt 407 W.

## 0.4.0 — 2026-10-20

Für jede Anlage nutzbar: keine anlagenspezifischen Werte mehr im Repo.

- Vorbelegte Sensoren sind neutrale Beispielnamen (Muster wie bei EMHASS:
  `sensor.power_photovoltaics`, `sensor.outdoor_temperature`, eine Beispiel-Etage
  `ground_floor`). Bestehende, gespeicherte Konfigurationen bleiben unverändert.
- `latitude`, `longitude`, `timezone` sind optional; leer = Werte aus der
  Home-Assistant-Konfiguration (`/api/config`).
- Einstrahlungs- und Fallback-Sensoren sind standardmäßig leer (optional).
- Sensor-Attribut `ecowitt_irradiance_w_m2` heißt jetzt `irradiance_w_m2`;
  Anzeigenamen der Ausgabe-Sensoren auf Englisch.
- Icon wieder nur das Hirn-Symbol; das Logo mit Schrift bleibt auf der Add-on-Seite.

## 0.3.2 — 2026-10-20
- Add-on heißt jetzt „HA ML Layer for EMHASS“.
- Neues Icon: Schriftzug mit Hirn-Symbol (Quelle `assets/icon.svg`).

## 0.3.1 — 2026-10-20
- Icon (`icon.png`, 128 × 128) und Logo (`logo.png`, 250 × 100) für den
  Add-on-Store; Logo auch oben in der README. Quellen in `assets/`.

## 0.3.0 — 2026-10-20

### Konfiguration
- Alle Eingangs-Sensoren, Standort und Etagen des Wärmemodells werden im
  Konfigurations-Tab des Add-ons eingetragen (vorher fest im Code). Beschriftungen
  und Erklärungen in `translations/en.yaml`.
- Ungültige Eingaben werden beim Start im Log gemeldet.
- Altes Optionsformat (`models`-Liste) wird weiter verstanden.
- `input_select.heating_stage` ist jetzt optional (`thermal_heating_stage`, Standard leer);
  die Etage gilt als beheizt, wenn der Zustand ihrem Namen entspricht.

### InfluxDB
- Optionales Schreiben in InfluxDB 1.x: `ml_layer_pv` (jeder Zyklus),
  `ml_layer_pv_slot` (je 30-min-Slot), `ml_layer_dayahead` (abendlicher
  Schnappschuss der Prognose für morgen) als Datenbasis für Backtests.

## 0.2.0 — 2026-10-20

PV-Modelle lernen nach dem Update neu (Modelldateien `*_v3.pkl`).

### Verteilung
- Repo ist jetzt ein Home-Assistant-Add-on-Repository (`repository.yaml`,
  Add-on im Ordner `ha_ml_layer/`); Installation und Updates über den Add-on-Store.

### PV-Prognose
- Modelle lernen das Residual auf Solcast bzw. den Day-Ahead-Wert statt
  absoluter Watt.
- Day-Ahead-Modell lernt einmal pro 30-min-Slot auf dem Mittel der Ist-Werte
  statt alle 5 min auf Momentanwerten.
- Sonnengeometrie in der Slot-Mitte statt am Slot-Beginn.
- `StandardScaler` vor dem `ARFRegressor`: Die linearen Blattmodelle
  divergierten ohne Skalierung (live gemessener MAE ~50 kW).
- Modelle werden nur verwendet, solange ihr rollierender MAE besser ist als der
  von Solcast bzw. dem Day-Ahead-Wert.
- Neue Sensor-Attribute: `mae_solcast_w`, `mae_nowcast_baseline_w`,
  `dayahead_active`, `nowcast_active`.
- Nowcast verwirft CSI-Werte, die älter als 20 min sind.
- Modelle werden atomar gespeichert.

### Gebäude-Wärmemodell
- Lernfenster mit Polling-Lücke oder Einstrahlung > 50 W/m² werden verworfen.
- Zustand wird atomar gespeichert.

### Dokumentation
- README an den aktuellen Stand angepasst.

## 0.1.0

- Erste Version: PV-Korrektur (Day-Ahead + Einstrahlungs-Nowcast) mit River und
  Gebäude-Wärmemodell (Newton-Abkühlung).
