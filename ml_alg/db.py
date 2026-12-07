"""Polaczenie z baza PostGIS i odczyt danych jakosci powietrza dla modulu ML/Alg."""
import json
import os
from pathlib import Path

import psycopg


def _wczytaj_env(sciezka: Path) -> dict[str, str]:
    wartosci: dict[str, str] = {}
    for linia in sciezka.read_text(encoding="utf-8").splitlines():
        linia = linia.strip()
        if linia and not linia.startswith("#") and "=" in linia:
            klucz, wartosc = linia.split("=", 1)
            wartosci[klucz.strip()] = wartosc.strip()
    return wartosci


def polacz_z_baza() -> psycopg.Connection:
    """Laczy sie z baza PostGIS (zmienne srodowiskowe POSTGRES_* maja pierwszenstwo nad .env)."""
    env: dict[str, str] = {}
    plik_env = Path(__file__).resolve().parent.parent / ".env"
    if plik_env.exists():
        env.update(_wczytaj_env(plik_env))
    env.update({k: v for k, v in os.environ.items() if k.startswith("POSTGRES_")})
    return psycopg.connect(
        host=env.get("POSTGRES_HOST", "localhost"),
        port=int(env.get("POSTGRES_PORT", 5432)),
        user=env["POSTGRES_USER"],
        password=env["POSTGRES_PASSWORD"],
        dbname=env["POSTGRES_DB"],
    )


def pobierz_granice_miasta() -> dict:
    """Zwraca GeoJSON granicy Wroclawia z tabeli city_boundary (EPSG:4326)."""
    with polacz_z_baza() as conn, conn.cursor() as cur:
        cur.execute("SELECT ST_AsGeoJSON(ST_Transform(geom, 4326)) FROM city_boundary LIMIT 1")
        row = cur.fetchone()
        if row is None:
            raise RuntimeError("Tabela city_boundary jest pusta. Uruchom najpierw scripts/granica_wroclawia.py.")
        return json.loads(row[0])


def pobierz_siatke_pm() -> list[dict]:
    """Zwraca aktualne oszacowanie PM2.5/PM10 dla wszystkich punktow siatki (grid_pm + grid_points)."""
    with polacz_z_baza() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT g.grid_id,
                   ST_Y(ST_Transform(g.geom, 4326)) AS lat,
                   ST_X(ST_Transform(g.geom, 4326)) AS lon,
                   p.pm25, p.pm10, p.dist_m, p.bg_weight, p.n_sensors, p.computed_at
            FROM grid_pm p
            JOIN grid_points g USING (grid_id)
            WHERE p.pm25 IS NOT NULL
            """
        )
        rows = cur.fetchall()
    if not rows:
        raise RuntimeError("Tabela grid_pm jest pusta. Uruchom kolektor (kolektor.py --once).")
    return [
        {
            "grid_id": r[0],
            "lat": float(r[1]),
            "lon": float(r[2]),
            "pm25": float(r[3]),
            "pm10": float(r[4]) if r[4] is not None else float(r[3]),
            "dist_m": float(r[5]) if r[5] is not None else None,
            "bg_weight": float(r[6]) if r[6] is not None else 0.0,
            "n_sensors": int(r[7]) if r[7] is not None else 0,
            "computed_at": r[8],
        }
        for r in rows
    ]


def pobierz_czujniki() -> list[dict]:
    """Zwraca najnowsze poprawne odczyty czujnikow (latest_valid_measurements + stations)."""
    with polacz_z_baza() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.station_id, s.external_id,
                   ST_Y(s.geom) AS lat, ST_X(s.geom) AS lon,
                   m.pm25, m.pm10, m.measured_at
            FROM latest_valid_measurements m
            JOIN stations s USING (station_id)
            """
        )
        rows = cur.fetchall()
    return [
        {
            "station_id": int(r[0]),
            "external_id": str(r[1]),
            "lat": float(r[2]),
            "lon": float(r[3]),
            "pm25": float(r[4]),
            "pm10": float(r[5]),
            "measured_at": r[6],
        }
        for r in rows
    ]
