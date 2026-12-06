"""Modul ML i ewaluacji jakosci powietrza dla aplikacji biegowej.

Zawiera:
1. Walidacje Leave-One-Out (LOOCV) na czujnikach z bazy PostGIS:
   porownanie obecnego IDW (SQL) z modelami scikit-learn (KNN, Ridge, RandomForest)
   oraz strojenie hiperparametrow IDW (k, p).
2. Kalibracje tla Open-Meteo CAMS wzgledem czujnikow (ocena biasu + korekta).
3. Rekomendacje "Kiedy najlepiej pobiegac" na najblizsze 24h z prognozy Open-Meteo
   skorygowanej o lokalny offset czujnikow.

Uruchomienie w Dockerze:
    docker compose --profile ml run --rm ml_alg python -u ml_model.py
"""
import json
import math
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from scipy.spatial import cKDTree
from sklearn.ensemble import RandomForestRegressor
from sklearn.linear_model import LinearRegression, Ridge
from sklearn.metrics import mean_absolute_error, median_absolute_error, r2_score, root_mean_squared_error
from sklearn.model_selection import LeaveOneOut
from sklearn.neighbors import KNeighborsRegressor
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from db import polacz_z_baza

REF_LAT = 51.11
REF_LON = 17.03
M_PER_DEG_LAT = 111320.0
M_PER_DEG_LON = 111320.0 * math.cos(math.radians(REF_LAT))
OUTPUT_DIR = Path(os.environ.get("ML_OUTPUT_DIR", "/output"))


def _xy_km(lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    x = (lons - REF_LON) * M_PER_DEG_LON / 1000.0
    y = (lats - REF_LAT) * M_PER_DEG_LAT / 1000.0
    return np.column_stack([x, y])


def pobierz_zbior_czujnikow_z_tlem() -> list[dict]:
    """Laczy najnowsze poprawne pomiary czujnikow z najblizszym punktem modelu Open-Meteo."""
    with polacz_z_baza() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.external_id,
                   ST_Y(s.geom) AS lat,
                   ST_X(s.geom) AS lon,
                   m.pm25,
                   m.pm10,
                   bg.pm25 AS bg_pm25,
                   bg.pm10 AS bg_pm10
            FROM latest_valid_measurements m
            JOIN stations s USING (station_id)
            LEFT JOIN LATERAL (
                SELECT lb.pm25, lb.pm10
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
            "id": str(r[0]),
            "lat": float(r[1]),
            "lon": float(r[2]),
            "pm25": float(r[3]),
            "pm10": float(r[4]),
            "bg_pm25": float(r[5]) if r[5] is not None else None,
            "bg_pm10": float(r[6]) if r[6] is not None else None,
        }
        for r in rows
    ]


def _idw_loocv(
    xy_km: np.ndarray,
    y: np.ndarray,
    bg: np.ndarray | None = None,
    k: int = 5,
    p: float = 2.0,
    d_near_km: float = 1.0,
    d_far_km: float = 5.0,
    use_bg: bool = False,
) -> np.ndarray:
    """Dokladne Leave-One-Out dla IDW (opcjonalnie z mieszaniem tla jak w refresh_grid_pm)."""
    n = len(y)
    preds = np.empty(n, dtype=np.float64)
    for i in range(n):
        mask = np.ones(n, dtype=bool)
        mask[i] = False
        tree = cKDTree(xy_km[mask])
        kk = min(k, n - 1)
        dists, idxs = tree.query(xy_km[i], k=kk)
        dists = np.atleast_1d(dists)
        idxs = np.atleast_1d(idxs)
        y_train = y[mask]

        w = 1.0 / np.power(np.maximum(dists, 0.001), p)
        v_idw = float(np.sum(w * y_train[idxs]) / np.sum(w))
        if use_bg and bg is not None and not np.isnan(bg[i]):
            dmin = float(dists[0])
            alpha = min(1.0, max(0.0, (dmin - d_near_km) / (d_far_km - d_near_km)))
            preds[i] = (1.0 - alpha) * v_idw + alpha * float(bg[i])
        else:
            preds[i] = v_idw
    return preds


def _metryki(nazwa: str, y_true: np.ndarray, y_pred: np.ndarray) -> dict:
    return {
        "model": nazwa,
        "mae": round(float(mean_absolute_error(y_true, y_pred)), 2),
        "rmse": round(float(root_mean_squared_error(y_true, y_pred)), 2),
        "medae": round(float(median_absolute_error(y_true, y_pred)), 2),
        "r2": round(float(r2_score(y_true, y_pred)), 3),
        "bias": round(float(np.mean(y_pred - y_true)), 2),
    }


