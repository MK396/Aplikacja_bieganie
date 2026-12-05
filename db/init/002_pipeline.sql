-- Krok 4-7: tlo z modelu, walidacja, oszacowanie IDW i zapytanie o punkt.
--
-- Plik jest IDEMPOTENTNY (mozna go uruchomic ponownie na istniejacej bazie):
--   docker compose exec -T db psql -U aq -d aq < db/init/002_pipeline.sql
-- Na swiezej bazie wykona sie sam (db/init/), ale grid_points i city_boundary
-- powstaja dopiero po db/siatka.sql - funkcje sprawdzaja to dopiero przy wywolaniu.

-- ---------------------------------------------------------------
-- TLO Z MODELU (Open-Meteo / CAMS) - to NIE sa pomiary, wiec osobne tabele
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS background_points (
    point_id   SERIAL PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE,
    geom       geometry(Point, 4326) NOT NULL,
    geom_2180  geometry(Point, 2180) GENERATED ALWAYS AS (ST_Transform(geom, 2180)) STORED
);

CREATE TABLE IF NOT EXISTS background_pm (
    point_id    INT NOT NULL REFERENCES background_points (point_id) ON DELETE CASCADE,
    valid_at    TIMESTAMPTZ NOT NULL,          -- godzina, ktorej dotyczy wartosc modelu
    pm25        REAL,
    pm10        REAL,
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (point_id, valid_at)
);

-- ---------------------------------------------------------------
-- WALIDACJA: widoki zwracaja tylko poprawne i swieze pomiary.
-- Surowe dane zostaja w measurements (nic nie kasujemy).
-- ---------------------------------------------------------------
CREATE OR REPLACE VIEW valid_measurements AS
SELECT station_id, measured_at, pm25, pm10
FROM measurements
WHERE pm25 IS NOT NULL AND pm10 IS NOT NULL      -- komplet wartosci
  AND pm25 >= 0 AND pm10 >= 0                    -- nie ujemne
  AND pm25 <= 1000 AND pm10 <= 1000              -- nie absurdalnie duze
  AND pm25 <= pm10 + 1;                          -- PM2.5 nie moze przekraczac PM10 (tolerancja 1 ug/m3 na szum czujnika)

-- najnowszy poprawny odczyt kazdego czujnika, nie starszy niz godzina
CREATE OR REPLACE VIEW latest_valid_measurements AS
SELECT DISTINCT ON (station_id) station_id, measured_at, pm25, pm10
FROM valid_measurements
WHERE measured_at > now() - interval '60 minutes'
  AND measured_at <= now() + interval '5 minutes'
ORDER BY station_id, measured_at DESC;

-- najnowsza wartosc tla dla kazdego punktu (nie starsza niz 6 godzin)
CREATE OR REPLACE VIEW latest_background AS
SELECT DISTINCT ON (point_id) point_id, valid_at, pm25, pm10
FROM background_pm
WHERE valid_at <= now()
  AND valid_at > now() - interval '6 hours'
  AND pm25 IS NOT NULL AND pm10 IS NOT NULL
ORDER BY point_id, valid_at DESC;

-- ---------------------------------------------------------------
-- WYNIK: oszacowanie PM dla kazdego punktu siatki (jeden wiersz na punkt)
-- Bez FOREIGN KEY: siatka bywa budowana od nowa (db/siatka.sql).
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS grid_pm (
    grid_id     INT PRIMARY KEY,
    computed_at TIMESTAMPTZ NOT NULL,
    pm25        REAL,
    pm10        REAL,
    dist_m      REAL,        -- odleglosc do najblizszego POPRAWNEGO czujnika [m]
    n_sensors   SMALLINT,    -- ile czujnikow uzyto
    bg_weight   REAL         -- waga tla: 0 = same czujniki, 1 = sam model
);

-- ---------------------------------------------------------------
-- IDW: srednia wazona 1/odleglosc^p z k najblizszych czujnikow,
-- mieszana z tlem tym mocniej, im dalej jest najblizszy czujnik:
--   waga tla = 0 przy odleglosci <= d_near, 1 przy >= d_far (liniowo pomiedzy)
-- Zwraca liczbe zapisanych punktow.
-- ---------------------------------------------------------------
CREATE OR REPLACE FUNCTION refresh_grid_pm(
    k_nearest INT  DEFAULT 5,
    power_p   REAL DEFAULT 2,
    d_near    REAL DEFAULT 1000,
    d_far     REAL DEFAULT 5000
) RETURNS INT
LANGUAGE plpgsql AS $$
DECLARE
    v_rows INT;
