# Repository context

Single source of truth for what this repo is and how it works. It describes the tree of the commit
that contains it, so it changes in the same commit as the code (rules in `/CLAUDE.md`).
First written against `3665d31` (main, 2026-12-08), from reading the code. Nothing was run.

## 1. Purpose

Running app for Wrocław that is aware of air quality: estimates PM2.5/PM10 across the city, plans
running routes that prefer parks and cleaner air, and forecasts when to run in the next 24 h.

University project: PWr course "Projektowanie usług dziedzinowych w Infrastrukturze Chmurowej",
2026/27 winter (spec PDF in `docs/`). Graded on semester work, final report, a working
service/application and subject knowledge. Using several data sources and external systems is
rewarded. Report, sources and code are due before the last class (2 February 2027 per the schedule table).

## 2. Conventions

- Code identifiers, comments, docstrings, log messages, docs and commit messages are in **Polish**.
- Python files and SQL comments use ASCII only (no diacritics), with a few exceptions
  (e.g. `service.py` panel HTML, `"Wrocław"` as a data value). READMEs use full Polish.
- Commit subjects are prefixed by module, e.g. `ml_alg: ...`. Work lands through PRs to `main`.
- Remote repo: `MK396` on GitHub.
- Python has no tests, linter config or pinned versions; `mobile/` has its own tests and lints.
  The only CI is the context check.
- A PR that changes code must also change this file, or carry `[no-context]` in its title.

## 3. Layout

| Path | Content |
|---|---|
| `docker-compose.yml` | `db`, `collector`, `ml_alg` (profile `ml`); volumes `pgdata`, `ml_cache` |
| `.env.example` | `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `POSTGRES_PORT` |
| `db/init/001_tables.sql` | `stations`, `measurements` (runs only on a fresh volume, not re-runnable) |
| `db/init/002_pipeline.sql` | background tables, validation views, `grid_pm`, `refresh_grid_pm()`, `air_at()`; idempotent |
| `db/siatka.sql` | builds `grid_points` (500 m grid); **manual**, needs stations and `city_boundary` |
| `scripts/` | data module: collector, ingest jobs, map and API preview tools |
| `ml_alg/` | ML/algorithm module: routing, sensor QC, forecast, HTTP service |
| `mobile/` | Flutter app prototype on mock data (section 12) |
| `README.md`, `ml_alg/README.md` | user-facing docs of the two modules (Polish) |
| `docs/` | course spec PDF (tracked although `.gitignore` has `*.pdf`) |
| `output/` | generated maps and reports, gitignored |
| `.context/` | this file and `check.sh` (staleness check) |
| `.github/workflows/context.yml` | runs `check.sh` on pull requests |
| `.claude/settings.json` | Claude Code `SessionStart` hook running `check.sh` |

## 4. Data flow

```
Sensor.Community (15 min) -> stations, measurements --+
Open-Meteo CAMS  (1 h)    -> background_pm -----------+-> refresh_grid_pm() -> grid_pm -> air_at()
                                                                                  |
