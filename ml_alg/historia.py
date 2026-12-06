"""Pobieranie i cache'owanie wielodniowej historii godzinowej czujnikow Sensor.Community
oraz danych meteorologicznych i CAMS z Open-Meteo dla Wroclawia.

Zapisuje gotowy zbior treningowy + 36h prognozy w /cache/historia_treningowa.pkl.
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
from scipy.spatial import cKDTree

from db import polacz_z_baza

CACHE_DIR = Path(os.environ.get("ML_CACHE_DIR", Path(__file__).resolve().parent / "cache"))
HISTORIA_CACHE = CACHE_DIR / "historia_treningowa.pkl"

REF_LAT = 51.11
REF_LON = 17.03
M_PER_DEG_LAT = 111320.0
M_PER_DEG_LON = 111320.0 * math.cos(math.radians(REF_LAT))

# Siatka 15 komorek CAMS pokrywajacych Wroclaw (identyczna jak w scripts/zapisz_open_meteo.py)
PUNKTY_OM = [
    (round(51.0 + 0.1 * i, 1), round(16.8 + 0.1 * j, 1))
    for i in range(3)
    for j in range(5)
]

NAGLOWKI = {"User-Agent": "aplikacja-bieganie-pwr-ml/1.0"}


def _pobierz_stacje_sds011() -> list[dict]:
    with polacz_z_baza() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT station_id, external_id, ST_Y(geom) AS lat, ST_X(geom) AS lon
            FROM stations
            WHERE source = 'sensor_community'
            ORDER BY station_id
            """
        )
        rows = cur.fetchall()
    return [
        {"station_id": int(r[0]), "external_id": str(r[1]), "lat": float(r[2]), "lon": float(r[3])}
        for r in rows
    ]


def _wykryj_wzorzec_archiwum(stacje: list[dict], daty: list[str]) -> str | None:
    """Sprawdza czy archiwum Sensor.Community uzywa sciezki /{date}/ czy /{year}/{date}/."""
    kandydaci = [
        "https://archive.sensor.community/{date}/{date}_sds011_sensor_{sid}.csv",
        "https://archive.sensor.community/{year}/{date}/{date}_sds011_sensor_{sid}.csv",
        "http://archive.sensor.community/{date}/{date}_sds011_sensor_{sid}.csv",
    ]
    test_daty = daty[1:4] if len(daty) >= 4 else daty
    with requests.Session() as sess:
        sess.headers.update(NAGLOWKI)
        for d in test_daty:
            rok = d[:4]
            for st in stacje[:5]:
                for wzor in kandydaci:
                    url = wzor.format(date=d, year=rok, sid=st["external_id"])
                    try:
                        r = sess.get(url, timeout=8)
                        if r.status_code == 200 and "P2" in r.text[:200]:
                            return wzor
                    except requests.RequestException:
                        continue
    return None


def _pobierz_jeden_csv(wzor: str, data_str: str, st: dict) -> list[tuple[int, str, float, float]]:
    """Pobiera 1 dzien 1 czujnika i zwraca mediany godzinowe: (station_id, godz_iso, pm25, pm10)."""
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

    kubelki_p2: dict[str, list[float]] = defaultdict(list)
    kubelki_p1: dict[str, list[float]] = defaultdict(list)

    reader = csv.DictReader(io.StringIO(tekst), delimiter=";")
    for row in reader:
        ts = row.get("timestamp")
        p2_s = row.get("P2")
        p1_s = row.get("P1")
        if not ts or not p2_s or not p1_s:
            continue
        try:
            p2 = float(p2_s)
            p1 = float(p1_s)
        except ValueError:
            continue
        # Fizyczna walidacja + odrzucenie zepsutych laserow (<1.0 ug/m3)
        if p2 < 1.0 or p2 > 500.0 or p1 < 1.0 or p1 > 800.0 or p2 > p1 + 1.0:
            continue
        godz = ts[:13].replace(" ", "T") + ":00"
        kubelki_p2[godz].append(p2)
        kubelki_p1[godz].append(p1)

    wynik = []
    sid = st["station_id"]
    for godz, lista_p2 in kubelki_p2.items():
        if len(lista_p2) >= 3:
            wynik.append((
                sid,
                godz,
                float(np.median(lista_p2)),
                float(np.median(kubelki_p1[godz])),
            ))
    return wynik


