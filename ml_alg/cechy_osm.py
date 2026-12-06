"""Ekstrakcja cech zagospodarowania terenu (Land-Use Regression) z lokalnego grafu OSM Wroclawia.

Dla dowolnych wspolrzednych (lat, lon) wylicza w promieniu 500 m:
  0: arterie_km       - dlugosc drog glownych (primary, secondary, trunk, tertiary) [km]
  1: mieszkaniowe_km  - dlugosc ulic osiedlowych/mieszkaniowych (residential, living_street) [km]
  2: zielone_km       - dlugosc sciezek pieszych, parkowych i rowerowych [km]
  3: udzial_zieleni   - stosunek sciezek zielonych do calej sieci w otoczeniu [0..1]
  4: dist_centrum_km  - odleglosc od Rynku we Wroclawiu [km]
"""
import math
import os
import pickle
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree

from graph import wczytaj_lub_pobierz_graf

REF_LAT = 51.11
REF_LON = 17.03
RYNEK_LAT = 51.1099
RYNEK_LON = 17.0326
M_PER_DEG_LAT = 111320.0
M_PER_DEG_LON = 111320.0 * math.cos(math.radians(REF_LAT))

CACHE_DIR = Path(os.environ.get("ML_CACHE_DIR", Path(__file__).resolve().parent / "cache"))
EDGES_META_CACHE = CACHE_DIR / "osm_edges_meta.pkl"

ARTERIE = {
    "primary", "primary_link", "secondary", "secondary_link",
    "trunk", "trunk_link", "tertiary", "tertiary_link",
}
MIESZKANIOWE = {"residential", "living_street", "unclassified"}
ZIELONE = {"footway", "path", "track", "pedestrian", "cycleway", "bridleway"}


def latlon_na_metry(lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    x = (lons - REF_LON) * M_PER_DEG_LON
    y = (lats - REF_LAT) * M_PER_DEG_LAT
    return np.column_stack([x, y])


def _kategoria_highway(hw) -> int:
    if isinstance(hw, (list, tuple)):
        tagi = [str(t) for t in hw]
    elif hw is None:
        tagi = []
    else:
        tagi = [str(hw)]

    if any(t in ARTERIE for t in tagi):
        return 1
    if any(t in ZIELONE for t in tagi):
        return 3
    if any(t in MIESZKANIOWE for t in tagi):
        return 2
    return 0


def _wczytaj_meta_krawedzi(G=None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    if EDGES_META_CACHE.exists():
        with EDGES_META_CACHE.open("rb") as f:
            return pickle.load(f)

    if G is None:
        G = wczytaj_lub_pobierz_graf()

    edges = list(G.edges(keys=True, data=True))
    n = len(edges)
    mid_lats = np.empty(n, dtype=np.float64)
    mid_lons = np.empty(n, dtype=np.float64)
    len_km = np.empty(n, dtype=np.float64)
    kat = np.empty(n, dtype=np.int8)

    nodes = G.nodes
    for i, (u, v, _, d) in enumerate(edges):
        mid_lats[i] = 0.5 * (nodes[u]["y"] + nodes[v]["y"])
        mid_lons[i] = 0.5 * (nodes[u]["x"] + nodes[v]["x"])
        # graf nieskierowany ma podwojne krawedzie (u->v i v->u), dzielimy przez 2
        len_km[i] = float(d.get("length", 1.0)) / 2000.0
        kat[i] = _kategoria_highway(d.get("highway"))

    xy = latlon_na_metry(mid_lats, mid_lons)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with EDGES_META_CACHE.open("wb") as f:
        pickle.dump((xy, len_km, kat), f, protocol=pickle.HIGHEST_PROTOCOL)
    return xy, len_km, kat


def oblicz_cechy_osm(
    lats: np.ndarray,
    lons: np.ndarray,
    G=None,
    promien_m: float = 500.0,
) -> np.ndarray:
    """Zwraca macierz (N, 5) cech srodowiskowych OSM dla podanych wspolrzednych."""
    lats = np.asarray(lats, dtype=np.float64)
    lons = np.asarray(lons, dtype=np.float64)
    edge_xy, len_km, kat = _wczytaj_meta_krawedzi(G)
    tree = cKDTree(edge_xy)

    pts_xy = latlon_na_metry(lats, lons)
    rynek_xy = latlon_na_metry(np.array([RYNEK_LAT]), np.array([RYNEK_LON]))[0]
    dist_centrum_km = np.linalg.norm(pts_xy - rynek_xy, axis=1) / 1000.0

    listy_indeksow = tree.query_ball_point(pts_xy, r=promien_m)
    wynik = np.zeros((len(lats), 5), dtype=np.float64)

    for i, idxs in enumerate(listy_indeksow):
        if idxs:
            arr_idx = np.asarray(idxs, dtype=np.int64)
            l_sub = len_km[arr_idx]
            k_sub = kat[arr_idx]
            art = float(np.sum(l_sub[k_sub == 1]))
            miesz = float(np.sum(l_sub[k_sub == 2]))
            ziel = float(np.sum(l_sub[k_sub == 3]))
            suma = float(np.sum(l_sub))
            udzial_ziel = ziel / suma if suma > 1e-4 else 0.0
        else:
            art = miesz = ziel = udzial_ziel = 0.0

        wynik[i, 0] = art
        wynik[i, 1] = miesz
        wynik[i, 2] = ziel
        wynik[i, 3] = udzial_ziel
        wynik[i, 4] = dist_centrum_km[i]

    return wynik


NAZWY_CECH_OSM = [
    "arterie_km_500m",
    "mieszkaniowe_km_500m",
    "zielone_km_500m",
    "udzial_zieleni_500m",
    "dist_centrum_km",
]
