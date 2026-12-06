"""Silnik wyznaczania tras biegowych z uwzglednieniem jakosci powietrza (PM2.5 z PostGIS)
oraz typu infrastruktury pieszej/parkowej z OpenStreetMap.

Funkcja kosztu krawedzi e:
  - dla lambda = 0.0 (trasa bazowa / najkrotsza):
        cost(e) = length(e)
  - dla lambda > 0.0 (trasa zdrowa):
        cost(e) = length(e) * w_drogi(e) * (1 + lambda * (pm25(e) / PM25_REF)^2)

gdzie w_drogi(e) premiuje sciezki parkowe/piesze (0.85) i karze glowne arterie (do 1.60).
"""
import math
import time
from dataclasses import dataclass

import networkx as nx
import numpy as np
from scipy.spatial import cKDTree

from db import pobierz_siatke_pm
from graph import wczytaj_lub_pobierz_graf

# Lokalna projekcja metryczna wokol centrum Wroclawia (dokladnosc <0.5% w granicach miasta)
REF_LAT = 51.11
REF_LON = 17.03
M_PER_DEG_LAT = 111320.0
M_PER_DEG_LON = 111320.0 * math.cos(math.radians(REF_LAT))

PM25_REF = 25.0            # prog referencyjny PM2.5 [ug/m3]
DEFAULT_PACE_MIN_KM = 6.0  # domyslne tempo biegu: 6:00 min/km

SCIEZKI_PRZYJAZNE = {"footway", "path", "pedestrian", "track", "cycleway", "bridleway", "steps"}
DROGI_SPALINOWE = {
    "tertiary": 1.15,
    "tertiary_link": 1.15,
    "secondary": 1.35,
    "secondary_link": 1.35,
    "primary": 1.60,
    "primary_link": 1.60,
    "trunk": 1.75,
    "trunk_link": 1.75,
}


def latlon_na_metry(lat: np.ndarray | float, lon: np.ndarray | float) -> tuple:
    x = (lon - REF_LON) * M_PER_DEG_LON
    y = (lat - REF_LAT) * M_PER_DEG_LAT
    return x, y


def waga_drogi(highway) -> tuple[float, bool]:
    """Zwraca (mnoznik_kosztu, czy_sciezka_przyjazna_biegaczom) na podstawie tagu OSM highway."""
    if isinstance(highway, (list, tuple)):
        tagi = [str(t) for t in highway]
    elif highway is None:
        tagi = []
    else:
        tagi = [str(highway)]

    if any(t in SCIEZKI_PRZYJAZNE for t in tagi):
        return 0.85, True
    for t in tagi:
        if t in DROGI_SPALINOWE:
            return DROGI_SPALINOWE[t], False
    return 1.0, False


@dataclass
class WynikTrasy:
    etykieta: str
    lam: float
    dystans_m: float
    czas_min: float
    sr_pm25: float
    sr_pm10: float
    max_pm25: float
    ekspozycja_pm25: float     # suma (dlugosc_km * pm25) [km * ug/m3]
    sr_bg_weight: float
    udzial_sciezek_pct: float  # % dlugosci po sciezkach pieszych/parkowych
    wezly: list[int]
    wspolrzedne: list[tuple[float, float]]  # [(lat, lon), ...]


