## Moduł danych

Co 15 minut pobiera pomiary z czujników Sensor.Community, co godzinę model pyłów z Open-Meteo,
a potem liczy **oszacowanie PM2.5 i PM10 dla siatki punktów co 500 m** (1178 punktów).

## Dane w bazie

Baza to PostgreSQL + PostGIS (nazwa `aq`).

| Obiekt | Typ | Co zawiera |
|---|---|---|
| `air_at(lat, lon)` | funkcja | **Najprostszy sposób:** PM2.5 i PM10 w punkcie (z najbliższego punktu siatki) |
| `grid_pm` | tabela | Oszacowanie dla każdego punktu siatki (1 wiersz na punkt, nadpisywane) |
| `grid_points` | tabela | Geometria punktów siatki (`grid_id`, `geom` w EPSG:2180) |
| `latest_valid_measurements` | widok | Najnowsze poprawne odczyty czujników (nie starsze niż 60 min) |
| `stations`, `measurements` | tabele | Czujniki i surowa historia pomiarów |
| `background_points`, `background_pm` | tabele | Model Open-Meteo (tło) |

### 1. Wartość w jednym punkcie

```sql
SELECT * FROM air_at(51.11, 17.03);     -- kolejnosc: (lat, lon)
```

| Kolumna | Znaczenie |
|---|---|
| `pm25`, `pm10` | stężenie w µg/m³ |
| `nearest_sensor_m` | odległość do najbliższego czujnika [m] |
| `bg_weight` | 0 = same pomiary czujników, 1 = sam model Open-Meteo |
| `n_sensors` | ile czujników użyto |
| `computed_at` | kiedy policzono |
| `grid_offset_m` | odległość zapytanego punktu od punktu siatki [m] |

**Im większe `nearest_sensor_m` i `bg_weight`, tym mniej pewna wartość.**

### 2. Wiele punktów naraz (np. wzdłuż trasy)

Dla wielu punktów szybciej jest połączyć siatkę z geometrią niż wołać `air_at` w pętli:

```sql
SELECT g.grid_id, p.pm25, p.pm10, p.bg_weight,
       ST_AsGeoJSON(ST_Transform(g.geom, 4326)) AS geojson
FROM grid_points g
JOIN grid_pm p USING (grid_id);
```

### 3. Układy współrzędnych

- Kolumny `geom` w tabelach `stations` i `background_points` to **EPSG:4326** (lon, lat).
- `grid_points.geom` i kolumny `geom_2180` to **EPSG:2180** (metry).
- `air_at` przyjmuje zwykłe lat/lon (stopnie).

## Jak to działa

```
Sensor.Community (co 15 min) -> measurements ---> walidacja ----+
Open-Meteo CAMS  (co 1 h)    -> background_pm ----------------- +--> refresh_grid_pm() --> grid_pm --> air_at()
```

1. **Walidacja** (`valid_measurements`): komplet wartości, 0 ≤ PM ≤ 1000, PM2.5 ≤ PM10 + 1, odczyt nie starszy niż 60 min.
   Surowe dane zostają w `measurements`.
2. **IDW**: średnia z 5 najbliższych poprawnych czujników, z wagą 1/odległość².
3. **Tło**: gdy najbliższy czujnik jest daleko, część wartości pochodzi z modelu Open-Meteo
   (udział rośnie od 0 przy 1 km do 100% przy 5 km).
4. Kolektor po każdym pobraniu przelicza całą siatkę (ok. 70 ms). Błąd jednego źródła nie zatrzymuje reszty.




## Skrypty pomocnicze (`scripts/`)

- Mapy w przeglądarce: `mapa_czujnikow.py`, `mapa_luk.py`, `mapa_oszacowania.py`.
- Podgląd surowych odpowiedzi API: `podglad_sensor_community.py`, `podglad_gios.py`.
- Zadania używane przez kolektor: `zapisz_sensor_community.py`, `zapisz_open_meteo.py`.

## Development, testy i CI

```bash
pip install -r scripts/requirements.txt -r ml_alg/requirements.txt -r requirements-dev.txt
ruff check .                      # lint
pytest                            # testy jednostkowe (bez sieci i bazy)
# + test integracyjny potoku SQL - tworzy i usuwa wlasna baze aq_test_*, danych w `aq` nie rusza:
POSTGRES_HOST=localhost POSTGRES_USER=aq POSTGRES_PASSWORD=... POSTGRES_DB=aq pytest
```

- **Zaleznosci**: dopisuj w `*/requirements.in`; `requirements.txt` to wygenerowany plik z wersjami
  (polecenie w jego naglowku). Dependabot co tydzien proponuje aktualizacje.
- **CI** (`.github/workflows/ci.yml`) przy kazdym PR: ruff, testy z PostGIS uruchomionym z `docker-compose.yml`,
  build obu obrazow i test importow w kontenerze. Po merge do `main` obrazy trafiaja do GHCR:
  `ghcr.io/mk396/aplikacja_bieganie-{collector,ml_alg}:{sha-<commit>,latest}`.
- **Docker Compose**: `docker-compose.yml` to konfiguracja produkcyjna; lokalnie automatycznie dochodzi
  `docker-compose.override.yml` (podmontowany kod `ml_alg`). Na serwerze uzywaj tylko pliku bazowego:
  `docker compose -f docker-compose.yml --profile ml pull && docker compose -f docker-compose.yml --profile ml up -d`.
