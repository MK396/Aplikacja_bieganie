"""Pelny potok ML dla aplikacji biegowej (Wroclaw):

Filar 1 - Detekcja anomalii przestrzennych czujnikow (usuwa zepsute czujniki np. 0.1 ug/m3
          oraz skrajne punktowe kominy, ktorych prosty warunek SQL nie wylapuje).
Filar 2 - Interpolacja przestrzenna: Kriging (Gaussian Process z jadrem Matern) + cechy
          zagospodarowania terenu z OSM (Land-Use Regression) vs klasyczne IDW.
Filar 3 - Czasowo-przestrzenny model prognostyczny (HistGradientBoostingRegressor) uczony
          na tysiacach probek godzinowych (archiwum Sensor.Community + pogoda Open-Meteo
          + CAMS + cechy zabudowy i zieleni OSM) -> prognoza 24h "kiedy najlepiej pobiegac".

Uruchomienie w Dockerze:
    docker compose --profile ml run --rm ml_alg python -u ml_model.py
"""
import json
import math
import os
import warnings
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from scipy.spatial import cKDTree
from sklearn.ensemble import HistGradientBoostingRegressor, RandomForestRegressor
from sklearn.exceptions import ConvergenceWarning
from sklearn.gaussian_process import GaussianProcessRegressor
from sklearn.gaussian_process.kernels import ConstantKernel, Matern, WhiteKernel
from sklearn.inspection import permutation_importance
from sklearn.linear_model import LinearRegression, RidgeCV
from sklearn.metrics import mean_absolute_error, median_absolute_error, r2_score, root_mean_squared_error
from sklearn.model_selection import GroupKFold, LeaveOneOut
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from cechy_osm import NAZWY_CECH_OSM, oblicz_cechy_osm
from db import pobierz_siatke_pm, polacz_z_baza
from historia import PUNKTY_OM, pobierz_historie_treningowa

warnings.filterwarnings("ignore", category=ConvergenceWarning)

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


def pobierz_czujniki_z_tlem() -> list[dict]:
    """Pobiera aktualne czujniki z latest_valid_measurements wraz z najblizszym tlem CAMS."""
    with polacz_z_baza() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.station_id,
                   s.external_id,
                   ST_Y(s.geom) AS lat,
                   ST_X(s.geom) AS lon,
                   m.pm25,
                   m.pm10,
                   bg.pm25 AS bg_pm25
            FROM latest_valid_measurements m
            JOIN stations s USING (station_id)
            LEFT JOIN LATERAL (
                SELECT lb.pm25
                FROM latest_background lb
                JOIN background_points bp USING (point_id)
                ORDER BY s.geom_2180 <-> bp.geom_2180
                LIMIT 1
            ) bg ON true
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
            "bg_pm25": float(r[6]) if r[6] is not None else None,
        }
        for r in rows
    ]


# =====================================================================
# FILAR 1: DETEKCJA ANOMALII PRZESTRZENNYCH CZUJNIKOW
# =====================================================================

def filtruj_anomalie_czujnikow(czujniki: list[dict], k_sasiadow: int = 6) -> tuple[list[dict], list[dict]]:
    """Wykrywa zepsute czujniki (np. 0.1 ug/m3 zima) oraz lokalne anomalie kominowe
    za pomoca odpornego przestrzennego Z-score (mediana + MAD k najblizszych sasiadow)."""
    if len(czujniki) < 8:
        return czujniki, []

    lats = np.array([c["lat"] for c in czujniki], dtype=np.float64)
    lons = np.array([c["lon"] for c in czujniki], dtype=np.float64)
    vals = np.array([c["pm25"] for c in czujniki], dtype=np.float64)
    mediana_miasta = float(np.median(vals))

    xy = _xy_km(lats, lons)
    tree = cKDTree(xy)

    poprawne = []
    odrzucone = []
    for i, c in enumerate(czujniki):
        _, idxs = tree.query(xy[i], k=min(k_sasiadow + 1, len(czujniki)))
        sasiady = np.array([vals[j] for j in np.atleast_1d(idxs) if j != i], dtype=np.float64)
        med_lok = float(np.median(sasiady))
        mad_lok = float(np.median(np.abs(sasiady - med_lok)))
        skala = max(1.4826 * mad_lok, 4.0)
        z_rob = abs(vals[i] - med_lok) / skala

        powod = None
        if vals[i] < 1.0 and mediana_miasta > 5.0:
            powod = f"awaria czujnika / pomiar wewnatrz (odczyt {vals[i]:.1f} przy medianie sasiadow {med_lok:.1f} ug/m3)"
        elif z_rob > 3.2 and vals[i] > 2.2 * med_lok + 10.0:
            powod = f"punktowa anomalia dymowa Z={z_rob:.1f} (odczyt {vals[i]:.1f} vs sasiedzi {med_lok:.1f} ug/m3)"
        elif z_rob > 3.2 and vals[i] < 0.25 * med_lok - 5.0:
            powod = f"zanizony odczyt Z={z_rob:.1f} (odczyt {vals[i]:.1f} vs sasiedzi {med_lok:.1f} ug/m3)"

        if powod is not None:
            odrzucone.append({
                **c,
                "mediana_sasiadow": round(med_lok, 1),
                "z_score": round(float(z_rob), 2),
                "powod": powod,
            })
        else:
            poprawne.append(c)

    return poprawne, odrzucone