def _pobierz_open_meteo_aq_i_pogode(past_days: int = 10, forecast_days: int = 2) -> tuple[dict, dict]:
    """Pobiera godzinowe tlo CAMS (15 komorek) oraz pogode dla Wroclawia z Open-Meteo."""
    aq_params = {
        "latitude": ",".join(str(lat) for lat, _ in PUNKTY_OM),
        "longitude": ",".join(str(lon) for _, lon in PUNKTY_OM),
        "hourly": "pm2_5,pm10",
        "timezone": "UTC",
        "past_days": past_days,
        "forecast_days": forecast_days,
    }
    r_aq = requests.get("https://air-quality-api.open-meteo.com/v1/air-quality", params=aq_params, timeout=30)
    r_aq.raise_for_status()
    dane_aq = r_aq.json()
    if not isinstance(dane_aq, list):
        dane_aq = [dane_aq]

    # aq_map[idx_komorki][godz_iso] = (pm25, pm10)
    aq_map: dict[int, dict[str, tuple[float, float]]] = {}
    for idx, odp in enumerate(dane_aq):
        h = odp["hourly"]
        m = {}
        for t, p25, p10 in zip(h["time"], h["pm2_5"], h["pm10"]):
            if p25 is not None:
                m[t] = (float(p25), float(p10) if p10 is not None else float(p25))
        aq_map[idx] = m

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

    wx_map: dict[str, dict[str, float]] = {}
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


def _filtruj_anomalie_godzinowe(rekordy_godziny: list[dict]) -> list[dict]:
    """Odrzuca w danej godzinie czujniki skrajnie odstajace od 6 najblizszych sasiadow."""
    if len(rekordy_godziny) < 7:
        return rekordy_godziny

    xy = np.array(
        [[(r["lon"] - REF_LON) * M_PER_DEG_LON, (r["lat"] - REF_LAT) * M_PER_DEG_LAT] for r in rekordy_godziny],
        dtype=np.float64,
    )
    vals = np.array([r["pm25"] for r in rekordy_godziny], dtype=np.float64)
    tree = cKDTree(xy)

    dobre = []
    for i, r in enumerate(rekordy_godziny):
        _, idxs = tree.query(xy[i], k=min(7, len(rekordy_godziny)))
        sasiady = [vals[j] for j in np.atleast_1d(idxs) if j != i]
        med = float(np.median(sasiady))
        mad = float(np.median(np.abs(np.asarray(sasiady) - med)))
        skala = max(1.4826 * mad, 4.0)
        z = abs(vals[i] - med) / skala
        if z > 3.5 and (vals[i] > 2.3 * med + 12.0 or vals[i] < 0.25 * med - 5.0):
            continue
        dobre.append(r)
    return dobre


