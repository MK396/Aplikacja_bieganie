# Moduł ML / Alg (`ml_alg/`)

Mikroserwis odpowiedzialny za wyznaczanie tras biegowych, kontrolę jakości czujników oraz prognozowanie czasowe PM2.5 dla Wrocławia na danych z PostGIS, OpenStreetMap i Open-Meteo.

## Co zawiera i jakie problemy rozwiązuje

1. **Mikroserwis HTTP + panel diagnostyczny (`service.py`)** – utrzymuje graf OSM i aktualną siatkę PM2.5 w pamięci (auto-odświeżanie z PostGIS co 5 min), udostępnia lekkie endpointy REST JSON na porcie `8090` oraz prototypowy panel testowy pod `http://localhost:8090/` (klikanie dowolnych tras A→B oraz pętli na mapie).
2. **Kontrola jakości czujników (`ml_model.py`)** – odróżnia twarde awarie sprzętowe/czujniki wewnętrzne (`< 1,0 µg/m³` przy zimowej medianie miasta `> 5 µg/m³`, wykluczane z siatki) od lokalnych pików (`Z > 3,2`), które są oznaczane ostrzeżeniem, ale zachowywane w danych.
3. **Uczciwy audyt przestrzenny LOOCV (`ml_model.py`)** – porównuje klasyczne IDW z punktem odniesienia (średnią miejską) na tym samym zbiorze sprawnych czujników. Pokazuje wprost ograniczenie obecnej sieci (~45 czujników na 293 km²): różnice na skali sąsiednich ulic są słabo rozróżnialne przestrzennie.
4. **24-godzinna prognoza czasowa „kiedy biegać” (`historia.py`, `ml_model.py`)** – buduje 28-dniowy szereg godzinowy mediany miejskiej z 16 równomiernie rozłożonych stacji Sensor.Community + pogody i CAMS z Open-Meteo (cache w `ml_cache`), a następnie ocenia modele bez przecieku danych w **5-oknowej walidacji kroczącej (walk-forward CV z buforem `gap = h`)** dla horyzontów `+3h`, `+6h`, `+12h`, `+24h` względem twardych baseline'ów (`Open-Meteo CAMS`, `CAMS + bias`, `persistence`, `lag-24h`).
5. **Silnik routingu biegowego (`graph.py`, `routing.py`)** – korzysta z grafu pieszego OSM Wrocławia (`139 tys.` węzłów, `388 tys.` krawędzi, cache w wolumenie `ml_cache`). Główny zysk dla biegacza to preferowanie parków, bulwarów i ścieżek pieszych zamiast arterii komunikacyjnych (wzrost udziału ścieżek np. z `51%` do `95%`) przy jednoczesnym uwzględnieniu makro-gradientu PM2.5 z oczyszczonej z awarii siatki IDW.

## Uruchomienie mikroserwisu (Docker)

```powershell
# Uruchomienie całego stosu wraz z mikroserwisem ml_alg (port 8090):
docker compose --profile ml up -d --build
```

Panel testowy działa pod adresem: `http://localhost:8090/`

### Endpointy HTTP JSON

- `GET /health` – status usługi, liczba węzłów/krawędzi grafu i statystyki kontroli jakości czujników
- `GET /state` – aktualna siatka PM2.5, granica Wrocławia, statusy czujników i prognoza 24h
- `GET /route?start_lat=51.1094&start_lon=17.0598&end_lat=51.0775&end_lon=17.0110&lam=2.0` – porównanie trasy najkrótszej (`lam=0`) z trasą biegową
- `GET /loop?lat=51.1094&lon=17.0598&km=5.0&lam=2.0` – pętla biegowa o zadanej długości
- `GET /forecast` – 24-godzinna prognoza `Ridge` oraz najlepsze/najgorsze okna na trening
- `GET /qc` – raport kontroli jakości czujników (`sprawne`, `ostrzezenia`, `awarie`)

## Skrypty diagnostyczne i ewaluacja offline

```powershell
# Kontrola jakości, audyt LOOCV, 28-dniowa walidacja krocząca i prognoza 24h (-> output/raport_ml.json)
docker compose --profile ml run --rm ml_alg python -u ml_model.py

# Wygenerowanie statycznej mapy porównawczej (-> output/mapa_tras.html)
docker compose --profile ml run --rm ml_alg python -u mapa_tras.py

# Szybki test routingu w konsoli
docker compose --profile ml run --rm ml_alg python -u routing.py
```