# =====================================================================
# FILAR 2: INTERPOLACJA PRZESTRZENNA (KRIGING + CECHY OSM vs IDW)
# =====================================================================

def _idw_predict_one(xy_train: np.ndarray, y_train: np.ndarray, pt: np.ndarray, k: int = 5, p: float = 2.0) -> float:
    dists = np.linalg.norm(xy_train - pt, axis=1)
    kk = min(k, len(y_train))
    idx = np.argpartition(dists, kk - 1)[:kk]
    w = 1.0 / np.power(np.maximum(dists[idx], 0.001), p)
    return float(np.sum(w * y_train[idx]) / np.sum(w))


def _idw_loocv(xy: np.ndarray, y: np.ndarray, k: int = 5, p: float = 2.0) -> np.ndarray:
    n = len(y)
    preds = np.empty(n, dtype=np.float64)
    for i in range(n):
        mask = np.ones(n, dtype=bool)
        mask[i] = False
        preds[i] = _idw_predict_one(xy[mask], y[mask], xy[i], k=k, p=p)
    return preds


def _zbuduj_kriging() -> GaussianProcessRegressor:
    kernel = ConstantKernel(1.0, (0.1, 20.0)) * Matern(length_scale=3.0, length_scale_bounds=(0.6, 20.0), nu=1.5) + WhiteKernel(
        noise_level=0.25, noise_level_bounds=(0.02, 5.0)
    )
    return GaussianProcessRegressor(kernel=kernel, normalize_y=True, n_restarts_optimizer=2, random_state=42)


