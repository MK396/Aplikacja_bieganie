"""Pobieranie i lokalne cache'owanie grafu sciezek pieszych/biegowych Wroclawia z OpenStreetMap."""
import os
import pickle
import time
from pathlib import Path

import networkx as nx
import osmnx as ox

CACHE_DIR = Path(os.environ.get("ML_CACHE_DIR", Path(__file__).resolve().parent / "cache"))
GRAPH_CACHE_PATH = CACHE_DIR / "wroclaw_walk.pkl"

# Obszar biegowy Wroclawia: promien 5.5 km od centrum (Rynek, WIT PWr, Park Szczytnicki,
# Park Poludniowy, Park Grabiszynski, Wyspa Slodowa, Biskupin, Krzyki, Nadodrze)
CENTER_POINT = (51.105, 17.040)
RADIUS_M = 5500


def wczytaj_lub_pobierz_graf(wymus_pobranie: bool = False) -> nx.MultiDiGraph:
    """Wczytuje graf pieszy Wroclawia z cache (pickle) albo pobiera go raz z OpenStreetMap."""
    if not wymus_pobranie and GRAPH_CACHE_PATH.exists():
        t0 = time.perf_counter()
        with GRAPH_CACHE_PATH.open("rb") as f:
            G = pickle.load(f)
        dt = time.perf_counter() - t0
        print(
            f"[graph] Wczytano graf z cache ({G.number_of_nodes()} wezlow, "
            f"{G.number_of_edges()} krawedzi) w {dt:.2f} s"
        )
        return G

    print(
        f"[graph] Pobieranie sieci pieszej/biegowej Wroclawia z OSM "
        f"(centrum {CENTER_POINT}, promien {RADIUS_M} m)..."
    )
    t0 = time.perf_counter()
    ox.settings.use_cache = True
    ox.settings.cache_folder = str(CACHE_DIR / "osmnx_http")
    ox.settings.log_console = True
    ox.settings.requests_timeout = 90

    G = ox.graph_from_point(CENTER_POINT, dist=RADIUS_M, network_type="walk", simplify=True)

    # Zostawiamy najwieksza silnie spojna skladowa, zeby miedzy dowolna para punktow istniala trasa
    largest_scc = max(nx.strongly_connected_components(G), key=len)
    G = G.subgraph(largest_scc).copy()

    # Odchudzamy atrybuty wezlow/krawedzi, zostawiajac tylko potrzebne do routingu i mapy
    for _, data in G.nodes(data=True):
        keep = {"x": data["x"], "y": data["y"]}
        data.clear()
        data.update(keep)

    for _, _, _, data in G.edges(keys=True, data=True):
        keep = {
            "length": float(data.get("length", 1.0)),
            "highway": data.get("highway"),
            "name": data.get("name"),
        }
        data.clear()
        data.update(keep)

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with GRAPH_CACHE_PATH.open("wb") as f:
        pickle.dump(G, f, protocol=pickle.HIGHEST_PROTOCOL)

    dt = time.perf_counter() - t0
    print(
        f"[graph] Zapisano graf do cache: {G.number_of_nodes()} wezlow, "
        f"{G.number_of_edges()} krawedzi (czas: {dt:.1f} s)"
    )
    return G
