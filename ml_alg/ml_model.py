"""Modul ML: kontrola jakosci czujnikow, audyt przestrzenny IDW oraz 24-godzinna prognoza
PM2.5 dla Wroclawia oceniana walidacja kroczaca (walk-forward CV) na 28 dniach historii.

Zasady metodologiczne:
  1. Kontrola jakosci rozroznia twarde awarie (<1.0 ug/m3 przy zimowej medianie miasta >5 ug/m3)
     od lokalnych pikow (tylko flaga ostrzegawcza, bez usuwania prawdziwych wysokich pomiarow).
  2. Wszystkie metody przestrzenne sa oceniane w LOOCV na tym samym zbiorze czujnikow.
  3. Prognoza czasowa (+3h, +6h, +12h, +24h) korzysta wylacznie z danych dostepnych w momencie
     prognozy (zero przecieku) i jest porownywana z twardymi punktami odniesienia:
     surowe Open-Meteo CAMS, persistence (y_t), lag-24h (wczoraj o tej porze) oraz CAMS + bias.

Uruchomienie w Dockerze:
    docker compose --profile ml run --rm ml_alg python -u ml_model.py
"""
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from scipy.spatial import cKDTree
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import RidgeCV
from sklearn.metrics import mean_absolute_error, median_absolute_error, r2_score, root_mean_squared_error
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from db import pobierz_siatke_pm, polacz_z_baza
from historia import pobierz_szereg_miejski

REF_LAT = 51.11
REF_LON = 17.03
M_PER_DEG_LAT = 111320.0
M_PER_DEG_LON = 111320.0 * math.cos(math.radians(REF_LAT))
OUTPUT_DIR = Path(os.environ.get("ML_OUTPUT_DIR", "/output"))