def ewaluacja_przestrzenna_loocv(wszystkie: list[dict], poprawne: list[dict]) -> list[dict]:
    """Porownuje IDW (przed i po filtrze anomalii) z Krigingiem (Gaussian Process) i hybryda OSM LUR."""
    wyniki = []

    # 0. Pokazanie jak surowe (nieoczyszczone) czujniki psuja klasyczne IDW w SQL
    xy_all = _xy_km(np.array([c["lat"] for c in wszystkie]), np.array([c["lon"] for c in wszystkie]))
    y_all = np.array([c["pm25"] for c in wszystkie], dtype=np.float64)
    pred_raw = _idw_loocv(xy_all, y_all, k=5, p=2.0)
    wyniki.append(_metryki("IDW (k=5, p=2) - SUROWE czujniki (bez filtra ML)", y_all, pred_raw))

    # Od tego miejsca uczciwe porownanie metod na oczyszczonym zbiorze czujnikow zewnetrznych
    lats = np.array([c["lat"] for c in poprawne], dtype=np.float64)
    lons = np.array([c["lon"] for c in poprawne], dtype=np.float64)
    y = np.array([c["pm25"] for c in poprawne], dtype=np.float64)
    bg = np.array([c["bg_pm25"] if c["bg_pm25"] is not None else np.nan for c in poprawne], dtype=np.float64)
    bg_filled = np.where(np.isnan(bg), float(np.nanmean(y)), bg)
    xy = _xy_km(lats, lons)
    cechy_osm = oblicz_cechy_osm(lats, lons)

    # 1. IDW bazowe z SQL (k=5, p=2) po filtrze anomalii
    pred_idw5 = _idw_loocv(xy, y, k=5, p=2.0)
    wyniki.append(_metryki("IDW bazowe (k=5, p=2) - po filtrze anomalii", y, pred_idw5))

    # 2. Dostrojone IDW
    best_mae = float("inf")
    best_pred = pred_idw5
    best_kp = (5, 2.0)
    for k in (4, 6, 8, 10):
        for p in (1.0, 1.5, 2.0):
            pr = _idw_loocv(xy, y, k=k, p=p)
            m = float(mean_absolute_error(y, pr))
            if m < best_mae:
                best_mae = m
                best_pred = pr
                best_kp = (k, p)
    wyniki.append(_metryki(f"IDW dostrojone (k={best_kp[0]}, p={best_kp[1]:g})", y, best_pred))

    # 3. Kriging (Gaussian Process z jadrem Matern)
    loo = LeaveOneOut()
    pred_gp = np.empty(len(y), dtype=np.float64)
    for tr, te in loo.split(xy):
        gp = _zbuduj_kriging()
        gp.fit(xy[tr], y[tr])
        pred_gp[te[0]] = float(gp.predict(xy[te])[0])
    wyniki.append(_metryki("Kriging / Gaussian Process (Matern)", y, pred_gp))

    # 4. Hybrydowy model LUR (Kriging + Cechy OSM + Open-Meteo) bez przecieku (zagniezdzony w LOOCV)
    pred_lur = np.empty(len(y), dtype=np.float64)
    for tr, te in loo.split(xy):
        # cecha sasiedztwa dla zbioru treningowego i punktu testowego
        idw_tr = _idw_loocv(xy[tr], y[tr], k=6, p=1.5)
        idw_te = _idw_predict_one(xy[tr], y[tr], xy[te[0]], k=6, p=1.5)

        gp = _zbuduj_kriging()
        gp.fit(xy[tr], y[tr])
        gp_tr = _idw_loocv(xy[tr], y[tr], k=8, p=1.0)
        gp_te = float(gp.predict(xy[te])[0])

        X_tr = np.column_stack([0.5 * (idw_tr + gp_tr), bg_filled[tr], cechy_osm[tr]])
        X_te = np.column_stack([[0.5 * (idw_te + gp_te)], [bg_filled[te[0]]], cechy_osm[te]])

        model_lur = make_pipeline(StandardScaler(), RidgeCV(alphas=np.logspace(-1, 3, 15)))
        model_lur.fit(X_tr, y[tr])
        pred_lur[te[0]] = float(model_lur.predict(X_te)[0])

    wyniki.append(_metryki("Hybryda ML: Kriging + OSM LUR + CAMS", y, pred_lur))
    return wyniki


