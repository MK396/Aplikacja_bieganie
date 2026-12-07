"""Testy jednostkowe modulu danych (scripts/) - bez sieci i bez bazy."""
import zapisz_sensor_community as sc


def test_na_liczbe():
    assert sc.na_liczbe("12.5") == 12.5
    assert sc.na_liczbe("abc") is None
    assert sc.na_liczbe(None) is None


def test_wczytaj_env(tmp_path):
    plik = tmp_path / ".env"
    plik.write_text("# komentarz\nPOSTGRES_USER = aq\n\nPOSTGRES_PASSWORD=a=b\nZLA_LINIA\n", encoding="utf-8")
    assert sc.wczytaj_env(plik) == {"POSTGRES_USER": "aq", "POSTGRES_PASSWORD": "a=b"}


def _rekord(id_czujnika, czas, indoor=0):
    return {
        "sensor": {"id": id_czujnika},
        "timestamp": czas,
        "location": {"latitude": "51.1", "longitude": "17.03", "indoor": indoor},
        "sensordatavalues": [],
    }


class _Odpowiedz:
    def __init__(self, dane):
        self._dane = dane

    def raise_for_status(self):
        pass

    def json(self):
        return self._dane


def test_pobierz_najnowsze_bierze_najnowszy_odczyt_i_pomija_indoor(monkeypatch):
    dane = [
        _rekord(1, "2026-12-07 10:00:00"),
        _rekord(1, "2026-12-07 10:05:00"),
        _rekord(1, "2026-12-07 09:55:00"),
        _rekord(2, "2026-12-07 10:00:00", indoor=1),
        _rekord(3, "2026-12-07 10:01:00"),
    ]
    monkeypatch.setattr(sc.requests, "get", lambda *a, **k: _Odpowiedz(dane))

    wynik = {r["sensor"]["id"]: r["timestamp"] for r in sc.pobierz_najnowsze()}

    assert wynik == {1: "2026-12-07 10:05:00", 3: "2026-12-07 10:01:00"}