BEGIN
    WITH sensors AS (
        SELECT s.geom_2180, m.pm25, m.pm10
        FROM latest_valid_measurements m
        JOIN stations s USING (station_id)
    ),
    idw AS (
        SELECT g.grid_id,
               min(nb.d)                          AS dmin,
               count(*)                           AS n_used,
               sum(nb.pm25 * nb.w) / sum(nb.w)    AS pm25,
               sum(nb.pm10 * nb.w) / sum(nb.w)    AS pm10
        FROM grid_points g
        CROSS JOIN LATERAL (
            SELECT sn.pm25,
                   sn.pm10,
                   ST_Distance(g.geom, sn.geom_2180) AS d,
                   1.0 / power(greatest(ST_Distance(g.geom, sn.geom_2180), 1.0), power_p) AS w
            FROM sensors sn
            ORDER BY g.geom <-> sn.geom_2180
            LIMIT k_nearest
        ) nb
        GROUP BY g.grid_id
    ),
    bg AS (
        SELECT g.grid_id, b.pm25, b.pm10
        FROM grid_points g
        CROSS JOIN LATERAL (
            SELECT lb.pm25, lb.pm10
            FROM latest_background lb
            JOIN background_points bp USING (point_id)
            ORDER BY g.geom <-> bp.geom_2180
            LIMIT 1
        ) b
    ),
    mixed AS (
        SELECT g.grid_id,
               idw.dmin, idw.n_used,
               idw.pm25 AS i25, idw.pm10 AS i10,
               bg.pm25  AS b25, bg.pm10  AS b10,
               CASE WHEN idw.dmin IS NULL THEN 1.0
                    ELSE least(1.0, greatest(0.0, (idw.dmin - d_near) / (d_far - d_near)))
               END AS a
        FROM grid_points g
        LEFT JOIN idw ON idw.grid_id = g.grid_id
        LEFT JOIN bg  ON bg.grid_id  = g.grid_id
    )
    INSERT INTO grid_pm (grid_id, computed_at, pm25, pm10, dist_m, n_sensors, bg_weight)
    SELECT grid_id,
           now(),
           CASE WHEN b25 IS NULL THEN i25 WHEN i25 IS NULL THEN b25 ELSE (1 - a) * i25 + a * b25 END,
           CASE WHEN b10 IS NULL THEN i10 WHEN i10 IS NULL THEN b10 ELSE (1 - a) * i10 + a * b10 END,
           dmin,
           coalesce(n_used, 0),
           CASE WHEN b25 IS NULL THEN 0 WHEN i25 IS NULL THEN 1 ELSE a END
    FROM mixed
    WHERE i25 IS NOT NULL OR b25 IS NOT NULL
    ON CONFLICT (grid_id) DO UPDATE SET
        computed_at = EXCLUDED.computed_at,
        pm25        = EXCLUDED.pm25,
        pm10        = EXCLUDED.pm10,
        dist_m      = EXCLUDED.dist_m,
        n_sensors   = EXCLUDED.n_sensors,
        bg_weight   = EXCLUDED.bg_weight;

    GET DIAGNOSTICS v_rows = ROW_COUNT;
    RETURN v_rows;
END
$$;

-- ---------------------------------------------------------------
-- ZAPYTANIE O PUNKT: to wywoluje backend. Zwraca oszacowanie dla
-- najblizszego punktu siatki, razem z miarami wiarygodnosci.
--   SELECT * FROM air_at(51.11, 17.03);   -- (lat, lon)
-- ---------------------------------------------------------------
CREATE OR REPLACE FUNCTION air_at(lat DOUBLE PRECISION, lon DOUBLE PRECISION)
RETURNS TABLE (
    pm25            REAL,
    pm10            REAL,
    nearest_sensor_m REAL,   -- odleglosc do najblizszego czujnika [m]
    bg_weight       REAL,    -- 0 = same pomiary, 1 = sam model
    n_sensors       SMALLINT,
    computed_at     TIMESTAMPTZ,
    grid_offset_m   REAL     -- ile metrow od zapytanego punktu do punktu siatki
)
LANGUAGE plpgsql STABLE AS $$
BEGIN
    RETURN QUERY
    SELECT r.pm25, r.pm10, r.dist_m, r.bg_weight, r.n_sensors, r.computed_at,
           ST_Distance(gp.geom, pt.geom)::real
    FROM (SELECT ST_Transform(ST_SetSRID(ST_MakePoint(lon, lat), 4326), 2180) AS geom) pt
    CROSS JOIN grid_pm r
    JOIN grid_points gp ON gp.grid_id = r.grid_id
    ORDER BY gp.geom <-> pt.geom
    LIMIT 1;
END
$$;
