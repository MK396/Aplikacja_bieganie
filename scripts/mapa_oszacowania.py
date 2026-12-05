"""Mapa oszacowanego PM2.5 dla punktow siatki (tabela grid_pm) + aktualne czujniki.
Czyta dane Z BAZY (nic nie zapisuje).

Kolor punktu = oszacowane PM2.5. Im bardziej PRZEZROCZYSTY punkt, tym wiekszy udzial
modelu Open-Meteo w wyniku (mniej pewne oszacowanie). Klikniecie punktu pokazuje szczegoly.

Uruchomienie (z aktywnym .venv i dzialajaca baza):
    python scripts/mapa_oszacowania.py
Mapa otworzy sie pod http://localhost:8002/mapa_oszacowania.html (Ctrl+C konczy serwer).
"""
import json
import webbrowser
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from zapisz_sensor_community import polacz_z_baza

PLIK_WYJSCIOWY = Path(__file__).resolve().parent.parent / "output" / "mapa_oszacowania.html"


def zaokraglij(wartosc, miejsca=1):
    return None if wartosc is None else round(float(wartosc), miejsca)


def pobierz_dane() -> dict:
    with polacz_z_baza() as conn, conn.cursor() as cur:
        cur.execute("SELECT ST_AsGeoJSON(ST_Transform(geom, 4326)) FROM city_boundary LIMIT 1")
        granica = json.loads(cur.fetchone()[0])

        # punkty siatki przeliczamy z metrow (2180) na GPS (4326) dla mapy
        cur.execute(
            """
            SELECT ST_Y(ST_Transform(g.geom, 4326)), ST_X(ST_Transform(g.geom, 4326)),
                   p.pm25, p.pm10, p.dist_m, p.bg_weight, p.n_sensors, p.computed_at
            FROM grid_pm p
            JOIN grid_points g USING (grid_id)
            """
        )
        wiersze = cur.fetchall()
        siatka = [
            {
                "lat": lat, "lon": lon,
                "pm25": zaokraglij(pm25), "pm10": zaokraglij(pm10),
                "d": None if d is None else round(d),
                "w": zaokraglij(w, 2), "n": n,
            }
            for lat, lon, pm25, pm10, d, w, n, _ in wiersze
        ]
        czas = max((r[7] for r in wiersze), default=None)

        cur.execute(
            """
            SELECT s.external_id, ST_Y(s.geom), ST_X(s.geom), m.pm25, m.pm10
            FROM latest_valid_measurements m
            JOIN stations s USING (station_id)
            """
        )
        czujniki = [
            {"id": i, "lat": lat, "lon": lon, "pm25": zaokraglij(p25), "pm10": zaokraglij(p10)}
            for i, lat, lon, p25, p10 in cur.fetchall()
        ]

    czas_lokalny = czas.astimezone(ZoneInfo("Europe/Warsaw")).strftime("%Y-%m-%d %H:%M") if czas else "-"
    return {"granica": granica, "siatka": siatka, "czujniki": czujniki, "czas": czas_lokalny}