def uruchom_loocv(dane: list[dict]) -> tuple[list[dict], dict]:
    """Porownuje IDW oraz modele ML (KNN, Ridge, RandomForest) w walidacji Leave-One-Out."""
    lats = np.array([d["lat"] for d in dane], dtype=np.float64)
    lons = np.array([d["lon"] for d in dane], dtype=np.float64)
    y = np.array([d["pm25"] for d in dane], dtype=np.float64)
    bg = np.array(
        [d["bg_pm25"] if d["bg_pm25"] is not None else np.nan for d in dane],
        dtype=np.float64,
    )
    bg_filled = np.where(np.isnan(bg), float(np.nanmean(y)), bg)

    xy_km = _xy_km(lats, lons)
    dist_centrum = np.linalg.norm(xy_km, axis=1)

    wyniki = []

    # 1. Obecny algorytm z SQL: IDW (k=5, p=2) bez i z tlem Open-Meteo
    pred_idw_sql = _idw_loocv(xy_km, y, bg=bg, k=5, p=2.0, use_bg=False)
    pred_idw_mix = _idw_loocv(xy_km, y, bg=bg, k=5, p=2.0, use_bg=True)
    wyniki.append(_metryki("IDW (k=5, p=2) - same czujniki", y, pred_idw_sql))
    wyniki.append(_metryki("IDW + Open-Meteo (obecny SQL)", y, pred_idw_mix))

    # 2. Strojenie hiperparametrow IDW (k, p)
    najlepsze_idw = None
    najlepsze_mae = float("inf")
    for k in (3, 5, 7, 10):
        for p in (1.0, 1.5, 2.0, 3.0):
            pred = _idw_loocv(xy_km, y, k=k, p=p, use_bg=False)
            mae = float(mean_absolute_error(y, pred))
            if mae < najlepsze_mae:
                najlepsze_mae = mae
                najlepsze_idw = (k, p, pred)
    k_opt, p_opt, pred_opt = najlepsze_idw
    wyniki.append(_metryki(f"IDW dostrojone (k={k_opt}, p={p_opt:g})", y, pred_opt))

    # 3. Modele scikit-learn w LOOCV (cechy przestrzenne + tlo Open-Meteo)
    X = np.column_stack([xy_km[:, 0], xy_km[:, 1], dist_centrum, bg_filled])
    loo = LeaveOneOut()

    modele_ml = [
        ("KNN (k=5, distance)", make_pipeline(StandardScaler(), KNeighborsRegressor(n_neighbors=5, weights="distance"))),
        ("Ridge Regression (cechy + OM)", make_pipeline(StandardScaler(), Ridge(alpha=5.0))),
        ("RandomForest (cechy + OM)", RandomForestRegressor(n_estimators=120, max_depth=6, random_state=42)),
    ]

    for nazwa, est in modele_ml:
        preds = np.empty(len(y), dtype=np.float64)
        for train_idx, test_idx in loo.split(X):
            est.fit(X[train_idx], y[train_idx])
            preds[test_idx[0]] = float(est.predict(X[test_idx])[0])
        wyniki.append(_metryki(nazwa, y, preds))

    # 4. Kalibracja tla Open-Meteo wzgledem czujnikow
    valid_bg = ~np.isnan(bg)
    kalibracja = {}
    if np.sum(valid_bg) >= 5:
        y_v = y[valid_bg]
        bg_v = bg[valid_bg]
        offset = float(np.mean(y_v - bg_v))

        # LOOCV dla korekty addytywnej (OM + offset) oraz regresji liniowej
        pred_offset = np.empty(len(y_v), dtype=np.float64)
        pred_lin = np.empty(len(y_v), dtype=np.float64)
        for i in range(len(y_v)):
            mask = np.ones(len(y_v), dtype=bool)
            mask[i] = False
            pred_offset[i] = bg_v[i] + float(np.mean(y_v[mask] - bg_v[mask]))
            lr = LinearRegression().fit(bg_v[mask].reshape(-1, 1), y_v[mask])
            pred_lin[i] = float(lr.predict([[bg_v[i]]])[0])

        lr_full = LinearRegression().fit(bg_v.reshape(-1, 1), y_v)
        kalibracja = {
            "n_par": int(np.sum(valid_bg)),
            "sr_czujniki_pm25": round(float(np.mean(y_v)), 2),
            "sr_open_meteo_pm25": round(float(np.mean(bg_v)), 2),
            "roznica_sr_pm25": round(offset, 2),
            "mae_surowe_om": round(float(mean_absolute_error(y_v, bg_v)), 2),
            "mae_po_korekcie_offset": round(float(mean_absolute_error(y_v, pred_offset)), 2),
            "mae_po_regresji_lin": round(float(mean_absolute_error(y_v, pred_lin)), 2),
            "regresja_a": round(float(lr_full.coef_[0]), 3),
            "regresja_b": round(float(lr_full.intercept_), 2),
        }

    return wyniki, kalibracja