def oszacuj_siatke_ml() -> tuple[list[dict], list[dict], list[dict]]:
    """Zwraca (siatka_ml, poprawne_czujniki, odrzucone_czujniki).
    Wylicza oczyszczone z anomalii pole PM2.5 metoda dostrojonego IDW (k=8, p=1) + korekta cech OSM."""
    surowe_cz = pobierz_czujniki_z_tlem()
    poprawne, odrzucone = filtruj_anomalie_czujnikow(surowe_cz)
    siatka_baza = pobierz_siatke_pm()

    if len(poprawne) < 6:
        return siatka_baza, poprawne, odrzucone

    c_lats = np.array([c["lat"] for c in poprawne], dtype=np.float64)
    c_lons = np.array([c["lon"] for c in poprawne], dtype=np.float64)
    c_xy = _xy_km(c_lats, c_lons)
    c_pm25 = np.array([c["pm25"] for c in poprawne], dtype=np.float64)
    c_pm10 = np.array([c["pm10"] for c in poprawne], dtype=np.float64)

    # Lekka korekta LUR (wplyw arterii vs zieleni na rezyduum dostrojonego IDW k=8, p=1)
    c_osm = oblicz_cechy_osm(c_lats, c_lons)
    oof_idw = _idw_loocv(c_xy, c_pm25, k=8, p=1.0)
    lur_res = make_pipeline(StandardScaler(), RidgeCV(alphas=np.logspace(0, 3, 10)))
    lur_res.fit(c_osm, c_pm25 - oof_idw)

    g_lats = np.array([p["lat"] for p in siatka_baza], dtype=np.float64)
    g_lons = np.array([p["lon"] for p in siatka_baza], dtype=np.float64)
    g_xy = _xy_km(g_lats, g_lons)
    g_osm = oblicz_cechy_osm(g_lats, g_lons)

    tree = cKDTree(c_xy)
    kk = min(8, len(poprawne))
    dists, idxs = tree.query(g_xy, k=kk)
    w = 1.0 / np.maximum(dists, 0.001)  # p = 1.0 (najlepsze MAE w LOOCV)
    pred25 = np.sum(w * c_pm25[idxs], axis=1) / np.sum(w, axis=1)
    pred10 = np.sum(w * c_pm10[idxs], axis=1) / np.sum(w, axis=1)
    dmin_km = dists[:, 0]

    korekta_osm = np.clip(lur_res.predict(g_osm), -3.5, 3.5)
    final25 = np.clip(pred25 + 0.4 * korekta_osm, 2.0, 250.0)
    final10 = np.maximum(np.clip(pred10 + 0.4 * korekta_osm, 3.0, 400.0), final25)
    niepewnosc = np.clip((dmin_km - 0.8) / 4.2, 0.0, 1.0)

    siatka_ml = []
    for i, p in enumerate(siatka_baza):
        siatka_ml.append({
            **p,
            "pm25_sql": p["pm25"],
            "pm25": float(final25[i]),
            "pm10": float(final10[i]),
            "bg_weight": float(niepewnosc[i]),
        })
    return siatka_ml, poprawne, odrzucone


# =====================================================================
# FILAR 3: CZASOWO-PRZESTRZENNY MODEL PROGNOSTYCZNY (7 DNI + POGODA + OSM)
# =====================================================================

NAZWY_CECH_CZASOWYCH = [
    "om_pm25",
    "om_pm10",
    "temp_c",
    "humidity_pct",
    "wind_speed_kmh",
    "wind_sin",
    "wind_cos",
    "pressure_hpa",
    "precip_mm",
    "om_x_humidity",
    "hour_sin",
    "hour_cos",
    "is_weekend",
    *NAZWY_CECH_OSM,
    "lat",
    "lon",
]


def _wiersz_cech(
    om_pm25: float,
    om_pm10: float,
    wx: dict,
    godz_iso: str,
    osm_vec: np.ndarray,
    lat: float,
    lon: float,
) -> list[float]:
    dt = datetime.strptime(godz_iso, "%Y-%m-%dT%H:%M")
    h_rad = 2.0 * math.pi * dt.hour / 24.0
    w_rad = math.radians(wx["wind_dir"])
    is_wknd = 1.0 if dt.weekday() >= 5 else 0.0
    return [
        om_pm25,
        om_pm10,
        wx["temp"],
        wx["humidity"],
        wx["wind_speed"],
        math.sin(w_rad),
        math.cos(w_rad),
        wx["pressure"],
        wx["precip"],
        om_pm25 * (wx["humidity"] / 100.0),
        math.sin(h_rad),
        math.cos(h_rad),
        is_wknd,
        float(osm_vec[0]),
        float(osm_vec[1]),
        float(osm_vec[2]),
        float(osm_vec[3]),
        float(osm_vec[4]),
        lat,
        lon,
    ]


