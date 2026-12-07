"""Pobieranie i cache'owanie 28-dniowej historii godzinowej PM2.5 dla Wroclawia
(Sensor.Community archive) oraz danych pogodowych i modelu CAMS z Open-Meteo.

Zamiast sciagac 1500 plikow dla wszystkich stacji, wybiera 16 rownomiernie rozlozonych
stacji zewnetrznych (farthest-point sampling) i buduje ciagly szereg godzinowy mediany
miejskiej PM2.5/PM10 wraz z pogoda i 48-godzinna prognoza wejsciowa.
"""
import csv
import io
import math
import os
import pickle
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import requests

from db import polacz_z_baza

CACHE_DIR = Path(os.environ.get("ML_CACHE_DIR", Path(__file__).resolve().parent / "cache"))
HISTORIA_CACHE = CACHE_DIR / "historia_28dni.pkl"

REF_LAT = 51.11
REF_LON = 17.03
M_PER_DEG_LAT = 111320.0
M_PER_DEG_LON = 111320.0 * math.cos(math.radians(REF_LAT))
NAGLOWKI = {"User-Agent": "aplikacja-bieganie-pwr-ml/2.0"}


def _wybierz_reprezentatywne_stacje(limit: int = 16) -> list[dict]:
    """Wybiera rownomiernie rozlozone po Wroclawiu aktywne stacje SDS011 (wykluczajac awarie <1 ug/m3)."""
    with polacz_z_baza() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.station_id, s.external_id, ST_Y(s.geom) AS lat, ST_X(s.geom) AS lon, m.pm25
            FROM latest_valid_measurements m
            JOIN stations s USING (station_id)
            WHERE s.source = 'sensor_community'
              AND m.pm25 >= 1.0
            ORDER BY s.station_id
            """
        )
        rows = cur.fetchall()

    stacje = [
        {"station_id": int(r[0]), "external_id": str(r[1]), "lat": float(r[2]), "lon": float(r[3])}
        for r in rows
    ]
    if len(stacje) <= limit:
        return stacje

    # Farthest-point sampling: start od stacji najblizszej centrum, potem kolejne najdalsze od juz wybranych
    xy = np.array(
        [[(s["lon"] - REF_LON) * M_PER_DEG_LON, (s["lat"] - REF_LAT) * M_PER_DEG_LAT] for s in stacje],
        dtype=np.float64,
    )
    start_idx = int(np.argmin(np.linalg.norm(xy, axis=1)))
    wybrane = [start_idx]
    min_d = np.linalg.norm(xy - xy[start_idx], axis=1)

    while len(wybrane) < limit:
        nast = int(np.argmax(min_d))
        wybrane.append(nast)
        d_new = np.linalg.norm(xy - xy[nast], axis=1)
        min_d = np.minimum(min_d, d_new)

    return [stacje[i] for i in sorted(wybrane)]


def _wykryj_wzorzec_archiwum(stacje: list[dict], daty: list[str]) -> str | None:
    kandydaci = [
        "https://archive.sensor.community/{date}/{date}_sds011_sensor_{sid}.csv",
        "https://archive.sensor.community/{year}/{date}/{date}_sds011_sensor_{sid}.csv",
    ]
    test_daty = daty[-4:-1] if len(daty) >= 4 else daty
    with requests.Session() as sess:
        sess.headers.update(NAGLOWKI)
        for d in test_daty:
            for st in stacje[:4]:
                for wzor in kandydaci:
                    url = wzor.format(date=d, year=d[:4], sid=st["external_id"])
                    try:
                        r = sess.get(url, timeout=8)
                        if r.status_code == 200 and "P2" in r.text[:200]:
                            return wzor
                    except requests.RequestException:
                        continue
    return None


def _pobierz_jeden_csv(wzor: str, data_str: str, st: dict) -> list[tuple[int, str, float, float]]:
    url = wzor.format(date=data_str, year=data_str[:4], sid=st["external_id"])
    tekst = None
    for proba in range(3):
        try:
            r = requests.get(url, headers=NAGLOWKI, timeout=12)
            if r.status_code == 404:
                return []
            if r.status_code in (429, 502, 503, 504):
                time.sleep(0.8 * (proba + 1))
                continue
            r.raise_for_status()
            tekst = r.text
            break
        except requests.RequestException:
            time.sleep(0.6 * (proba + 1))
    if not tekst:
        return []

    kub_p2: dict[str, list[float]] = defaultdict(list)
    kub_p1: dict[str, list[float]] = defaultdict(list)
    reader = csv.DictReader(io.StringIO(tekst), delimiter=";")
    for row in reader:
        ts = row.get("timestamp")
        p2_s, p1_s = row.get("P2"), row.get("P1")
        if not ts or not p2_s or not p1_s:
            continue
        try:
            p2, p1 = float(p2_s), float(p1_s)
        except ValueError:
            continue
        if p2 < 1.0 or p2 > 500.0 or p1 < 1.0 or p1 > 800.0 or p2 > p1 + 1.0:
            continue
        godz = ts[:13].replace(" ", "T") + ":00"
        kub_p2[godz].append(p2)
        kub_p1[godz].append(p1)

    sid = st["station_id"]
    return [
        (sid, godz, float(np.median(p2_list)), float(np.median(kub_p1[godz])))
        for godz, p2_list in kub_p2.items()
        if len(p2_list) >= 3
    ]


def _pobierz_open_meteo_szereg(past_days: int = 32, forecast_days: int = 2) -> tuple[dict, dict]:
    """Pobiera godzinowe tlo CAMS i pogode dla centrum Wroclawia z Open-Meteo."""
    aq_params = {
        "latitude": REF_LAT,
        "longitude": REF_LON,
        "hourly": "pm2_5,pm10",
        "timezone": "UTC",
        "past_days": past_days,
        "forecast_days": forecast_days,
    }
    r_aq = requests.get("https://air-quality-api.open-meteo.com/v1/air-quality", params=aq_params, timeout=30)
    r_aq.raise_for_status()
    haq = r_aq.json()["hourly"]
    aq_map = {
        t: (float(p25), float(p10) if p10 is not None else float(p25))
        for t, p25, p10 in zip(haq["time"], haq["pm2_5"], haq["pm10"])
        if p25 is not None
    }

    wx_params = {
        "latitude": REF_LAT,
        "longitude": REF_LON,
        "hourly": "temperature_2m,relative_humidity_2m,wind_speed_10m,wind_direction_10m,surface_pressure,precipitation",
        "timezone": "UTC",
        "past_days": past_days,
        "forecast_days": forecast_days,
    }
    r_wx = requests.get("https://api.open-meteo.com/v1/forecast", params=wx_params, timeout=30)
    r_wx.raise_for_status()
    hw = r_wx.json()["hourly"]
    wx_map = {}
    for i, t in enumerate(hw["time"]):
        if hw["temperature_2m"][i] is None:
            continue
        wx_map[t] = {
            "temp": float(hw["temperature_2m"][i]),
            "humidity": float(hw["relative_humidity_2m"][i] or 75.0),
            "wind_speed": float(hw["wind_speed_10m"][i] or 0.0),
            "wind_dir": float(hw["wind_direction_10m"][i] or 0.0),
            "pressure": float(hw["surface_pressure"][i] or 1013.0),
            "precip": float(hw["precipitation"][i] or 0.0),
        }
    return aq_map, wx_map


def pobierz_szereg_miejski(dni: int = 28, n_stacji: int = 16, wymus: bool = False) -> dict:
    """Buduje ciagly 28-dniowy szereg godzinowy mediany miejskiej PM2.5 + CAMS + pogoda + prognoza 36h."""
    if not wymus and HISTORIA_CACHE.exists():
        wiek_h = (time.time() - HISTORIA_CACHE.stat().st_mtime) / 3600.0
        if wiek_h < 6.0:
            with HISTORIA_CACHE.open("rb") as f:
                dane = pickle.load(f)
            print(
                f"[historia] Wczytano z cache szereg {len(dane['szereg'])} godzin "
                f"({dane['zakres_dat'][0]}..{dane['zakres_dat'][1]}, {dane['n_stacji']} stacji)"
            )
            return dane

    stacje = _wybierz_reprezentatywne_stacje(limit=n_stacji)
    dzis = datetime.now(timezone.utc).date()
    daty = [(dzis - timedelta(days=d)).isoformat() for d in range(dni + 1, 0, -1)]

    print(
        f"[historia] Pobieranie {dni} dni archiwum Sensor.Community dla {len(stacje)} "
        f"reprezentatywnych stacji ({daty[0]}..{daty[-1]})..."
    )
    wzor = _wykryj_wzorzec_archiwum(stacje, daty)
    surowe: list[tuple[int, str, float, float]] = []
    if wzor is not None:
        t0 = time.perf_counter()
        zadania = [(d, st) for d in daty for st in stacje]
        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_pobierz_jeden_csv, wzor, d, st) for d, st in zadania]
            for fut in as_completed(futs):
                surowe.extend(fut.result())
        print(f"[historia] Pobrano {len(surowe)} rekordow stacja-godzina w {time.perf_counter() - t0:.1f} s")

    # Dolaczenie najnowszego dnia z lokalnej bazy measurements
    wybrane_ids = {s["station_id"] for s in stacje}
    with polacz_z_baza() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT station_id,
                   to_char(date_trunc('hour', measured_at AT TIME ZONE 'UTC'), 'YYYY-MM-DD"T"HH24:00') AS godz,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY pm25),
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY pm10)
            FROM valid_measurements
            WHERE pm25 >= 1.0 AND pm25 <= 500.0
            GROUP BY 1, 2
            """
        )
        for sid, godz, p25, p10 in cur.fetchall():
            if int(sid) in wybrane_ids:
                surowe.append((int(sid), str(godz), float(p25), float(p10)))

    # Agregacja do mediany miejskiej na godzine (mediana jest naturalnie odporna na pojedyncze kominy!)
    po_godz_p25: dict[str, dict[int, float]] = defaultdict(dict)
    po_godz_p10: dict[str, dict[int, float]] = defaultdict(dict)
    for sid, godz, p25, p10 in surowe:
        po_godz_p25[godz][sid] = p25
        po_godz_p10[godz][sid] = p10

    print("[historia] Pobieranie 32 dni historii i 48h prognozy CAMS + pogody z Open-Meteo...")
    aq_map, wx_map = _pobierz_open_meteo_szereg(past_days=dni + 4, forecast_days=2)

    szereg = []
    for godz in sorted(po_godz_p25.keys()):
        st_vals = list(po_godz_p25[godz].values())
        if len(st_vals) < 5 or godz not in aq_map or godz not in wx_map:
            continue
        p10_vals = list(po_godz_p10[godz].values())
        szereg.append({
            "godz_utc": godz,
            "pm25": float(np.median(st_vals)),
            "pm10": float(np.median(p10_vals)),
            "pm25_iqr": float(np.percentile(st_vals, 75) - np.percentile(st_vals, 25)),
            "n_stacji": len(st_vals),
            "om_pm25": aq_map[godz][0],
            "om_pm10": aq_map[godz][1],
            **wx_map[godz],
        })

    teraz_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00")
    prognoza_wejscie = [
        {
            "godz_utc": godz,
            "om_pm25": aq_map[godz][0],
            "om_pm10": aq_map[godz][1],
            **wx_map[godz],
        }
        for godz in sorted(wx_map.keys())
        if godz >= teraz_iso and godz in aq_map
    ][:36]

    zakres = (szereg[0]["godz_utc"][:10], szereg[-1]["godz_utc"][:10]) if szereg else ("-", "-")
    wynik = {
        "szereg": szereg,
        "prognoza_wejscie": prognoza_wejscie,
        "n_stacji": len(stacje),
        "zakres_dat": zakres,
    }
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with HISTORIA_CACHE.open("wb") as f:
        pickle.dump(wynik, f, protocol=pickle.HIGHEST_PROTOCOL)

    print(f"[historia] Zbudowano szereg {len(szereg)} godzin ({zakres[0]}..{zakres[1]})")
    return wynik
