"""Testy jednostkowe modulu ML/Alg - bez sieci, bez bazy i bez prawdziwego grafu OSM."""
import networkx as nx
import numpy as np
import pytest

import ml_model
import routing
import service

# ---------------------------------------------------------------- routing


def test_waga_drogi():
    assert routing.waga_drogi("footway") == (0.85, True)
    assert routing.waga_drogi(["primary", "footway"]) == (0.85, True)  # sciezka wygrywa
    assert routing.waga_drogi("primary") == (1.60, False)
    assert routing.waga_drogi("residential") == (1.0, False)
    assert routing.waga_drogi(None) == (1.0, False)


def test_latlon_na_metry_punkt_odniesienia_to_zero():
    x, y = routing.latlon_na_metry(routing.REF_LAT, routing.REF_LON)
    assert x == pytest.approx(0.0)
    assert y == pytest.approx(0.0)
    _, y1 = routing.latlon_na_metry(routing.REF_LAT + 0.01, routing.REF_LON)
    assert y1 == pytest.approx(1113.2, rel=1e-3)


def _graf_z_dwiema_drogami() -> nx.MultiDiGraph:
    """A -> B: krotsza droga przez M1 (poludnie, smog) lub dluzsza przez M2 (polnoc, czysto)."""
    G = nx.MultiDiGraph()
    wezly = {"A": (51.100, 17.00), "M1": (51.100, 17.01), "M2": (51.105, 17.01), "B": (51.100, 17.02)}
    for i, (nazwa, (lat, lon)) in enumerate(wezly.items()):
        G.add_node(i, x=lon, y=lat, nazwa=nazwa)
    ids = {nazwa: i for i, nazwa in enumerate(wezly)}
    for u, v, dl in [("A", "M1", 700.0), ("M1", "B", 700.0), ("A", "M2", 900.0), ("M2", "B", 900.0)]:
        for a, b in ((u, v), (v, u)):
            G.add_edge(ids[a], ids[b], length=dl, highway="residential")
    return G


@pytest.fixture
def silnik(monkeypatch):
    # siatka PM2.5: brudno na poludniu (lat 51.100), czysto na polnocy (lat 51.1025)
    siatka = [
        {"lat": 51.1000, "lon": 17.005, "pm25": 80.0, "pm10": 100.0, "bg_weight": 0.0},
        {"lat": 51.1000, "lon": 17.015, "pm25": 80.0, "pm10": 100.0, "bg_weight": 0.0},
        {"lat": 51.1025, "lon": 17.005, "pm25": 5.0, "pm10": 8.0, "bg_weight": 0.0},
        {"lat": 51.1025, "lon": 17.015, "pm25": 5.0, "pm10": 8.0, "bg_weight": 0.0},
    ]
    monkeypatch.setattr(routing, "pobierz_siatke_pm", lambda: siatka)
    return routing.SilnikRoutingu(G=_graf_z_dwiema_drogami(), odfiltruj_awarie=False)


def _nazwy(silnik, wynik):
    return [silnik.G.nodes[n]["nazwa"] for n in wynik.wezly]


def test_trasa_najkrotsza_ignoruje_smog(silnik):
    wynik = silnik.wyznacz_trase(51.100, 17.00, 51.100, 17.02, lam=0.0)
    assert _nazwy(silnik, wynik) == ["A", "M1", "B"]
    assert wynik.dystans_m == pytest.approx(1400.0)
    assert wynik.sr_pm25 == pytest.approx(80.0)


def test_trasa_zdrowa_omija_smog(silnik):
    wynik = silnik.wyznacz_trase(51.100, 17.00, 51.100, 17.02, lam=2.0)
    assert _nazwy(silnik, wynik) == ["A", "M2", "B"]
    assert wynik.dystans_m == pytest.approx(1800.0)
    assert wynik.sr_pm25 == pytest.approx(5.0)


# ---------------------------------------------------------------- ml_model


def _czujniki_siatka(wartosci):
    """Czujniki rozlozone na siatce 4 x 3 co 0.01 stopnia wokol centrum."""
    return [
        {"id": i, "lat": 51.09 + 0.01 * (i // 4), "lon": 17.01 + 0.01 * (i % 4), "pm25": v}
        for i, v in enumerate(wartosci)
    ]


def test_kontrola_jakosci_wykrywa_awarie_i_pik():
    wartosci = [18, 19, 20, 21, 22, 18, 0.5, 20, 21, 150, 19, 20]
    ok, ostrzezenia, awarie = ml_model.kontrola_jakosci_czujnikow(_czujniki_siatka(wartosci))

    assert [c["id"] for c in awarie] == [6]           # 0.5 ug/m3 przy medianie miasta ~20
    assert [c["id"] for c in ostrzezenia] == [9]      # lokalny pik - tylko flaga
    assert 9 in [c["id"] for c in ok]                 # ...i zostaje w danych
    assert 6 not in [c["id"] for c in ok]
    assert len(ok) == 11


def test_kontrola_jakosci_za_malo_czujnikow_nic_nie_robi():
    czujniki = _czujniki_siatka([0.1, 20, 300])
    assert ml_model.kontrola_jakosci_czujnikow(czujniki) == (czujniki, [], [])


def test_idw_loocv():
    xy = np.array([[0.0, 0.0], [1.0, 0.0], [2.0, 0.0]])
    preds = ml_model._idw_loocv(xy, np.array([0.0, 10.0, 20.0]), k=2, p=2.0)
    assert preds[1] == pytest.approx(10.0)            # dwaj sasiedzi w rownej odleglosci
    stale = ml_model._idw_loocv(xy, np.array([7.0, 7.0, 7.0]))
    assert stale == pytest.approx([7.0, 7.0, 7.0])


# ---------------------------------------------------------------- service (walidacja wejscia HTTP)


def test_param_float():
    assert service._param_float({"lam": ["2.5"]}, "lam") == 2.5
    assert service._param_float({}, "lam", 1.0) == 1.0
    with pytest.raises(ValueError):
        service._param_float({}, "lam")
    with pytest.raises(ValueError):
        service._param_float({"lam": ["nan"]}, "lam")
    with pytest.raises(ValueError):
        service._param_float({"lam": ["abc"]}, "lam")


def test_sprawdz_wroclaw():
    service._sprawdz_wroclaw(51.11, 17.03, "start")
    with pytest.raises(ValueError):
        service._sprawdz_wroclaw(52.23, 21.01, "start")   # Warszawa