SZABLON = """<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="utf-8">
  <title>Oszacowane PM2.5 - Wroclaw</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <style>
    html, body, #mapa { height: 100%; margin: 0; }
    .legenda { background: white; padding: 8px 10px; line-height: 1.5; border-radius: 4px; }
    .legenda i { display: inline-block; width: 14px; height: 14px; margin-right: 6px; vertical-align: middle; }
  </style>
</head>
<body>
<div id="mapa"></div>
<script>
  const dane = __DANE__;

  const mapa = L.map('mapa').setView([51.11, 17.03], 12);
  L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19,
    attribution: '&copy; OpenStreetMap contributors'
  }).addTo(mapa);

  L.geoJSON(dane.granica, {style: {color: '#333', weight: 2, fill: false}}).addTo(mapa);

  // Kolor wedlug PM2.5 (progi dobrane dla czytelnosci mapy)
  const KLASY = [
    [5,  '#2ecc71', '0-5'],
    [10, '#a3d633', '5-10'],
    [15, '#f1c40f', '10-15'],
    [25, '#e67e22', '15-25'],
    [50, '#e74c3c', '25-50'],
    [Infinity, '#8e1b1b', '&gt;50']
  ];
  function kolor(pm25) {
    if (pm25 === null) return '#808080';
    return KLASY.find(k => pm25 <= k[0])[1];
  }
  function liczba(x, jednostka) { return x === null ? '-' : x.toFixed(1) + (jednostka || ''); }

  dane.siatka.forEach(p => {
    // przezroczystosc maleje wraz z udzialem modelu: 0 -> 0.75, 1 -> 0.30
    const krycie = 0.75 - 0.45 * (p.w === null ? 1 : p.w);
    L.circle([p.lat, p.lon], {
      radius: 250, stroke: false, fillColor: kolor(p.pm25), fillOpacity: krycie
    }).addTo(mapa).bindPopup(
      '<b>PM2.5: ' + liczba(p.pm25, ' &micro;g/m&sup3;') + '</b><br>' +
      'PM10: ' + liczba(p.pm10, ' &micro;g/m&sup3;') + '<br>' +
      'Najblizszy czujnik: ' + (p.d === null ? '-' : p.d + ' m') + '<br>' +
      'Udzial modelu: ' + Math.round((p.w || 0) * 100) + '%<br>' +
      'Uzytych czujnikow: ' + p.n
    );
  });

  dane.czujniki.forEach(c => {
    L.circleMarker([c.lat, c.lon], {
      radius: 6, color: '#000', weight: 1.5, fillColor: kolor(c.pm25), fillOpacity: 1
    }).addTo(mapa).bindPopup(
      '<b>Czujnik #' + c.id + '</b><br>' +
      'PM2.5: ' + liczba(c.pm25, ' &micro;g/m&sup3;') + '<br>' +
      'PM10: ' + liczba(c.pm10, ' &micro;g/m&sup3;')
    );
  });

  const legenda = L.control({position: 'bottomright'});
  legenda.onAdd = function () {
    const div = L.DomUtil.create('div', 'legenda');
    div.innerHTML = '<b>Oszacowane PM2.5 (&micro;g/m&sup3;)</b><br>' +
      KLASY.map(k => '<i style="background:' + k[1] + '"></i>' + k[2]).join('<br>') +
      '<br><small>Kolko z czarnym brzegiem: czujnik<br>' +
      'Blady punkt: duzy udzial modelu<br>(mniej pewne)<br>' +
      'Obliczono: ' + dane.czas + '<br>' +
      'Czujnikow: ' + dane.czujniki.length + ', punktow: ' + dane.siatka.length + '</small>';
    return div;
  };
  legenda.addTo(mapa);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    dane = pobierz_dane()
    if not dane["siatka"]:
        raise SystemExit("Tabela grid_pm jest pusta - uruchom kolektor (docker compose up -d) i sprobuj za chwile.")
    PLIK_WYJSCIOWY.parent.mkdir(exist_ok=True)
    PLIK_WYJSCIOWY.write_text(SZABLON.replace("__DANE__", json.dumps(dane)), encoding="utf-8")
    print(f"Czujnikow: {len(dane['czujniki'])}, punktow siatki: {len(dane['siatka'])}, obliczono: {dane['czas']}")

    port = 8002   # inne niz mapa_czujnikow.py (8000) i mapa_luk.py (8001)
    serwer = ThreadingHTTPServer(
        ("127.0.0.1", port), partial(SimpleHTTPRequestHandler, directory=str(PLIK_WYJSCIOWY.parent))
    )
    adres = f"http://localhost:{port}/{PLIK_WYJSCIOWY.name}"
    print(f"Mapa dziala pod adresem: {adres}\nZatrzymanie: Ctrl+C")
    webbrowser.open(adres)
    try:
        serwer.serve_forever()
    except KeyboardInterrupt:
        print("\nZatrzymano serwer.")
