"""Test integracyjny calego potoku SQL: db/init -> granica -> siatka -> walidacja -> IDW -> air_at().

Wymaga dzialajacego PostGIS (np. `docker compose up -d db`) i zmiennych POSTGRES_HOST,
POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB. Test tworzy WLASNA, tymczasowa baze
`aq_test_<losowe>` i usuwa ja na koniec - nie dotyka danych w bazie `aq`.

    POSTGRES_HOST=localhost POSTGRES_USER=aq POSTGRES_PASSWORD=... POSTGRES_DB=aq pytest -m db
"""
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif("POSTGRES_HOST" not in os.environ, reason="brak POSTGRES_HOST - pomijam testy z baza"),
]

ROOT = Path(__file__).resolve().parent.parent

# Granica testowa: prostokat obejmujacy centrum Wroclawia (zamiast pobierania z Nominatim)
GRANICA = {
    "type": "Polygon",
    "coordinates": [[[16.95, 51.07], [17.10, 51.07], [17.10, 51.14], [16.95, 51.14], [16.95, 51.07]]],
}
# Trzy poprawne czujniki w centrum (PM2.5 = 10, 20, 30)
CZUJNIKI_OK = [(101, 51.105, 17.030, 10.0), (102, 51.106, 17.035, 20.0), (103, 51.104, 17.025, 30.0)]
PM25_TLA = 40.0


def _parametry(dbname: str) -> dict:
    return {
        "host": os.environ["POSTGRES_HOST"],
        "port": int(os.environ.get("POSTGRES_PORT", 5432)),
        "user": os.environ["POSTGRES_USER"],
        "password": os.environ["POSTGRES_PASSWORD"],
        "dbname": dbname,
    }


def _rekord_sc(id_czujnika, lat, lon, czas, pm25, pm10):
    """Rekord w formacie API Sensor.Community (P1 = PM10, P2 = PM2.5)."""
    return {
        "sensor": {"id": id_czujnika},
        "location": {"latitude": str(lat), "longitude": str(lon), "indoor": 0},
        "timestamp": czas.strftime("%Y-%m-%d %H:%M:%S"),
        "sensordatavalues": [
            {"value_type": "P1", "value": str(pm10)},
            {"value_type": "P2", "value": str(pm25)},
        ],
    }


@pytest.fixture(scope="module")
def baza():
    import granica_wroclawia
    import zapisz_open_meteo
    import zapisz_sensor_community

    nazwa = f"aq_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(**_parametry(os.environ["POSTGRES_DB"]), autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{nazwa}"')
    try:
        with psycopg.connect(**_parametry(nazwa), autocommit=True) as conn:
            for plik in sorted((ROOT / "db" / "init").glob("*.sql")):
                conn.execute(plik.read_text(encoding="utf-8"))

            granica_wroclawia.zapisz(conn, GRANICA)

            teraz = datetime.now(timezone.utc).replace(microsecond=0)
            rekordy = [_rekord_sc(i, lat, lon, teraz - timedelta(minutes=5), pm, pm + 10) for i, lat, lon, pm in CZUJNIKI_OK]
            # niepoprawny (PM2.5 > PM10 + 1) - musi odpasc w walidacji mimo bliskosci
            rekordy.append(_rekord_sc(104, 51.1052, 17.031, teraz - timedelta(minutes=5), 500.0, 20.0))
            # nieaktualny (2 godziny) - musi odpasc w latest_valid_measurements
            rekordy.append(_rekord_sc(105, 51.1048, 17.029, teraz - timedelta(hours=2), 500.0, 600.0))
            zapisz_sensor_community.zapisz(conn, rekordy)

            godzina = teraz.replace(minute=0, second=0)
            czasy = [(godzina - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in (1, 0)]
            tlo = [{"hourly": {"time": czasy, "pm2_5": [PM25_TLA] * 2, "pm10": [60.0] * 2}}] * len(zapisz_open_meteo.PUNKTY)
            zapisz_open_meteo.zapisz(conn, tlo)

            conn.execute((ROOT / "db" / "siatka.sql").read_text(encoding="utf-8"))
            yield conn
    finally:
        with psycopg.connect(**_parametry(os.environ["POSTGRES_DB"]), autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{nazwa}" WITH (FORCE)')


def _jeden(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


def test_walidacja_odrzuca_bledne_i_stare_pomiary(baza):
    (n_surowe,) = _jeden(baza, "SELECT count(*) FROM measurements")
    (n_aktualne,) = _jeden(baza, "SELECT count(*) FROM latest_valid_measurements")
    assert n_surowe == 5          # surowe dane zostaja w bazie
    assert n_aktualne == 3        # zostaja tylko 3 poprawne i swieze


def test_refresh_grid_pm_wypelnia_cala_siatke(baza):
    (n_siatka,) = _jeden(baza, "SELECT count(*) FROM grid_points")
    (n_policzone,) = _jeden(baza, "SELECT refresh_grid_pm()")
    assert n_siatka > 100
    assert n_policzone == n_siatka


def test_air_at_przy_czujnikach_uzywa_tylko_pomiarow(baza):
    _jeden(baza, "SELECT refresh_grid_pm()")
    pm25, pm10, odl, bg_weight, n_sensors, computed_at, offset = _jeden(baza, "SELECT * FROM air_at(51.105, 17.030)")
    assert bg_weight == 0                       # czujnik blizej niz 1 km
    assert n_sensors == 3
    assert 10.0 <= pm25 <= 30.0                 # srednia wazona z 10/20/30, bez odrzuconych 500
    assert pm10 == pytest.approx(pm25 + 10, abs=0.01)
    assert odl < 1000 and offset <= 360         # punkt siatki co 500 m -> max ~354 m
    assert computed_at is not None


def test_air_at_daleko_od_czujnikow_uzywa_tla(baza):
    _jeden(baza, "SELECT refresh_grid_pm()")
    pm25, _, odl, bg_weight, *_ = _jeden(baza, "SELECT * FROM air_at(51.072, 16.955)")
    assert odl > 5000
    assert bg_weight == 1
    assert pm25 == pytest.approx(PM25_TLA)
