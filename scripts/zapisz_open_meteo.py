"""Pobiera tlo PM2.5 i PM10 z modelu CAMS (Open-Meteo) i zapisuje je w bazie.

To NIE sa pomiary, tylko wynik modelu (oczko ok. 0,1 stopnia = ok. 11 km),
dlatego trafia do osobnych tabel background_points i background_pm.

Uruchomienie (z aktywnym .venv i dzialajaca baza):
    python scripts/zapisz_open_meteo.py
"""
from datetime import datetime, timezone

import requests

from zapisz_sensor_community import polacz_z_baza

URL = "https://air-quality-api.open-meteo.com/v1/air-quality"

# Open-Meteo "przyciaga" wspolrzedne do siatki modelu (krok 0,1 stopnia), wiec pytamy
# dokladnie o srodki oczek pokrywajacych Wroclaw: 3 szerokosci x 5 dlugosci = 15 punktow.
PUNKTY = [
    (round(51.0 + 0.1 * i, 1), round(16.8 + 0.1 * j, 1))
    for i in range(3)
    for j in range(5)
]


def pobierz() -> list[dict]:
    """Jedno zapytanie dla wszystkich punktow; odpowiedz to lista w tej samej kolejnosci."""
    parametry = {
        "latitude": ",".join(str(lat) for lat, _ in PUNKTY),
        "longitude": ",".join(str(lon) for _, lon in PUNKTY),
        "hourly": "pm10,pm2_5",
        "timezone": "UTC",
        "past_days": 1,       # wczoraj + dzis + (ponizej) jutro
        "forecast_days": 1,
    }
    odpowiedz = requests.get(URL, params=parametry, timeout=30)
    odpowiedz.raise_for_status()
    dane = odpowiedz.json()
    return dane if isinstance(dane, list) else [dane]


def zapisz(conn, odpowiedzi: list[dict]) -> tuple[int, int]:
    wiersze = 0
    with conn.cursor() as cur:
        for (lat, lon), odp in zip(PUNKTY, odpowiedzi):
            cur.execute(
                """
                INSERT INTO background_points (name, geom)
                VALUES (%s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
                ON CONFLICT (name) DO UPDATE SET geom = EXCLUDED.geom
                RETURNING point_id
                """,
                (f"om_{lat:.1f}_{lon:.1f}", lon, lat),   # lon PRZED lat
            )
            point_id = cur.fetchone()[0]

            godziny = odp["hourly"]
            for czas, pm25, pm10 in zip(godziny["time"], godziny["pm2_5"], godziny["pm10"]):
                valid_at = datetime.strptime(czas, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
                # model poprawia wartosci (prognoza -> analiza), wiec aktualizujemy
                cur.execute(
                    """
                    INSERT INTO background_pm (point_id, valid_at, pm25, pm10)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (point_id, valid_at)
                    DO UPDATE SET pm25 = EXCLUDED.pm25, pm10 = EXCLUDED.pm10, fetched_at = now()
                    """,
                    (point_id, valid_at, pm25, pm10),
                )
                wiersze += 1
    conn.commit()
    return len(PUNKTY), wiersze


if __name__ == "__main__":
    odpowiedzi = pobierz()
    with polacz_z_baza() as conn:
        punkty, wiersze = zapisz(conn, odpowiedzi)
    print(f"Punktow tla: {punkty}, zapisanych godzin: {wiersze}")