class SilnikRoutingu:
    """Trzyma w pamieci graf OSM Wroclawia z przypisanymi wartosciami PM2.5/PM10 z bazy."""

    def __init__(self, G: nx.MultiDiGraph | None = None, odfiltruj_awarie: bool = True):
        self.G = G if G is not None else wczytaj_lub_pobierz_graf()
        self._zbuduj_indeks_wezlow()
        self._oznacz_typy_drog()
        self.siatka_aktywna: list[dict] = []
        self.czujniki_sprawne: list[dict] = []
        self.czujniki_ostrzezenia: list[dict] = []
        self.czujniki_awarie: list[dict] = []
        self.odswiez_jakosc_powietrza(odfiltruj_awarie=odfiltruj_awarie)

    def _zbuduj_indeks_wezlow(self) -> None:
        self._node_ids = list(self.G.nodes())
        lats = np.array([self.G.nodes[n]["y"] for n in self._node_ids], dtype=np.float64)
        lons = np.array([self.G.nodes[n]["x"] for n in self._node_ids], dtype=np.float64)
        xs, ys = latlon_na_metry(lats, lons)
        self._node_xy = np.column_stack([xs, ys])
        self._node_tree = cKDTree(self._node_xy)

    def _oznacz_typy_drog(self) -> None:
        for _, _, _, data in self.G.edges(keys=True, data=True):
            w, przyjazna = waga_drogi(data.get("highway"))
            data["road_w"] = w
            data["is_path"] = przyjazna

    def najblizszy_wezel(self, lat: float, lon: float) -> int:
        x, y = latlon_na_metry(lat, lon)
        _, idx = self._node_tree.query([x, y])
        return self._node_ids[int(idx)]

    def odswiez_jakosc_powietrza(self, odfiltruj_awarie: bool = True) -> int:
        """Pobiera siatke PM2.5 (domyslnie IDW po wykluczeniu wylacznie twardych awarii <1 ug/m3)
        i przypisuje PM2.5/PM10 kazdej krawedzi grafu."""
        t0 = time.perf_counter()
        if odfiltruj_awarie:
            from ml_model import pobierz_oczyszczona_siatke
            siatka, self.czujniki_sprawne, self.czujniki_ostrzezenia, self.czujniki_awarie = pobierz_oczyszczona_siatke()
            tryb = f"IDW bez {len(self.czujniki_awarie)} awarii"
        else:
            siatka = pobierz_siatke_pm()
            tryb = "surowe SQL IDW"
        self.siatka_aktywna = siatka
        g_lats = np.array([p["lat"] for p in siatka], dtype=np.float64)
        g_lons = np.array([p["lon"] for p in siatka], dtype=np.float64)
        gx, gy = latlon_na_metry(g_lats, g_lons)
        grid_tree = cKDTree(np.column_stack([gx, gy]))

        g_pm25 = np.array([p["pm25"] for p in siatka], dtype=np.float64)
        g_pm10 = np.array([p["pm10"] for p in siatka], dtype=np.float64)
        g_bg = np.array([p["bg_weight"] for p in siatka], dtype=np.float64)

        edges = list(self.G.edges(keys=True, data=True))
        mid_lats = np.empty(len(edges), dtype=np.float64)
        mid_lons = np.empty(len(edges), dtype=np.float64)
        nodes = self.G.nodes
        for i, (u, v, _, _) in enumerate(edges):
            mid_lats[i] = 0.5 * (nodes[u]["y"] + nodes[v]["y"])
            mid_lons[i] = 0.5 * (nodes[u]["x"] + nodes[v]["x"])

        ex, ey = latlon_na_metry(mid_lats, mid_lons)
        _, nearest_idx = grid_tree.query(np.column_stack([ex, ey]))

        for i, (_, _, _, data) in enumerate(edges):
            idx = int(nearest_idx[i])
            data["pm25"] = float(g_pm25[idx])
            data["pm10"] = float(g_pm10[idx])
            data["bg_weight"] = float(g_bg[idx])

        dt = time.perf_counter() - t0
        print(
            f"[routing] Przypisano PM2.5 [{tryb}] ({g_pm25.min():.1f}..{g_pm25.max():.1f} ug/m3) "
            f"z {len(siatka)} punktow siatki do {len(edges)} krawedzi w {dt:.2f} s"
        )
        return len(siatka)

    def _ustaw_koszty(self, lam: float, uwzglednij_typ_drogi: bool = True) -> None:
        if lam == 0.0:
            for _, _, _, data in self.G.edges(keys=True, data=True):
                data["cost"] = data["length"]
            return
        for _, _, _, data in self.G.edges(keys=True, data=True):
            ratio = data["pm25"] / PM25_REF
            road_w = data["road_w"] if uwzglednij_typ_drogi else 1.0
            data["cost"] = data["length"] * road_w * (1.0 + lam * (ratio * ratio))

    def _policz_metryki(self, wezly: list[int], lam: float, etykieta: str) -> WynikTrasy:
        total_len = 0.0
        path_len = 0.0
        sum_pm25 = 0.0
        sum_pm10 = 0.0
        sum_bg = 0.0
        max_pm25 = 0.0

        for u, v in zip(wezly[:-1], wezly[1:]):
            edge_dict = self.G.get_edge_data(u, v)
            best_edge = min(edge_dict.values(), key=lambda d: d.get("cost", d["length"]))
            length = best_edge["length"]
            pm25 = best_edge["pm25"]
            pm10 = best_edge["pm10"]
            bg = best_edge["bg_weight"]

            total_len += length
            if best_edge.get("is_path"):
                path_len += length
            sum_pm25 += length * pm25
            sum_pm10 += length * pm10
            sum_bg += length * bg
            if pm25 > max_pm25:
                max_pm25 = pm25

        sr_pm25 = sum_pm25 / total_len if total_len > 0 else 0.0
        sr_pm10 = sum_pm10 / total_len if total_len > 0 else 0.0
        sr_bg = sum_bg / total_len if total_len > 0 else 0.0
        udzial_sciezek = (path_len / total_len * 100.0) if total_len > 0 else 0.0
        ekspozycja = sum_pm25 / 1000.0  # km * ug/m3
        czas_min = (total_len / 1000.0) * DEFAULT_PACE_MIN_KM
        wspolrzedne = [(self.G.nodes[n]["y"], self.G.nodes[n]["x"]) for n in wezly]

        return WynikTrasy(
            etykieta=etykieta,
            lam=lam,
            dystans_m=total_len,
            czas_min=czas_min,
            sr_pm25=sr_pm25,
            sr_pm10=sr_pm10,
            max_pm25=max_pm25,
            ekspozycja_pm25=ekspozycja,
            sr_bg_weight=sr_bg,
            udzial_sciezek_pct=udzial_sciezek,
            wezly=wezly,
            wspolrzedne=wspolrzedne,
        )

    def wyznacz_trase(
        self,
        start_lat: float,
        start_lon: float,
        end_lat: float,
        end_lon: float,
        lam: float = 0.0,
        etykieta: str | None = None,
    ) -> WynikTrasy:
        """Wyznacza trase A -> B dla zadanej wagi kary za smog (lambda)."""
        self._ustaw_koszty(lam)
        orig = self.najblizszy_wezel(start_lat, start_lon)
        dest = self.najblizszy_wezel(end_lat, end_lon)
        wezly = nx.shortest_path(self.G, orig, dest, weight="cost")
        nazwa = etykieta or ("Najkrotsza" if lam == 0 else f"Zdrowa (lam={lam:g})")
        return self._policz_metryki(wezly, lam=lam, etykieta=nazwa)

    def porownaj_trasy(
        self,
        start: tuple[float, float],
        end: tuple[float, float],
        lambdy: tuple[float, ...] = (0.0, 2.0, 5.0),
    ) -> list[WynikTrasy]:
        """Porownuje trase najkrotsza (lambda=0) z trasami omijajacymi smog."""
        return [self.wyznacz_trase(start[0], start[1], end[0], end[1], lam=lam) for lam in lambdy]

    def wyznacz_petle(
        self,
        start_lat: float,
        start_lon: float,
        cel_km: float = 5.0,
        lam: float = 5.0,
        liczba_kierunkow: int = 8,
    ) -> WynikTrasy:
        """Wyznacza petle biegowa start -> wp1 -> wp2 -> start o dlugosci zblizonej do cel_km.

        Dla lam == 0.0 wybiera petle najblizsza zadanemu dystansowi (ignorujac smog),
        a dla lam > 0.0 szuka kierunku o najnizszym PM2.5 i wysokim udziale sciezek.
        """
        self._ustaw_koszty(lam)
        start_node = self.najblizszy_wezel(start_lat, start_lon)
        sx, sy = latlon_na_metry(start_lat, start_lon)
        promien_m = (cel_km * 1000.0) / 3.4

        najlepszy: WynikTrasy | None = None
        najlepszy_wynik = float("inf")

        for i in range(liczba_kierunkow):
            kat1 = 2.0 * math.pi * i / liczba_kierunkow
            kat2 = kat1 + math.radians(55)

            wp1_lat = REF_LAT + (sy + promien_m * math.sin(kat1)) / M_PER_DEG_LAT
            wp1_lon = REF_LON + (sx + promien_m * math.cos(kat1)) / M_PER_DEG_LON
            wp2_lat = REF_LAT + (sy + promien_m * math.sin(kat2)) / M_PER_DEG_LAT
            wp2_lon = REF_LON + (sx + promien_m * math.cos(kat2)) / M_PER_DEG_LON

            wp1 = self.najblizszy_wezel(wp1_lat, wp1_lon)
            wp2 = self.najblizszy_wezel(wp2_lat, wp2_lon)
            if len({start_node, wp1, wp2}) < 3:
                continue

            zmodyfikowane: list[tuple[dict, float]] = []
            try:
                odcinek1 = nx.shortest_path(self.G, start_node, wp1, weight="cost")
                for u, v in zip(odcinek1[:-1], odcinek1[1:]):
                    for a, b in ((u, v), (v, u)):
                        ed = self.G.get_edge_data(a, b)
                        if ed:
                            for d in ed.values():
                                zmodyfikowane.append((d, d["cost"]))
                                d["cost"] *= 3.5

                odcinek2 = nx.shortest_path(self.G, wp1, wp2, weight="cost")
                for u, v in zip(odcinek2[:-1], odcinek2[1:]):
                    for a, b in ((u, v), (v, u)):
                        ed = self.G.get_edge_data(a, b)
                        if ed:
                            for d in ed.values():
                                zmodyfikowane.append((d, d["cost"]))
                                d["cost"] *= 3.5

                odcinek3 = nx.shortest_path(self.G, wp2, start_node, weight="cost")
            finally:
                for d, stary_koszt in reversed(zmodyfikowane):
                    d["cost"] = stary_koszt

            cala_trasa = odcinek1 + odcinek2[1:] + odcinek3[1:]
            etykieta = f"Petla bazowa (~{cel_km:g} km)" if lam == 0.0 else f"Petla zdrowa (~{cel_km:g} km)"
            kandydat = self._policz_metryki(cala_trasa, lam=lam, etykieta=etykieta)

            blad_dystansu = abs(kandydat.dystans_m - cel_km * 1000.0) / (cel_km * 1000.0)
            if lam == 0.0:
                ocena = blad_dystansu
            else:
                ocena = kandydat.sr_pm25 - 0.05 * kandydat.udzial_sciezek_pct + 25.0 * blad_dystansu

            if ocena < najlepszy_wynik:
                najlepszy_wynik = ocena
                najlepszy = kandydat

        if najlepszy is None:
            raise RuntimeError("Nie udalo sie wyznaczyc petli biegowej dla podanego punktu.")
        return najlepszy


