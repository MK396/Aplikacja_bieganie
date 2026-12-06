# Moduł ML / Alg (`ml_alg/`)

Moduł odpowiedzialny za wyznaczanie tras biegowych, kontrolę jakości czujników oraz prognozowanie czasowe PM2.5 dla Wrocławia na danych z PostGIS, OpenStreetMap i Open-Meteo.

## Co zawiera i jakie problemy rozwiązuje

1. **Kontrola jakości czujników (`ml_model.py`)** – odróżnia twarde awarie sprzętowe/czujniki wewnętrzne (`< 1,0 µg/m³` przy zimowej medianie miasta `> 5 µg/m³`, wykluczane z siatki) od lokalnych pików (`Z > 3,2`), które są oznaczane ostrzeżeniem, ale zachowywane w danych.
2. **Uczciwy audyt przestrzenny LOOCV (`ml_model.py`)** – porównuje klasyczne IDW z punktem odniesienia (średnią miejską) na tym samym zbiorze sprawnych czujników. Pokazuje wprost ograniczenie obecnej sieci (~45 czujników na 293 km²): różnice na skali sąsiednich ulic są słabo rozróżnialne przestrzennie.
3. **24-godzinna prognoza czasowa „kiedy biegać” (`historia.py`, `ml_model.py`)** – buduje 28-dniowy szereg godzinowy mediany miejskiej z 16 równomiernie rozłożonych stacji Sensor.Community + pogody i CAMS z Open-Meteo (cache w `ml_cache`), a następnie ocenia modele bez przecieku danych w **5-oknowej walidacji kroczącej (walk-forward CV z buforem `gap = h`)** dla horyzontów `+3h`, `+6h`, `+12h`, `+24h` względem twardych baseline'ów (`Open-Meteo CAMS`, `CAMS + bias`, `persistence`, `lag-24h`).
4. **Silnik routingu biegowego (`graph.py`, `routing.py`)** – korzysta z grafu pieszego OSM Wrocławia (`139 tys.` węzłów, `388 tys.` krawędzi, cache w wolumenie `ml_cache`). Główny zysk dla biegacza to preferowanie parków, bulwarów i ścieżek pieszych zamiast arterii komunikacyjnych (wzrost udziału ścieżek np. z `51%` do `95%`) przy jednoczesnym uwzględnieniu makro-gradientu PM2.5 z oczyszczonej z awarii siatki IDW.
5. **Interaktywna mapa porównawcza (`mapa_tras.py`)** – generuje plik `output/mapa_tras.html` z trasami (najkrótsza vs biegowa + pętla 5 km), eksportem `.GPX`, warstwami kontroli jakości czujników oraz wykresem 24-godzinnej prognozy ML.

## Uruchomienie (w Dockerze, przy działającej bazie `db`)

```powershell
# 1. Zbudowanie obrazu (jednorazowo)
docker compose --profile ml build ml_alg

# 2. Kontrola jakosci, audyt LOOCV, 28-dniowa walidacja kroczaca i prognoza 24h (-> output/raport_ml.json)
docker compose --profile ml run --rm ml_alg python -u ml_model.py

# 3. Wygenerowanie interaktywnej mapy tras i prognozy (-> output/mapa_tras.html)
docker compose --profile ml run --rm ml_alg python -u mapa_tras.py

# 4. Szybki test routingu w konsoli
docker compose --profile ml run --rm ml_alg python -u routing.py
```