def trenuj_i_ocen_model_czasowy(
    lat_cel: float = 51.1094,
    lon_cel: float = 17.0598,
    aktualne_pm25_cel: float | None = None,
) -> dict:
    """Trenuje model czasowo-przestrzenny na tysiacach probek godzinowych i generuje prognoze 24h."""
    hist = pobierz_historie_treningowa(dni=7)
    probki = hist["probki"]
    if len(probki) < 100:
        raise RuntimeError(f"Za malo probek historycznych do treningu ({len(probki)}).")

    # Obliczenie cech OSM raz na unikalna stacje
    unikalne_stacje: dict[int, tuple[float, float]] = {}
    for p in probki:
        unikalne_stacje[p["station_id"]] = (p["lat"], p["lon"])
    sids = sorted(unikalne_stacje.keys())
    s_lats = np.array([unikalne_stacje[s][0] for s in sids], dtype=np.float64)
    s_lons = np.array([unikalne_stacje[s][1] for s in sids], dtype=np.float64)
    s_osm = oblicz_cechy_osm(s_lats, s_lons)
    osm_by_sid = {sid: s_osm[i] for i, sid in enumerate(sids)}

    # Sortowanie chronologiczne pod uczciwy podzial czasowy (przeszlosc -> przyszlosc)
    probki_sort = sorted(probki, key=lambda r: (r["godz_utc"], r["station_id"]))
    X = np.array(
        [
            _wiersz_cech(
                p["om_pm25"],
                p["om_pm10"],
                p,
                p["godz_utc"],
                osm_by_sid[p["station_id"]],
                p["lat"],
                p["lon"],
            )
            for p in probki_sort
        ],
        dtype=np.float64,
    )
    y = np.array([p["pm25"] for p in probki_sort], dtype=np.float64)
    groups = np.array([p["station_id"] for p in probki_sort], dtype=np.int64)
    om_raw = X[:, 0]

    # --- A. WALIDACJA CZASOWA (pierwsze 80% godzin -> prognoza na ostatnie 20% godzin) ---
    unikalne_godz = sorted({p["godz_utc"] for p in probki_sort})
    prog_godz = unikalne_godz[int(0.8 * len(unikalne_godz))]
    tr_mask = np.array([p["godz_utc"] < prog_godz for p in probki_sort])
    te_mask = ~tr_mask

    X_tr, y_tr = X[tr_mask], y[tr_mask]
    X_te, y_te = X[te_mask], y[te_mask]

    wyniki_czasowe = []
    wyniki_czasowe.append(_metryki("Open-Meteo CAMS (surowy, bez ML)", y_te, om_raw[te_mask]))

    lr_om = LinearRegression().fit(om_raw[tr_mask].reshape(-1, 1), y_tr)
    wyniki_czasowe.append(
        _metryki("Open-Meteo + regresja liniowa", y_te, lr_om.predict(om_raw[te_mask].reshape(-1, 1)))
    )

    ridge = make_pipeline(StandardScaler(), RidgeCV(alphas=np.logspace(-1, 3, 15)))
    ridge.fit(X_tr, y_tr)
    wyniki_czasowe.append(_metryki("Ridge Regression (pogoda + CAMS + OSM)", y_te, ridge.predict(X_te)))

    rf = RandomForestRegressor(n_estimators=160, max_depth=10, min_samples_leaf=6, n_jobs=-1, random_state=42)
    rf.fit(X_tr, y_tr)
    wyniki_czasowe.append(_metryki("RandomForest (pogoda + CAMS + OSM)", y_te, rf.predict(X_te)))

    gbdt = HistGradientBoostingRegressor(
        max_iter=180, learning_rate=0.05, max_depth=6, min_samples_leaf=20, l2_regularization=2.0, random_state=42
    )
    gbdt.fit(X_tr, y_tr)
    pred_gbdt_te = gbdt.predict(X_te)
    wyniki_czasowe.append(_metryki("HistGradientBoosting (pogoda + CAMS + OSM)", y_te, pred_gbdt_te))

    # Waznosc cech na zbiorze testowym (przyszlosci)
    imp = permutation_importance(gbdt, X_te, y_te, n_repeats=5, random_state=42)
    ranking_cech = sorted(
        zip(NAZWY_CECH_CZASOWYCH, imp.importances_mean),
        key=lambda x: x[1],
        reverse=True,
    )
    top_cechy = [{"cecha": nazwa, "waznosc": round(float(max(w, 0.0)), 3)} for nazwa, w in ranking_cech[:7]]

    # --- B. WALIDACJA PRZESTRZENNO-CZASOWA (GroupKFold po stacjach - nieznane miejsca) ---
    gkf = GroupKFold(n_splits=min(5, len(sids)))
    oof_gbdt = np.empty_like(y)
    for g_tr, g_te in gkf.split(X, y, groups):
        m_g = HistGradientBoostingRegressor(
            max_iter=180, learning_rate=0.05, max_depth=6, min_samples_leaf=20, l2_regularization=2.0, random_state=42
        )
        m_g.fit(X[g_tr], y[g_tr])
        oof_gbdt[g_te] = m_g.predict(X[g_te])

    wyniki_group = [
        _metryki("Open-Meteo CAMS (caly tydzien)", y, om_raw),
        _metryki("HistGradientBoosting (5-fold GroupCV po stacjach)", y, oof_gbdt),
    ]

    # --- C. TRENING FINALNEGO MODELU NA 100% HISTORII + PROGNOZA 24H DLA BIEGACZA ---
    gbdt_full = HistGradientBoostingRegressor(
        max_iter=200, learning_rate=0.05, max_depth=6, min_samples_leaf=20, l2_regularization=2.0, random_state=42
    )
    gbdt_full.fit(X, y)

    osm_cel = oblicz_cechy_osm(np.array([lat_cel]), np.array([lon_cel]))[0]
    om_xy = _xy_km(np.array([lat for lat, _ in PUNKTY_OM]), np.array([lon for _, lon in PUNKTY_OM]))
    cel_xy = _xy_km(np.array([lat_cel]), np.array([lon_cel]))[0]
    om_idx_cel = int(np.argmin(np.linalg.norm(om_xy - cel_xy, axis=1)))

    tz = ZoneInfo("Europe/Warsaw")
    prognoza_24h = []
    wejscie = hist["prognoza_wejscie"][:24]

    # Kotwiczenie krotkoterminowe (pierwsze godziny plynnie przechodza z biezacego pomiaru)
    rezyduum_start = 0.0
    if wejscie and aktualne_pm25_cel is not None and om_idx_cel in wejscie[0]["komorki_om"]:
        k0 = wejscie[0]["komorki_om"][om_idx_cel]
        x0 = np.array(
            [_wiersz_cech(k0["om_pm25"], k0["om_pm10"], wejscie[0]["pogoda"], wejscie[0]["godz_utc"], osm_cel, lat_cel, lon_cel)]
        )
        rezyduum_start = float(aktualne_pm25_cel - gbdt_full.predict(x0)[0])

    for h_offset, element in enumerate(wejscie):
        if om_idx_cel not in element["komorki_om"]:
            continue
        kom = element["komorki_om"][om_idx_cel]
        wx = element["pogoda"]
        x_f = np.array(
            [_wiersz_cech(kom["om_pm25"], kom["om_pm10"], wx, element["godz_utc"], osm_cel, lat_cel, lon_cel)]
        )
        surowa_pred = float(gbdt_full.predict(x_f)[0])
        korekta_chwili = rezyduum_start * math.exp(-h_offset / 5.0)
        pm25_ml = max(2.0, surowa_pred + korekta_chwili)

        dt_utc = datetime.strptime(element["godz_utc"], "%Y-%m-%dT%H:%M").replace(tzinfo=ZoneInfo("UTC"))
        prognoza_24h.append({
            "czas_lokalny": dt_utc.astimezone(tz).strftime("%Y-%m-%d %H:%M"),
            "godzina_etykieta": dt_utc.astimezone(tz).strftime("%H:%M"),
            "pm25_ml": round(pm25_ml, 1),
            "om_pm25": round(float(kom["om_pm25"]), 1),
            "temp_c": round(wx["temp"], 1),
            "wiatr_kmh": round(wx["wind_speed"], 1),
        })

    return {
        "n_probek": len(probki_sort),
        "n_dni": hist["n_dni"],
        "n_stacji": hist["n_stacji"],
        "odrzucone_anomalie_godzinowe": hist["odrzucone_godzinowe"],
        "walidacja_czasowa": wyniki_czasowe,
        "walidacja_group_cv": wyniki_group,
        "top_cechy": top_cechy,
        "prognoza_24h": prognoza_24h,
    }