def wypisz_porownanie(tytul: str, wyniki: list[WynikTrasy]) -> None:
    baza = wyniki[0]
    print(f"\n=== {tytul} ===")
    print(
        f"{'Wariant':<22} | {'Dystans':>8} | {'dDyst':>7} | "
        f"{'Sr PM2.5':>8} | {'Ekspoz.':>8} | {'dSmog':>7} | {'Sciezki':>7}"
    )
    print("-" * 88)
    for w in wyniki:
        d_dist = ((w.dystans_m - baza.dystans_m) / baza.dystans_m * 100.0) if baza.dystans_m else 0.0
        d_exp = ((w.ekspozycja_pm25 - baza.ekspozycja_pm25) / baza.ekspozycja_pm25 * 100.0) if baza.ekspozycja_pm25 else 0.0
        print(
            f"{w.etykieta:<22} | {w.dystans_m/1000:>6.2f}km | {d_dist:+6.1f}% | "
            f"{w.sr_pm25:>6.1f}   | {w.ekspozycja_pm25:>6.1f}   | {d_exp:+6.1f}% | {w.udzial_sciezek_pct:>5.0f}%"
        )


if __name__ == "__main__":
    silnik = SilnikRoutingu()

    trasy_testowe = [
        ("WIT PWr -> Park Poludniowy", (51.1094, 17.0598), (51.0775, 17.0110)),
        ("Rynek -> Park Szczytnicki (Pergola)", (51.1099, 17.0326), (51.1072, 17.0772)),
        ("Dworzec Glowny -> Park Grabiszynski", (51.0987, 17.0366), (51.0910, 16.9850)),
    ]

    for nazwa, start, end in trasy_testowe:
        wyniki = silnik.porownaj_trasy(start, end, lambdy=(0.0, 2.0, 6.0))
        wypisz_porownanie(nazwa, wyniki)

    petla_baza = silnik.wyznacz_petle(51.1094, 17.0598, cel_km=5.0, lam=0.0)
    petla_zdrowa = silnik.wyznacz_petle(51.1094, 17.0598, cel_km=5.0, lam=5.0)
    wypisz_porownanie("Petla 5 km ze startem spod WIT PWr", [petla_baza, petla_zdrowa])