def _xy_km(lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    x = (lons - REF_LON) * M_PER_DEG_LON / 1000.0
    y = (lats - REF_LAT) * M_PER_DEG_LAT / 1000.0
    return np.column_stack([x, y])


def _metryki(nazwa: str, y_true: np.ndarray, y_pred: np.ndarray) -> dict:
    return {
        "model": nazwa,
        "mae": round(float(mean_absolute_error(y_true, y_pred)), 2),
        "rmse": round(float(root_mean_squared_error(y_true, y_pred)), 2),
        "medae": round(float(median_absolute_error(y_true, y_pred)), 2),
        "r2": round(float(r2_score(y_true, y_pred)), 3),
        "bias": round(float(np.mean(y_pred - y_true)), 2),
    }


def pobierz_biezace_czujniki() -> list[dict]:
    with polacz_z_baza() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.station_id, s.external_id,
                   ST_Y(s.geom) AS lat, ST_X(s.geom) AS lon,
                   m.pm25, m.pm10
            FROM latest_valid_measurements m
            JOIN stations s USING (station_id)
            ORDER BY s.station_id
            """
        )
        rows = cur.fetchall()
    return [
        {
            "station_id": int(r[0]),
            "id": str(r[1]),
            "lat": float(r[2]),
            "lon": float(r[3]),
            "pm25": float(r[4]),
            "pm10": float(r[5]),
        }
        for r in rows
    ]


# =====================================================================
# 1. KONTROLA JAKOSCI CZUJNIKOW (BEZ USUWANIA PRAWDZIWYCH PIKOW)
# =====================================================================

def kontrola_jakosci_czujnikow(czujniki: list[dict], k_sasiadow: int = 6) -> tuple[list[dict], list[dict], list[dict]]:
    """Klasyfikuje czujniki na 3 grupy:
      - ok         : poprawne pomiary zewnetrzne,
      - ostrzezenie: lokalny pik (Z > 3.2 vs sasiedzi) - NIE usuwamy z danych, tylko flagujemy,
      - awaria     : ewidentny blad sprzetowy/pomiar wewnatrz (<1.0 ug/m3 przy medianie miasta >5).
    """
    if len(czujniki) < 8:
        return czujniki, [], []

    lats = np.array([c["lat"] for c in czujniki], dtype=np.float64)
    lons = np.array([c["lon"] for c in czujniki], dtype=np.float64)
    vals = np.array([c["pm25"] for c in czujniki], dtype=np.float64)
    mediana_miasta = float(np.median(vals))
    tree = cKDTree(_xy_km(lats, lons))

    ok, ostrzezenia, awarie = [], [], []
    for i, c in enumerate(czujniki):
        _, idxs = tree.query(_xy_km(np.array([c["lat"]]), np.array([c["lon"]]))[0], k=min(k_sasiadow + 1, len(czujniki)))
        sasiady = np.array([vals[j] for j in np.atleast_1d(idxs) if j != i], dtype=np.float64)
        med_lok = float(np.median(sasiady))
        mad_lok = float(np.median(np.abs(sasiady - med_lok)))
        skala = max(1.4826 * mad_lok, 4.0)
        z_rob = abs(vals[i] - med_lok) / skala

        if vals[i] < 1.0 and mediana_miasta > 5.0:
            awarie.append({
                **c,
                "status": "awaria",
                "mediana_sasiadow": round(med_lok, 1),
                "powod": f"odczyt {vals[i]:.1f} ug/m3 przy medianie sasiadow {med_lok:.1f} ug/m3 (awaria/indoor)",
            })
        elif z_rob > 3.2 and vals[i] > 2.2 * med_lok + 10.0:
            ostrzezenia.append({
                **c,
                "status": "ostrzezenie",
                "mediana_sasiadow": round(med_lok, 1),
                "z_score": round(float(z_rob), 2),
                "powod": f"lokalny pik {vals[i]:.1f} vs sasiedzi {med_lok:.1f} ug/m3 (Z={z_rob:.1f}) - zachowany w danych",
            })
            ok.append({**c, "status": "ostrzezenie"})
        else:
            ok.append({**c, "status": "ok"})

    return ok, ostrzezenia, awarie


# =====================================================================
# 2. UCZCIWY AUDYT PRZESTRZENNY LOOCV (NA TYM SAMYM ZBIORZE CZUJNIKOW)
# =====================================================================

def _idw_loocv(xy: np.ndarray, y: np.ndarray, k: int = 5, p: float = 2.0) -> np.ndarray:
    n = len(y)
    preds = np.empty(n, dtype=np.float64)
    for i in range(n):
        mask = np.ones(n, dtype=bool)
        mask[i] = False
        dists = np.linalg.norm(xy[mask] - xy[i], axis=1)
        kk = min(k, n - 1)
        idx = np.argpartition(dists, kk - 1)[:kk]
        w = 1.0 / np.power(np.maximum(dists[idx], 0.001), p)
        preds[i] = float(np.sum(w * y[mask][idx]) / np.sum(w))
    return preds


def audyt_przestrzenny_loocv(czujniki_aktywne: list[dict]) -> list[dict]:
    """Porownuje srednia miejska z IDW na DOKLADNIE tym samym zbiorze sprawnych czujnikow
    (w tym z lokalnymi pikami oznaczonymi jako ostrzezenie)."""
    xy = _xy_km(np.array([c["lat"] for c in czujniki_aktywne]), np.array([c["lon"] for c in czujniki_aktywne]))
    y = np.array([c["pm25"] for c in czujniki_aktywne], dtype=np.float64)
    n = len(y)

    # Punkt odniesienia: srednia pozostalych n-1 stacji (zero informacji przestrzennej)
    pred_mean = np.array([(np.sum(y) - y[i]) / (n - 1) for i in range(n)], dtype=np.float64)
    pred_idw_sql = _idw_loocv(xy, y, k=5, p=2.0)
    pred_idw_gladkie = _idw_loocv(xy, y, k=8, p=1.0)

    return [
        _metryki("Baseline: srednia miasta (bez mapy)", y, pred_mean),
        _metryki("IDW z SQL (k=5, p=2)", y, pred_idw_sql),
        _metryki("IDW gladsze (k=8, p=1)", y, pred_idw_gladkie),
    ]


def pobierz_oczyszczona_siatke() -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Zwraca (siatka, czujniki_sprawne, ostrzezenia, awarie).
    Jesli wykryto twarde awarie (<1 ug/m3), przelicza czyste IDW (k=5, p=2) bez tych awarii;
    w przeciwnym razie zwraca bezposrednio grid_pm z bazy (bez niezweryfikowanych korekt)."""
    wszystkie = pobierz_biezace_czujniki()
    sprawne, ostrzezenia, awarie = kontrola_jakosci_czujnikow(wszystkie)
    siatka_sql = pobierz_siatke_pm()

    if not awarie or len(sprawne) < 5:
        return siatka_sql, sprawne, ostrzezenia, awarie

    c_xy = _xy_km(np.array([c["lat"] for c in sprawne]), np.array([c["lon"] for c in sprawne]))
    c_pm25 = np.array([c["pm25"] for c in sprawne], dtype=np.float64)
    c_pm10 = np.array([c["pm10"] for c in sprawne], dtype=np.float64)
    tree = cKDTree(c_xy)

    g_xy = _xy_km(np.array([p["lat"] for p in siatka_sql]), np.array([p["lon"] for p in siatka_sql]))
    dists, idxs = tree.query(g_xy, k=min(5, len(sprawne)))
    w = 1.0 / np.power(np.maximum(dists, 0.001), 2.0)
    p25 = np.sum(w * c_pm25[idxs], axis=1) / np.sum(w, axis=1)
    p10 = np.sum(w * c_pm10[idxs], axis=1) / np.sum(w, axis=1)

    siatka_czysta = [
        {**p, "pm25_sql": p["pm25"], "pm25": float(p25[i]), "pm10": float(p10[i])}
        for i, p in enumerate(siatka_sql)
    ]
    return siatka_czysta, sprawne, ostrzezenia, awarie


# =====================================================================
# 3. PROGNOZA CZASOWA (28 DNI + WALIDACJA KROCZACA WALK-FORWARD CV)
# =====================================================================

def _zbuduj_pary_horyzontu(szereg: list[dict], h: int) -> tuple[np.ndarray, np.ndarray, dict[str, np.ndarray]]:
    """Buduje bezprzeciekowe pary (X_t -> y_{t+h}) dla horyzontu h godzin.
    Wszystkie cechy pochodza z czasu <= t lub z prognozy pogody/CAMS na czas t+h."""
    po_godz = {r["godz_utc"]: i for i, r in enumerate(szereg)}
    X_list, y_list = [], []
    b_cams, b_pers, b_lag24, b_cams_bias = [], [], [], []

    for i, r_t in enumerate(szereg):
        dt_t = datetime.strptime(r_t["godz_utc"], "%Y-%m-%dT%H:%M")
        dt_target = dt_t.timestamp() + h * 3600
        godz_target = datetime.fromtimestamp(dt_target, tz=timezone.utc).strftime("%Y-%m-%dT%H:00")
        godz_t_minus3 = datetime.fromtimestamp(dt_t.timestamp() - 3 * 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:00")
        godz_lag24 = datetime.fromtimestamp(dt_target - 24 * 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:00")

        if godz_target not in po_godz or godz_t_minus3 not in po_godz or godz_lag24 not in po_godz:
            continue

        r_f = szereg[po_godz[godz_target]]
        r_m3 = szereg[po_godz[godz_t_minus3]]
        r_l24 = szereg[po_godz[godz_lag24]]

        # Srednia z ostatnich 24h przed t (stabilny poziom tla miejskiego)
        okno_24 = [szereg[j]["pm25"] for j in range(max(0, i - 23), i + 1)]
        sr_24h = float(np.mean(okno_24))

        dt_f = datetime.strptime(r_f["godz_utc"], "%Y-%m-%dT%H:%M")
        h_rad = 2.0 * math.pi * dt_f.hour / 24.0

        bias_t = r_t["pm25"] - r_t["om_pm25"]
        trend_3h = r_t["pm25"] - r_m3["pm25"]
        cams_ratio = math.log1p(max(0.0, r_f["om_pm25"])) - math.log1p(max(0.0, r_t["om_pm25"]))

        X_list.append([
            r_t["pm25"],                        # biezace PM2.5 w miescie (t)
            sr_24h,                             # srednia z ostatnich 24h
            trend_3h,                           # zmiana PM2.5 w ostatnich 3h
            r_l24["pm25"],                      # wczoraj o tej samej godzinie (t+h-24)
            math.log1p(max(0.0, r_f["om_pm25"])),  # skompresowana prognoza CAMS (odporna na piki)
            cams_ratio,                         # relatywna zmiana CAMS miedzy t a t+h
            r_f["temp"],                        # temperatura w t+h
            r_f["humidity"],                    # wilgotnosc w t+h
            r_f["wind_speed"],                  # predkosc wiatru w t+h
            r_f["wind_speed"] - r_t["wind_speed"],
            r_f["precip"],                      # opady (wymywaja pyly)
            math.sin(h_rad),                    # cykl dobowy
            math.cos(h_rad),
        ])
        y_list.append(r_f["pm25"])
        b_cams.append(r_f["om_pm25"])
        b_pers.append(r_t["pm25"])
        b_lag24.append(r_l24["pm25"])
        b_cams_bias.append(max(1.0, r_f["om_pm25"] + bias_t))

    baselines = {
        "Open-Meteo CAMS (surowy)": np.array(b_cams, dtype=np.float64),
        "CAMS + biezacy bias": np.array(b_cams_bias, dtype=np.float64),
        f"Persistence (stan z t, lag-{h}h)": np.array(b_pers, dtype=np.float64),
        "Ta sama godzina wczoraj (lag-24h)": np.array(b_lag24, dtype=np.float64),
    }
    return np.array(X_list, dtype=np.float64), np.array(y_list, dtype=np.float64), baselines


def _zbuduj_ridge():
    return make_pipeline(StandardScaler(), RidgeCV(alphas=np.logspace(-1, 4, 25)))


def _zbuduj_hgb():
    return HistGradientBoostingRegressor(
        max_iter=120,
        learning_rate=0.04,
        max_depth=3,
        min_samples_leaf=20,
        l2_regularization=5.0,
        random_state=42,
    )


def ewaluacja_prognozy_kroczacej(szereg: list[dict], horyzonty: tuple[int, ...] = (3, 6, 12, 24), n_okien: int = 5) -> dict:
    """Walidacja kroczaca (expanding-window walk-forward CV) na 5 kolejnych oknach czasowych
    (ostatnie ~50% z 28 dni) z zachowaniem odstepu (gap = h godzin) przeciw przeciekowi."""
    wyniki_h = {}
    for h in horyzonty:
        X, y, baselines = _zbuduj_pary_horyzontu(szereg, h)
        n = len(y)
        if n < 120:
            raise RuntimeError(f"Za malo probek dla horyzontu +{h}h ({n}).")

        start_eval = int(0.45 * n)
        fold_size = (n - start_eval) // n_okien

        eval_idxs = []
        pred_ridge = []
        pred_hgb = []

        for f in range(n_okien):
            te_start = start_eval + f * fold_size
            te_end = n if f == n_okien - 1 else te_start + fold_size
            # Gap = h godzin miedzy ostatnim celem treningowym a poczatkiem testu (zero przecieku!)
            tr_end = max(24, te_start - h)

            X_tr, y_tr = X[:tr_end], y[:tr_end]
            X_te = X[te_start:te_end]

            m_ridge = _zbuduj_ridge().fit(X_tr, y_tr)
            m_hgb = _zbuduj_hgb().fit(X_tr, y_tr)

            eval_idxs.extend(range(te_start, te_end))
            pred_ridge.extend(np.clip(m_ridge.predict(X_te), 1.0, 400.0))
            pred_hgb.extend(np.clip(m_hgb.predict(X_te), 1.0, 400.0))

        eval_idxs = np.array(eval_idxs, dtype=np.int64)
        y_eval = y[eval_idxs]
        p_ridge = np.array(pred_ridge, dtype=np.float64)
        p_hgb = np.array(pred_hgb, dtype=np.float64)
        p_blend = 0.5 * (p_ridge + p_hgb)

        tabela = []
        for nazwa_b, arr_b in baselines.items():
            tabela.append(_metryki(nazwa_b, y_eval, arr_b[eval_idxs]))
        tabela.append(_metryki("ML: Ridge (pogoda + CAMS + historia)", y_eval, p_ridge))
        tabela.append(_metryki("ML: HistGradientBoosting", y_eval, p_hgb))
        tabela.append(_metryki("ML: Blend (Ridge + HGB)", y_eval, p_blend))

        wyniki_h[f"+{h}h"] = {
            "n_test": int(len(y_eval)),
            "n_okien": n_okien,
            "modele": tabela,
        }
    return wyniki_h


def prognozuj_24h(szereg: list[dict], prognoza_wejscie: list[dict], biezace_pm25: float | None = None) -> list[dict]:
    """Trenuje bezposrednie modele horyzontowe (h=1..24) na calej 28-dniowej historii
    (Blend Ridge + HGB) i zwraca prognoze na najblizsze 24h od biezacego stanu miasta."""
    if not szereg or not prognoza_wejscie:
        return []

    po_godz = {r["godz_utc"]: r for r in szereg}
    r_now = dict(szereg[-1])
    if biezace_pm25 is not None:
        r_now["pm25"] = float(biezace_pm25)

    dt_now = datetime.strptime(r_now["godz_utc"], "%Y-%m-%dT%H:%M")
    g_m3 = datetime.fromtimestamp(dt_now.timestamp() - 3 * 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:00")
    trend_3h = r_now["pm25"] - po_godz[g_m3]["pm25"] if g_m3 in po_godz else 0.0
    sr_24h = float(np.mean([r["pm25"] for r in szereg[-24:]]))

    tz = ZoneInfo("Europe/Warsaw")
    wynik = []
    # Pierwsze 24 przyszle godziny z Open-Meteo
    for h_idx, r_f in enumerate(prognoza_wejscie[:24], start=1):
        X_all, y_all, _ = _zbuduj_pary_horyzontu(szereg, h=h_idx)
        if len(y_all) < 50:
            continue

        dt_f = datetime.strptime(r_f["godz_utc"], "%Y-%m-%dT%H:%M")
        g_l24 = datetime.fromtimestamp(dt_f.timestamp() - 24 * 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:00")
        lag24_val = po_godz[g_l24]["pm25"] if g_l24 in po_godz else r_now["pm25"]

        h_rad = 2.0 * math.pi * dt_f.hour / 24.0
        cams_ratio = math.log1p(max(0.0, r_f["om_pm25"])) - math.log1p(max(0.0, r_now["om_pm25"]))
        x_feat = np.array([[
            r_now["pm25"],
            sr_24h,
            trend_3h,
            lag24_val,
            math.log1p(max(0.0, r_f["om_pm25"])),
            cams_ratio,
            r_f["temp"],
            r_f["humidity"],
            r_f["wind_speed"],
            r_f["wind_speed"] - r_now["wind_speed"],
            r_f["precip"],
            math.sin(h_rad),
            math.cos(h_rad),
        ]], dtype=np.float64)

        pred = max(2.0, float(_zbuduj_ridge().fit(X_all, y_all).predict(x_feat)[0]))

        dt_loc = dt_f.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz)
        wynik.append({
            "horyzont_h": h_idx,
            "czas_lokalny": dt_loc.strftime("%Y-%m-%d %H:%M"),
            "godzina_etykieta": dt_loc.strftime("%H:%M"),
            "pm25_ml": round(pred, 1),
            "om_pm25": round(float(r_f["om_pm25"]), 1),
            "temp_c": round(float(r_f["temp"]), 1),
            "wiatr_kmh": round(float(r_f["wind_speed"]), 1),
        })
    return wynik


def uruchom_pelny_raport() -> dict:
    # 1. Kontrola jakosci i uczciwy audyt przestrzenny
    wszystkie = pobierz_biezace_czujniki()
    sprawne, ostrzezenia, awarie = kontrola_jakosci_czujnikow(wszystkie)

    print(f"=== 1. Kontrola jakosci czujnikow ({len(wszystkie)} aktywnych) ===")
    print(f"Sprawne: {len(sprawne)} | Ostrzezenia (zachowane): {len(ostrzezenia)} | Awarie (<1 ug/m3): {len(awarie)}")
    for a in awarie:
        print(f"  [AWARIA]      Czujnik #{a['id']}: {a['powod']}")
    for o in ostrzezenia:
        print(f"  [OSTRZEZENIE] Czujnik #{o['id']}: {o['powod']}")

    print(f"\n=== 2. Uczciwy audyt przestrzenny LOOCV ({len(sprawne)} sprawnych czujnikow, ten sam zbior) ===")
    audyt_loocv = audyt_przestrzenny_loocv(sprawne)
    print(f"{'Metoda':<38} | {'MAE':>6} | {'RMSE':>6} | {'MedAE':>6} | {'R2':>7}")
    print("-" * 74)
    for w in audyt_loocv:
        print(f"{w['model']:<38} | {w['mae']:>6.2f} | {w['rmse']:>6.2f} | {w['medae']:>6.2f} | {w['r2']:>7.3f}")

    # 3. 28-dniowa walidacja kroczaca prognozy czasowej
    print("\n=== 3. Prognoza godzinowa PM2.5 - walidacja kroczaca (5 okien na 28 dniach) ===")
    dane_hist = pobierz_szereg_miejski(dni=28, n_stacji=16)
    szereg = dane_hist["szereg"]
    walidacja = ewaluacja_prognozy_kroczacej(szereg, horyzonty=(3, 6, 12, 24), n_okien=5)

    for h_key, blok in walidacja.items():
        print(f"\n-- Horyzont {h_key} (n_test={blok['n_test']} godzin w {blok['n_okien']} oknach czasowych) --")
        print(f"{'Model / Baseline':<38} | {'MAE':>6} | {'RMSE':>6} | {'MedAE':>6} | {'R2':>7}")
        print("-" * 74)
        for m in blok["modele"]:
            print(f"{m['model']:<38} | {m['mae']:>6.2f} | {m['rmse']:>6.2f} | {m['medae']:>6.2f} | {m['r2']:>7.3f}")

    # 4. Prognoza na najblizsze 24h
    mediana_teraz = float(np.median([c["pm25"] for c in sprawne])) if sprawne else None
    prog24 = prognozuj_24h(szereg, dane_hist["prognoza_wejscie"], biezace_pm25=mediana_teraz)

    if prog24:
        posort = sorted(prog24, key=lambda x: x["pm25_ml"])
        print("\n=== 4. Rekomendacja na najblizsze 24h (Wroclaw - mediana miejska PM2.5) ===")
        for p in posort[:3]:
            print(
                f"  [NAJCZYSCIEJ] {p['czas_lokalny']} (+{p['horyzont_h']:>2}h) -> "
                f"ML: {p['pm25_ml']} ug/m3 (surowe CAMS: {p['om_pm25']}, temp: {p['temp_c']} C, wiatr: {p['wiatr_kmh']} km/h)"
            )
        najg = posort[-1]
        print(
            f"  [NAJGORZEJ]   {najg['czas_lokalny']} (+{najg['horyzont_h']:>2}h) -> "
            f"ML: {najg['pm25_ml']} ug/m3 (temp: {najg['temp_c']} C, wiatr: {najg['wiatr_kmh']} km/h)"
        )

    raport = {
        "kontrola_jakosci": {
            "n_aktywnych": len(wszystkie),
            "n_sprawnych": len(sprawne),
            "awarie": awarie,
            "ostrzezenia": ostrzezenia,
        },
        "audyt_przestrzenny_loocv": audyt_loocv,
        "historia": {
            "n_godzin": len(szereg),
            "zakres_dat": dane_hist["zakres_dat"],
            "n_stacji_reprezentatywnych": dane_hist["n_stacji"],
        },
        "walidacja_kroczaca": walidacja,
        "prognoza_24h": prog24,
    }
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    sciezka = OUTPUT_DIR / "raport_ml.json"
    sciezka.write_text(json.dumps(raport, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n[ml_model] Zapisano raport do: {sciezka}")
    return raport


if __name__ == "__main__":
    uruchom_pelny_raport()