def pobierz_historie_treningowa(dni: int = 7, wymus: bool = False) -> dict:
    """Zwraca slownik z wielodniowym zbiorem treningowym (czujniki + CAMS + pogoda) i prognoza 36h."""
    if not wymus and HISTORIA_CACHE.exists():
        wiek_h = (time.time() - HISTORIA_CACHE.stat().st_mtime) / 3600.0
        if wiek_h < 6.0:
            with HISTORIA_CACHE.open("rb") as f:
                dane = pickle.load(f)
            print(
                f"[historia] Wczytano z cache {len(dane['probki'])} probek godzinowych "
                f"({dane['n_dni']} dni, {dane['n_stacji']} stacji)"
            )
            return dane

    stacje = _pobierz_stacje_sds011()
    stacje_by_id = {s["station_id"]: s for s in stacje}
    dzis = datetime.now(timezone.utc).date()
    daty = [(dzis - timedelta(days=d)).isoformat() for d in range(dni + 1, 0, -1)]

    print(f"[historia] Sprawdzanie archiwum Sensor.Community dla {len(stacje)} stacji ({daty[0]}..{daty[-1]})...")
    wzor = _wykryj_wzorzec_archiwum(stacje, daty)

    surowe_godzinowe: list[tuple[int, str, float, float]] = []
    if wzor is not None:
        print(f"[historia] Pobieranie CSV z archiwum ({wzor.split('{date}')[0]}...) w 4 watkach...")
        t0 = time.perf_counter()
        zadania = [(data_s, st) for data_s in daty for st in stacje]
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_pobierz_jeden_csv, wzor, d, st) for d, st in zadania]
            for fut in as_completed(futs):
                surowe_godzinowe.extend(fut.result())
        print(f"[historia] Pobrano {len(surowe_godzinowe)} median godzinowych w {time.perf_counter() - t0:.1f} s")
    else:
        print("[historia] Archiwum zewnetrzne niedostepne - uzywam pomiarow zgromadzonych w tabeli measurements")

    # Dolaczamy tez wszystkie poprawne odczyty z lokalnej bazy measurements (np. z dzisiaj/wczoraj)
    with polacz_z_baza() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT station_id,
                   to_char(date_trunc('hour', measured_at AT TIME ZONE 'UTC'), 'YYYY-MM-DD"T"HH24:00') AS godz,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY pm25) AS pm25,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY pm10) AS pm10
            FROM valid_measurements
            WHERE pm25 >= 1.0 AND pm25 <= 500.0
            GROUP BY 1, 2
            """
        )
        for sid, godz, p25, p10 in cur.fetchall():
            if sid in stacje_by_id:
                surowe_godzinowe.append((int(sid), str(godz), float(p25), float(p10)))

    # Deduplikacja (station_id, godz)
    mapa_pomiarow: dict[tuple[int, str], tuple[float, float]] = {}
    for sid, godz, p25, p10 in surowe_godzinowe:
        mapa_pomiarow[(sid, godz)] = (p25, p10)

    print("[historia] Pobieranie historii i prognozy pogody oraz CAMS z Open-Meteo...")
    aq_map, wx_map = _pobierz_open_meteo_aq_i_pogode(past_days=max(dni + 2, 10), forecast_days=2)

    # Przypisanie kazdej stacji do najblizszego oczka modelu CAMS
    om_xy = np.array(
        [[(lon - REF_LON) * M_PER_DEG_LON, (lat - REF_LAT) * M_PER_DEG_LAT] for lat, lon in PUNKTY_OM],
        dtype=np.float64,
    )
    om_tree = cKDTree(om_xy)
    stacja_do_om: dict[int, int] = {}
    for s in stacje:
        sx = (s["lon"] - REF_LON) * M_PER_DEG_LON
        sy = (s["lat"] - REF_LAT) * M_PER_DEG_LAT
        _, idx = om_tree.query([sx, sy])
        stacja_do_om[s["station_id"]] = int(idx)

    po_godzinie: dict[str, list[dict]] = defaultdict(list)
    for (sid, godz), (p25, p10) in mapa_pomiarow.items():
        om_idx = stacja_do_om[sid]
        if godz not in aq_map[om_idx] or godz not in wx_map:
            continue
        om_p25, om_p10 = aq_map[om_idx][godz]
        wx = wx_map[godz]
        s = stacje_by_id[sid]
        po_godzinie[godz].append({
            "station_id": sid,
            "external_id": s["external_id"],
            "lat": s["lat"],
            "lon": s["lon"],
            "godz_utc": godz,
            "pm25": p25,
            "pm10": p10,
            "om_pm25": om_p25,
            "om_pm10": om_p10,
            **wx,
        })

    probki: list[dict] = []
    odrzucone_godzinowe = 0
    for godz in sorted(po_godzinie.keys()):
        przed = po_godzinie[godz]
        po = _filtruj_anomalie_godzinowe(przed)
        odrzucone_godzinowe += len(przed) - len(po)
        probki.extend(po)

    # Przyszle godziny (prognoza dla biegacza na najblizsze 36h)
    teraz_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00")
    przyszle_godziny = sorted(t for t in wx_map.keys() if t >= teraz_iso)[:36]
    prognoza_wejscie = []
    for t in przyszle_godziny:
        komorki = {}
        for idx, (lat, lon) in enumerate(PUNKTY_OM):
            if t in aq_map[idx]:
                komorki[idx] = {
                    "lat": lat,
                    "lon": lon,
                    "om_pm25": aq_map[idx][t][0],
                    "om_pm10": aq_map[idx][t][1],
                }
        if komorki:
            prognoza_wejscie.append({
                "godz_utc": t,
                "pogoda": wx_map[t],
                "komorki_om": komorki,
            })

    unikalne_dni = len({p["godz_utc"][:10] for p in probki})
    unikalne_stacje = len({p["station_id"] for p in probki})
    wynik = {
        "probki": probki,
        "odrzucone_godzinowe": odrzucone_godzinowe,
        "n_dni": unikalne_dni,
        "n_stacji": unikalne_stacje,
        "punkty_om": PUNKTY_OM,
        "prognoza_wejscie": prognoza_wejscie,
    }

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with HISTORIA_CACHE.open("wb") as f:
        pickle.dump(wynik, f, protocol=pickle.HIGHEST_PROTOCOL)

    print(
        f"[historia] Gotowy zbior treningowy: {len(probki)} probek "
        f"({unikalne_dni} dni, {unikalne_stacje} stacji, odfiltrowano {odrzucone_godzinowe} anomalii)"
    )
    return wynik