def rekomenduj_godzine_biegu(
    lat: float = 51.1094,
    lon: float = 17.0598,
    offset_pm25: float = 0.0,
    godziny_w_przod: int = 24,
) -> list[dict]:
    """Na podstawie prognozy Open-Meteo (background_pm) i lokalnego offsetu wskazuje
    najczystsze okna czasowe na bieg w najblizszych 24h."""
    with polacz_z_baza() as conn, conn.cursor() as cur:
        cur.execute(
            """
            WITH najblizszy AS (
                SELECT point_id
                FROM background_points
                ORDER BY geom_2180 <-> ST_Transform(ST_SetSRID(ST_MakePoint(%s, %s), 4326), 2180)
                LIMIT 1
            )
            SELECT b.valid_at, b.pm25, b.pm10
            FROM background_pm b
            JOIN najblizszy n USING (point_id)
            WHERE b.valid_at >= date_trunc('hour', now())
              AND b.valid_at <= now() + (%s || ' hours')::interval
              AND b.pm25 IS NOT NULL
            ORDER BY b.valid_at
            """,
            (lon, lat, godziny_w_przod),
        )
        rows = cur.fetchall()

    tz = ZoneInfo("Europe/Warsaw")
    prognoza = []
    for valid_at, pm25_om, pm10_om in rows:
        pm25_kor = max(1.0, float(pm25_om) + offset_pm25)
        prognoza.append({
            "czas_lokalny": valid_at.astimezone(tz).strftime("%Y-%m-%d %H:%M"),
            "om_pm25": round(float(pm25_om), 1),
            "prognoza_skorygowana_pm25": round(pm25_kor, 1),
            "om_pm10": round(float(pm10_om), 1) if pm10_om is not None else None,
        })
    return prognoza


if __name__ == "__main__":
    dane = pobierz_zbior_czujnikow_z_tlem()
    if len(dane) < 6:
        raise SystemExit(f"Za malo aktywnych czujnikow do LOOCV ({len(dane)}).")

    print(f"=== Walidacja Leave-One-Out (LOOCV) na {len(dane)} aktywnych czujnikach we Wroclawiu ===")
    wyniki_loocv, kalibracja = uruchom_loocv(dane)

    print(f"{'Model':<34} | {'MAE':>6} | {'RMSE':>6} | {'MedAE':>6} | {'R2':>6} | {'Bias':>6}")
    print("-" * 78)
    for w in wyniki_loocv:
        print(
            f"{w['model']:<34} | {w['mae']:>6.2f} | {w['rmse']:>6.2f} | "
            f"{w['medae']:>6.2f} | {w['r2']:>6.3f} | {w['bias']:+6.2f}"
        )

    print("\n=== Analiza i kalibracja tla Open-Meteo CAMS ===")
    if kalibracja:
        print(
            f"Srednie PM2.5 czujnikow: {kalibracja['sr_czujniki_pm25']} ug/m3  |  "
            f"Open-Meteo: {kalibracja['sr_open_meteo_pm25']} ug/m3  "
            f"(roznica: {kalibracja['roznica_sr_pm25']:+.2f} ug/m3)"
        )
        print(
            f"MAE Open-Meteo -> surowe: {kalibracja['mae_surowe_om']}  |  "
            f"po korekcie offsetu: {kalibracja['mae_po_korekcie_offset']}  |  "
            f"po regresji liniowej: {kalibracja['mae_po_regresji_lin']} ug/m3"
        )
        print(
            f"Wzor kalibracji liniowej: PM2.5_skal = {kalibracja['regresja_a']} * PM2.5_OM "
            f"+ ({kalibracja['regresja_b']:+.2f})"
        )

    offset = kalibracja.get("roznica_sr_pm25", 0.0)
    prognoza = rekomenduj_godzine_biegu(51.1094, 17.0598, offset_pm25=offset, godziny_w_przod=24)

    print("\n=== Rekomendacja: kiedy najlepiej pobiegac (okolice WIT PWr, najblizsze 24h) ===")
    if prognoza:
        posortowane = sorted(prognoza, key=lambda x: x["prognoza_skorygowana_pm25"])
        top3 = posortowane[:3]
        najgorsza = posortowane[-1]
        print("Top 3 najczystsze okna:")
        for p in top3:
            print(
                f"  - {p['czas_lokalny']}  ->  szac. PM2.5: {p['prognoza_skorygowana_pm25']} ug/m3 "
                f"(surowe Open-Meteo: {p['om_pm25']})"
            )
        print(
            f"Najgorsza godzina (lepiej unikac): {najgorsza['czas_lokalny']} -> "
            f"szac. PM2.5: {najgorsza['prognoza_skorygowana_pm25']} ug/m3"
        )
    else:
        print("Brak godzin prognozowanych w background_pm.")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    raport_path = OUTPUT_DIR / "raport_ml.json"
    raport_path.write_text(
        json.dumps(
            {
                "n_czujnikow": len(dane),
                "loocv": wyniki_loocv,
                "kalibracja_open_meteo": kalibracja,
                "prognoza_24h": prognoza,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(f"\n[ml_model] Zapisano pelny raport ML do: {raport_path}")