OSM walk graph (cached) --------------------------------> ml_alg service :8090 <--+
Sensor.Community archive + Open-Meteo weather/CAMS -----> 24 h forecast
```

## 5. Data module (`scripts/`, `db/`)

- Containers use Python 3.12; `scripts` depends on `requests`, `psycopg[binary]`.
- `kolektor.py`: loop (or `--once`). A failing job is logged and retried next cycle.
- `zapisz_sensor_community.py`: SDS011 sensors in box lat 50.98..51.22, lon 16.80..17.18; skips
  indoor; `P1` = PM10, `P2` = PM2.5. Also defines `polacz_z_baza()` used by all scripts.
- `zapisz_open_meteo.py`: 15 CAMS grid points (3 lat x 5 lon, 0.1 deg), upsert.
- `granica_wroclawia.py`: city boundary from Nominatim into `city_boundary` (EPSG:2180); this
  script creates that table.
- `mapa_czujnikow.py` / `mapa_luk.py` / `mapa_oszacowania.py`: HTML maps on ports 8000/8001/8002.
- `podglad_sensor_community.py`, `podglad_gios.py`: raw API previews. GIOŚ data is not ingested.

### Database rules

- Valid measurement (`valid_measurements`): both values present, 0..1000, PM2.5 <= PM10 + 1.
  `latest_valid_measurements` adds an age limit of 60 min. Raw rows are never deleted.
- `latest_background`: newest value per point, at most 6 h old.
- `refresh_grid_pm(k=5, p=2, d_near=1000, d_far=5000)`: IDW over the nearest sensors, blended
  linearly into the background from 1 km (0 %) to 5 km (100 %). `grid_pm` is overwritten in place.
- `air_at(lat, lon)` returns the nearest grid point's values plus confidence fields
  (`nearest_sensor_m`, `bg_weight`, `n_sensors`, `computed_at`, `grid_offset_m`).
- CRS: `stations.geom` and `background_points.geom` are EPSG:4326 (lon, lat);
  `grid_points.geom`, `city_boundary.geom` and `geom_2180` columns are EPSG:2180 (metres).
- Rebuilding the grid truncates `grid_pm`; the collector refills it on its next cycle.

## 6. ML module (`ml_alg/`)

Depends on osmnx, networkx, scipy, numpy, scikit-learn, shapely, psycopg, requests
(`requests` is imported but not listed in `ml_alg/requirements.txt`).
Modules import each other by flat name, so they run from inside `ml_alg/`.

| File | Role |
|---|---|
| `db.py` | DB connection (env `POSTGRES_*` overrides root `.env`), boundary and grid readers |
| `graph.py` | OSM walk graph, **5.5 km radius** around (51.105, 17.040), largest strongly connected component, pickled |
| `routing.py` | `SilnikRoutingu`: A->B routes and loops |
| `ml_model.py` | sensor QC, LOOCV spatial audit, walk-forward evaluation, 24 h forecast, report |
| `historia.py` | 28-day hourly city-median series from 16 spread-out stations; 6 h cache |
| `service.py` | stdlib `ThreadingHTTPServer`, JSON API, inline Leaflet diagnostic panel |
| `mapa_tras.py` | static comparison map; also holds helpers imported by `service.py` |

### Routing

- `lambda = 0`: cost = length (shortest path).
- `lambda > 0`: `length * road_weight * (1 + lambda * (pm25 / 25)^2)`.
- Road weight: footway/path/pedestrian/track/cycleway/bridleway/steps 0.85; tertiary 1.15;
  secondary 1.35; primary 1.60; trunk 1.75; other 1.0.
- Loops: tries 8 directions with two waypoints, penalises reused edges (x3.5), scores by PM2.5,
  path share and distance error. Pace for time estimates is 6:00/km.
- Costs are written onto the shared graph, so calls must be serialised (the service holds a lock).

### Sensor QC and grid

- Failure (excluded): PM2.5 < 1.0 while the city median > 5.
- Warning (kept): robust Z > 3.2 versus 6 neighbours and value > 2.2 x local median + 10.
- With no failures, routing uses SQL `grid_pm`. With failures it recomputes IDW (k=5, p=2) in Python.

### Forecast

- Series: Sensor.Community archive plus local DB, with Open-Meteo CAMS and weather.
- Evaluation: 5-fold expanding window with gap = horizon, horizons +3/+6/+12/+24 h; Ridge, HGB and
  their blend against CAMS, CAMS + bias, persistence and lag-24h.
- Served forecast: one Ridge model per horizon h = 1..24.
- `python ml_model.py` writes `output/raport_ml.json`; the service reuses it if under 2 h old.

### HTTP API (port 8090, bound to 127.0.0.1 on the host)

| Endpoint | Parameters |
|---|---|
| `/` | diagnostic panel (HTML) |
| `/health`, `/state`, `/qc`, `/forecast` | none |
| `/route` | `start_lat`, `start_lon`, `end_lat`, `end_lon`, `lam` (0..20, default 2) |
| `/loop` | `lat`, `lon`, `km` (clamped 1.5..20, default 5), `lam` (0..20, default 2) |

Accepted coordinates: lat 50.90..51.30, lon 16.70..17.30. Errors: 400 bad input, 500 otherwise.
Env: `ML_ALG_PORT` (compose host port), `ML_REFRESH_TTL_S` (300), `ML_FORECAST_TTL_S` (3600),
`ML_CACHE_DIR` (`/cache`), `ML_OUTPUT_DIR` (`/output`). Compose does not pass the TTL or output
variables into the container.

## 7. Running

First-time setup (order matters; derived from the code and file headers, not tested):

```bash
cp .env.example .env                      # set POSTGRES_PASSWORD
docker compose up -d --build              # db + collector
python -m venv .venv && .venv/bin/pip install -r scripts/requirements.txt
.venv/bin/python scripts/granica_wroclawia.py
docker compose exec -T db psql -U aq -d aq < db/siatka.sql   # needs stations already collected
docker compose --profile ml up -d --build # adds ml_alg on http://localhost:8090/
```

Until the grid exists, the collector saves data but logs an error from `refresh_grid_pm()`.

```bash
docker compose --profile ml run --rm ml_alg python -u ml_model.py    # QC, evaluation, report
docker compose --profile ml run --rm ml_alg python -u mapa_tras.py   # output/mapa_tras.html
docker compose --profile ml run --rm ml_alg python -u routing.py     # console routing test
```

`./ml_alg` is mounted over `/app`: restart the container to apply code changes. The collector copies
its code into the image, so it needs a rebuild.

## 8. Known issues and gaps

Found by reading the code, not reproduced at runtime. Remove entries when fixed.

- When QC finds failures, the recomputed grid drops the Open-Meteo background blend but keeps the
  SQL `bg_weight`, `dist_m` and `n_sensors`, so confidence fields no longer match the values.
- The routing graph covers 5.5 km from the centre, but the API accepts a much larger box; outside
  points snap silently to the nearest graph node.
- `/forecast` does not trigger the TTL refresh, so it can be stale if no other endpoint is called.
- Refresh (including a live forecast with network downloads) runs inside a request while holding
  the service lock.
- `prognozuj_24h` docstring says Ridge + HGB blend; the code uses Ridge only.
- `db.pobierz_czujniki` appears unused (`ml_model.py` has its own query).
- DB connection and `.env` parsing are duplicated in `ml_alg/db.py` and `scripts/zapisz_sensor_community.py`.
- `README.md` has no setup instructions.
- Forecast evaluation takes weather and CAMS for `t+h` from Open-Meteo `past_days` data, not from
  forecasts issued at `t`, so its results are probably optimistic.
- The routing "path share" counts any footway or cycleway, including pavements beside busy roads;
  it is not a measure of park coverage.

## 9. Open pull requests, not on `main` (as of 2026-12-08, re-check with git)

- `origin/feat/tests`: pytest tests, GitHub Actions CI, `pyproject.toml`, `requirements-dev.txt`.
- `origin/feat/reproducible-builds`: pinned dependencies, GHCR images, dependabot, dev/prod compose split.

## 10. Deployment readiness (assessed 2026-12-08, not tried)

Target under consideration: Azure, e.g. one Linux VM with Docker Compose. Nothing is deployed.
Enough for a private demo through an SSH tunnel to port 8090; not ready for public access.

- `db` has no `restart:` policy, so it stays down after a host reboot.
- A new server needs the manual boundary and grid setup (section 7).
- Public access also needs HTTPS and a reverse proxy, authentication and rate limiting.
- Route requests are serialised by one lock; 500 responses return the raw exception text.
- No database backups or retention of old measurements.

## 11. Course report

Written in Polish in LaTeX on Overleaf, outside this repo. Reviewed from a source download on
2026-12-08 (text and architecture diagrams); it may have changed since.

- Covered: architecture and data model, environmental data module, ML module.
- Differs from the code: describes pgRouting, `osm2pgrouting`, `nodes`/`roads` tables, traffic data,
  a separate backend API, a frontend and cloud deployment, none of which are on `main`
  (the only client is the mock mobile prototype, section 12); the ERD shows
  a foreign key on `grid_pm.grid_id` that the SQL does not have.
- To check: conclusions about spatial accuracy and forecast gain against their own tables; the
  results table omits the blend model; the background drop after QC exclusion is not mentioned.
- Still needed for the final report (course spec): task list per author, introduction, literature
  review, problem definition, scope, test plan and results, conclusions.

## 12. Mobile app prototype (`mobile/`)

Flutter (written with 3.50.1; Material comes from the `material_ui` package), `flutter_map` and
`latlong2`. Targets Android, iOS, Linux. One screen, Polish UI: map with PM2.5 layer, A-to-B route,
loop, comparison table, 24 h forecast bars. **All data is mocked**; only map tiles use the network.

| File | Role |
|---|---|
| `lib/main.dart` | app root, injects the API |
| `lib/mock_api.dart` | `RunApi` interface, models, `MockApi` (invented values, routes ignore streets) |
| `lib/home_page.dart` | the screen |
| `lib/heatmap.dart` | PM2.5 layer, bilinear interpolation over a regular lat/lon grid |
| `test/widget_test.dart` | interpolation; mock loop length; A-to-B and loop screen smoke test |

To connect the real service, add an HTTP implementation of `RunApi` and error and loading states.
The heatmap needs a regular lat/lon grid (`PmGrid`); the backend grid is regular in EPSG:2180 and
clipped to the city, so it must be resampled first.
The `ml_alg` port is bound to `127.0.0.1`, so a physical phone cannot reach it as configured.

Run from `mobile/`: `flutter run -d linux`, `flutter test`, `flutter analyze`. Android and iOS
builds have not been tried.
