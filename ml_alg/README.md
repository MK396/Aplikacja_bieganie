# Moduł ML / Alg (`ml_alg/`)

Moduł odpowiedzialny za algorytm wyznaczania zdrowych tras biegowych oraz uczenie maszynowe i walidację jakości powietrza na danych z PostGIS, OpenStreetMap i Open-Meteo.

## Co zawiera

1. **Filtr anomalii przestrzennych czujników (`ml_model.py`)** – wykrywa zepsute czujniki obywatelskie (np. `0.1 µg/m³` zimą wewnątrz budynku) oraz punktowe piki dymowe za pomocą odpornego przestrzennego Z-score (mediana + MAD sąsiadów).
2. **Ekstrakcja cech środowiskowych z OSM (`cechy_osm.py`)** – wylicza w promieniu 500 m długość arterii komunikacyjnych, ulic mieszkaniowych oraz udział ścieżek pieszych i terenów zielonych (Land-Use Regression).
3. **Czasowo-przestrzenny model prognostyczny (`historia.py`, `ml_model.py`)** – pobiera wielodniową historię godzinową z archiwum Sensor.Community oraz dane meteorologiczne i CAMS z Open-Meteo, trenuje `HistGradientBoostingRegressor` i generuje 24-godzinną prognozę *„kiedy najlepiej wyjść pobiegać”*.
4. **Silnik routingu ważonego PM2.5 (`graph.py`, `routing.py`)** – buduje graf pieszy Wrocławia z OpenStreetMap (`139 tys.` węzłów, `388 tys.` krawędzi, cache w wolumenie `ml_cache`), łączy go z oczyszczoną siatką PM2.5 i wyznacza trasy A→B oraz pętle biegowe omijające smog i ruchliwe arterie.
5. **Interaktywna mapa porównawcza (`mapa_tras.py`)** – generuje plik `output/mapa_tras.html` (trasy bazowe vs zdrowe, eksport `.GPX`, warstwa odrzuconych anomalii i wykres prognozy 24h).

## Uruchomienie (w Dockerze, przy działającej bazie `db`)

```powershell
# 1. Zbudowanie obrazu (jednorazowo)
docker compose --profile ml build ml_alg

# 2. Pełna ewaluacja ML (filtr anomalii + LOOCV + trening GBDT na historii + prognoza 24h -> output/raport_ml.json)
docker compose --profile ml run --rm ml_alg python -u ml_model.py

# 3. Wygenerowanie interaktywnej mapy tras i prognozy (-> output/mapa_tras.html)
docker compose --profile ml run --rm ml_alg python -u mapa_tras.py

# 4. Szybki test routingu w konsoli
docker compose --profile ml run --rm ml_alg python -u routing.py
```