def uruchom_pelny_raport() -> dict:
    siatka_ml, poprawne, odrzucone = oszacuj_siatke_ml()
    wszystkie = poprawne + [{k: c[k] for k in ("station_id", "id", "lat", "lon", "pm25", "pm10", "bg_pm25")} for c in odrzucone]

    print(f"=== FILAR 1: Filtr anomalii przestrzennych czujnikow ({len(wszystkie)} aktywnych stacji) ===")
    print(f"Zakwalifikowano poprawnych: {len(poprawne)} | Odrzucono anomalii: {len(odrzucone)}")
    for o in odrzucone:
        print(f"  [ODRZUCONO] Czujnik #{o['id']} ({o['lat']:.4f}, {o['lon']:.4f}): {o['powod']}")

    print("\n=== FILAR 2: Interpolacja przestrzenna (LOOCV) - wplyw filtra i cech OSM ===")
    loocv_wyniki = ewaluacja_przestrzenna_loocv(wszystkie, poprawne)
    print(f"{'Model':<48} | {'MAE':>6} | {'RMSE':>6} | {'MedAE':>6} | {'R2':>6}")
    print("-" * 82)
    for w in loocv_wyniki:
        print(f"{w['model']:<48} | {w['mae']:>6.2f} | {w['rmse']:>6.2f} | {w['medae']:>6.2f} | {w['r2']:>6.3f}")

    # Aktualne ML PM2.5 pod WIT PWr do plynnego zakotwiczenia prognozy
    g_xy = _xy_km(np.array([p["lat"] for p in siatka_ml]), np.array([p["lon"] for p in siatka_ml]))
    wit_xy = _xy_km(np.array([51.1094]), np.array([17.0598]))[0]
    wit_pm25 = siatka_ml[int(np.argmin(np.linalg.norm(g_xy - wit_xy, axis=1)))]["pm25"]

    print("\n=== FILAR 3: Czasowo-przestrzenny model prognostyczny (Historia + Pogoda + OSM) ===")
    wynik_czasowy = trenuj_i_ocen_model_czasowy(51.1094, 17.0598, aktualne_pm25_cel=wit_pm25)
    print(
        f"Zbior treningowy: {wynik_czasowy['n_probek']} probek godzinowych "
        f"({wynik_czasowy['n_dni']} dni, {wynik_czasowy['n_stacji']} stacji)"
    )

    print("\n-- A. Walidacja czasowa (prognoza na przyszle godziny - zbior testowy 20%) --")
    print(f"{'Model':<44} | {'MAE':>6} | {'RMSE':>6} | {'MedAE':>6} | {'R2':>6}")
    print("-" * 78)
    for w in wynik_czasowy["walidacja_czasowa"]:
        print(f"{w['model']:<44} | {w['mae']:>6.2f} | {w['rmse']:>6.2f} | {w['medae']:>6.2f} | {w['r2']:>6.3f}")

    print("\n-- B. Walidacja w nieznanych lokalizacjach (5-fold GroupCV po stacjach) --")
    for w in wynik_czasowy["walidacja_group_cv"]:
        print(f"{w['model']:<44} | {'MAE':>3}: {w['mae']:>5.2f} | RMSE: {w['rmse']:>5.2f} | R2: {w['r2']:>6.3f}")

    print("\nNajwazniejsze cechy modelu HistGradientBoosting:")
    for c in wynik_czasowy["top_cechy"]:
        print(f"  - {c['cecha']:<24}: {c['waznosc']:.3f}")

    prognoza = wynik_czasowy["prognoza_24h"]
    if prognoza:
        posortowane = sorted(prognoza, key=lambda x: x["pm25_ml"])
        print("\n=== Rekomendacja ML: kiedy wyjsc pobiegac w najblizszych 24h (okolice WIT PWr) ===")
        for p in posortowane[:3]:
            print(
                f"  [DOBRA PORA] {p['czas_lokalny']} -> prognoza ML: {p['pm25_ml']} ug/m3 "
                f"(surowe CAMS: {p['om_pm25']}, temp: {p['temp_c']} C, wiatr: {p['wiatr_kmh']} km/h)"
            )
        najgorsza = posortowane[-1]
        print(
            f"  [UNIKAJ]     {najgorsza['czas_lokalny']} -> prognoza ML: {najgorsza['pm25_ml']} ug/m3 "
            f"(temp: {najgorsza['temp_c']} C, wiatr: {najgorsza['wiatr_kmh']} km/h)"
        )

    raport = {
        "n_czujnikow_aktywnych": len(wszystkie),
        "n_czujnikow_poprawnych": len(poprawne),
        "odrzucone_czujniki": odrzucone,
        "loocv_przestrzenne": loocv_wyniki,
        "model_czasowo_przestrzenny": wynik_czasowy,
    }
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    sciezka = OUTPUT_DIR / "raport_ml.json"
    sciezka.write_text(json.dumps(raport, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n[ml_model] Zapisano raport do: {sciezka}")
    return raport


if __name__ == "__main__":
    uruchom_pelny_raport()
