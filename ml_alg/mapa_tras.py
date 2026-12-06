"""Generuje interaktywna mape HTML (Leaflet) z:
  - porownaniem tras biegowych (najkrotsza vs biegowa: parki/sciezki + PM2.5),
  - warstwa kontroli jakosci czujnikow (sprawne, ostrzezenia o lokalnych pikach, awarie <1 ug/m3),
  - wykresem 24-godzinnej prognozy ML z podana dokladnoscia z 28-dniowej walidacji kroczacej.

Zapisuje wynik do /output/mapa_tras.html (na hoscie: Aplikacja_bieganie/output/mapa_tras.html).
Uruchomienie w Dockerze:
    docker compose --profile ml run --rm ml_alg python -u mapa_tras.py
"""
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from db import pobierz_granice_miasta
from routing import SilnikRoutingu, WynikTrasy, wypisz_porownanie

OUTPUT_DIR = Path(os.environ.get("ML_OUTPUT_DIR", "/output"))
PLIK_WYJSCIOWY = OUTPUT_DIR / "mapa_tras.html"
PLIK_RAPORTU_ML = OUTPUT_DIR / "raport_ml.json"


def _serializuj_trase(w: WynikTrasy) -> dict:
    return {
        "etykieta": w.etykieta,
        "lam": w.lam,
        "dystans_km": round(w.dystans_m / 1000.0, 2),
        "czas_min": round(w.czas_min, 1),
        "sr_pm25": round(w.sr_pm25, 1),
        "sr_pm10": round(w.sr_pm10, 1),
        "max_pm25": round(w.max_pm25, 1),
        "ekspozycja": round(w.ekspozycja_pm25, 1),
        "udzial_sciezek": round(w.udzial_sciezek_pct, 0),
        "coords": [[round(lat, 5), round(lon, 5)] for lat, lon in w.wspolrzedne],
    }


def _wczytaj_dane_prognozy() -> tuple[list[dict], str]:
    if PLIK_RAPORTU_ML.exists():
        rap = json.loads(PLIK_RAPORTU_ML.read_text(encoding="utf-8"))
        prog = rap.get("prognoza_24h", [])
        wal = rap.get("walidacja_kroczaca", {})
        opis_mae = ""
        if "+6h" in wal and "+12h" in wal:
            m6 = next((m["mae"] for m in wal["+6h"]["modele"] if "Ridge" in m["model"]), None)
            m12 = next((m["mae"] for m in wal["+12h"]["modele"] if "Ridge" in m["model"]), None)
            if m6 is not None and m12 is not None:
                opis_mae = f"Ridge (walk-forward 28 dni): MAE +6h={m6}, +12h={m12} ug/m3"
        return prog, opis_mae
    return [], ""


def wygeneruj_mape() -> Path:
    silnik = SilnikRoutingu(odfiltruj_awarie=True)

    scenariusze_def = [
        ("WIT PWr -> Park Poludniowy (~6 km)", "ab", (51.1094, 17.0598), (51.0775, 17.0110)),
        ("Rynek -> Park Szczytnicki (~3.5 km)", "ab", (51.1099, 17.0326), (51.1072, 17.0772)),
        ("Dworzec Glowny -> Park Grabiszynski (~4.5 km)", "ab", (51.0987, 17.0366), (51.0910, 16.9850)),
        ("Petla biegowa ~5 km (start: WIT PWr)", "loop", (51.1094, 17.0598), None),
    ]

    scenariusze = []
    for nazwa, typ, start, end in scenariusze_def:
        if typ == "ab":
            baza = silnik.wyznacz_trase(start[0], start[1], end[0], end[1], lam=0.0, etykieta="Najkrotsza")
            biegowa = silnik.wyznacz_trase(start[0], start[1], end[0], end[1], lam=2.0, etykieta="Biegowa (parki+PM2.5)")
        else:
            baza = silnik.wyznacz_petle(start[0], start[1], cel_km=5.0, lam=0.0)
            biegowa = silnik.wyznacz_petle(start[0], start[1], cel_km=5.0, lam=2.0)

        wypisz_porownanie(nazwa, [baza, biegowa])
        scenariusze.append({
            "nazwa": nazwa,
            "typ": typ,
            "baza": _serializuj_trase(baza),
            "biegowa": _serializuj_trase(biegowa),
        })

    granica = pobierz_granice_miasta()
    siatka_raw = silnik.siatka_aktywna
    prognoza_24h, opis_walidacji = _wczytaj_dane_prognozy()

    czas = max((p["computed_at"] for p in siatka_raw if p.get("computed_at")), default=None)
    czas_str = czas.astimezone(ZoneInfo("Europe/Warsaw")).strftime("%Y-%m-%d %H:%M") if czas else "-"

    dane = {
        "czas": czas_str,
        "opis_walidacji": opis_walidacji,
        "granica": granica,
        "siatka": [
            {
                "lat": round(p["lat"], 5),
                "lon": round(p["lon"], 5),
                "pm25": round(p["pm25"], 1),
                "w": round(p["bg_weight"], 2),
            }
            for p in siatka_raw
        ],
        "czujniki": [
            {
                "id": c["id"],
                "lat": round(c["lat"], 5),
                "lon": round(c["lon"], 5),
                "pm25": round(c["pm25"], 1),
            }
            for c in silnik.czujniki_sprawne
            if c.get("status") != "ostrzezenie"
        ],
        "ostrzezenia": [
            {
                "id": c["id"],
                "lat": round(c["lat"], 5),
                "lon": round(c["lon"], 5),
                "pm25": round(c["pm25"], 1),
                "powod": c["powod"],
            }
            for c in silnik.czujniki_ostrzezenia
        ],
        "awarie": [
            {
                "id": c["id"],
                "lat": round(c["lat"], 5),
                "lon": round(c["lon"], 5),
                "pm25": round(c["pm25"], 1),
                "powod": c["powod"],
            }
            for c in silnik.czujniki_awarie
        ],
        "prognoza_24h": prognoza_24h,
        "scenariusze": scenariusze,
    }

    PLIK_WYJSCIOWY.parent.mkdir(parents=True, exist_ok=True)
    PLIK_WYJSCIOWY.write_text(SZABLON.replace("__DANE__", json.dumps(dane)), encoding="utf-8")
    print(f"\n[mapa_tras] Zapisano mape: {PLIK_WYJSCIOWY}")
    return PLIK_WYJSCIOWY


SZABLON = """<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="utf-8">
  <title>Trasy biegowe i prognoza PM2.5 - Wroclaw</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <style>
    * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
    html, body { height: 100%; margin: 0; display: flex; }
    #panel {
      width: 370px; padding: 14px; background: #0f172a; color: #f1f5f9;
      overflow-y: auto; display: flex; flex-direction: column; gap: 11px;
    }
    #mapa { flex: 1; height: 100%; }
    h2 { margin: 0; font-size: 17px; color: #38bdf8; }
    .sub { font-size: 12px; color: #94a3b8; }
    .btn {
      width: 100%; text-align: left; padding: 9px 11px; border-radius: 8px;
      border: 1px solid #334155; background: #1e293b; color: #e2e8f0;
      cursor: pointer; font-size: 12.5px; transition: background 0.15s;
    }
    .btn:hover { background: #334155; }
    .btn.active { border-color: #22c55e; background: #14532d; color: #fff; font-weight: 600; }
    .card { background: #1e293b; border-radius: 8px; padding: 11px; font-size: 12.5px; }
    table { width: 100%; border-collapse: collapse; margin-top: 6px; font-size: 12px; }
    th, td { padding: 4.5px 4px; border-bottom: 1px solid #334155; text-align: right; }
    th:first-child, td:first-child { text-align: left; }
    .badge-good { color: #4ade80; font-weight: 700; }
    .badge-warn { color: #facc15; font-weight: 700; }
    .gpx-btn {
      margin-top: 9px; width: 100%; padding: 7px; border: none; border-radius: 6px;
      background: #0284c7; color: #fff; font-weight: 600; cursor: pointer;
    }
    .gpx-btn:hover { background: #0369a1; }
    .bars { display: flex; align-items: flex-end; gap: 3px; height: 64px; margin-top: 8px; padding-top: 6px; }
    .bar-wrap { flex: 1; display: flex; flex-direction: column; align-items: center; height: 100%; justify-content: flex-end; }
    .bar { width: 100%; border-radius: 3px 3px 0 0; min-height: 4px; }
    .bar-lbl { font-size: 9px; color: #94a3b8; margin-top: 3px; }
    .legenda { background: white; padding: 8px 10px; line-height: 1.5; border-radius: 6px; color: #111; font-size: 12px; }
    .legenda i { display: inline-block; width: 12px; height: 12px; margin-right: 6px; vertical-align: middle; }
  </style>
</head>
<body>
  <div id="panel">
    <div>
      <h2>Trasy Biegowe i Prognoza PM2.5</h2>
      <div class="sub">Wroclaw &bull; OSM + PostGIS + Prognoza ML 24h<br>Stan bazy: <span id="czas"></span></div>
    </div>
    <div id="scenariusze" style="display:flex;flex-direction:column;gap:5px;"></div>
    <div class="card" id="statystyki"></div>
    <div class="card" id="prognozaCard"></div>
    <div class="card" style="font-size:11.5px;color:#cbd5e1;line-height:1.5;">
      <b>Oznaczenia:</b><br>
      <span style="color:#ef4444;font-weight:700;">&#9473;&#9473;</span> Najkrotsza (czysta dlugosc)<br>
      <span style="color:#22c55e;font-weight:700;">&#9473;&#9473;</span> Biegowa (parki/sciezki + PM2.5)<br>
      <span style="color:#facc15;font-weight:700;">&#9679;</span> Ostrzezenie: lokalny pik (<span id="nWarn">0</span>, zachowane)<br>
      <span style="color:#d946ef;font-weight:700;">&#10006;</span> Awaria czujnika &lt;1 &micro;g/m&sup3; (<span id="nAw">0</span>, wykluczone)
    </div>
  </div>
  <div id="mapa"></div>
<script>
  const dane = __DANE__;
  document.getElementById('czas').textContent = dane.czas;
  document.getElementById('nWarn').textContent = dane.ostrzezenia.length;
  document.getElementById('nAw').textContent = dane.awarie.length;

  const mapa = L.map('mapa').setView([51.105, 17.04], 13);
  L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19, attribution: '&copy; OpenStreetMap contributors'
  }).addTo(mapa);

  const KLASY = [
    [10, '#22c55e', '0-10'],
    [20, '#a3e635', '10-20'],
    [30, '#facc15', '20-30'],
    [40, '#fb923c', '30-40'],
    [Infinity, '#ef4444', '&gt;40']
  ];
  function kolor(pm25) { return KLASY.find(k => pm25 <= k[0])[1]; }

  const warstwaSmog = L.layerGroup().addTo(mapa);
  L.geoJSON(dane.granica, {style: {color: '#475569', weight: 1.5, fill: false}}).addTo(warstwaSmog);
  dane.siatka.forEach(p => {
    const krycie = 0.45 - 0.22 * (p.w || 0);
    L.circle([p.lat, p.lon], {
      radius: 260, stroke: false, fillColor: kolor(p.pm25), fillOpacity: krycie
    }).addTo(warstwaSmog).bindPopup('<b>PM2.5 (IDW): ' + p.pm25 + ' &micro;g/m&sup3;</b>');
  });

  const warstwaCzujniki = L.layerGroup().addTo(mapa);
  dane.czujniki.forEach(c => {
    L.circleMarker([c.lat, c.lon], {
      radius: 5, color: '#0f172a', weight: 1.5, fillColor: kolor(c.pm25), fillOpacity: 1
    }).addTo(warstwaCzujniki).bindPopup('<b>Czujnik #' + c.id + '</b><br>PM2.5: ' + c.pm25 + ' &micro;g/m&sup3;');
  });

  const warstwaOstrz = L.layerGroup().addTo(mapa);
  dane.ostrzezenia.forEach(o => {
    L.circleMarker([o.lat, o.lon], {
      radius: 7, color: '#facc15', weight: 2.5, fillColor: kolor(o.pm25), fillOpacity: 1
    }).addTo(warstwaOstrz).bindPopup(
      '<b>Ostrzezenie (lokalny pik) #' + o.id + '</b><br>' + o.powod
    );
  });

  const warstwaAwarie = L.layerGroup().addTo(mapa);
  dane.awarie.forEach(a => {
    L.circleMarker([a.lat, a.lon], {
      radius: 8, color: '#d946ef', weight: 2.5, dashArray: '3 3', fillColor: '#1e1b4b', fillOpacity: 0.9
    }).addTo(warstwaAwarie).bindPopup(
      '<b style="color:#c026d3;">AWARIA CZUJNIKA #' + a.id + '</b><br>' + a.powod
    );
  });

  L.control.layers(null, {
    'Siatka PM2.5 (IDW)': warstwaSmog,
    'Czujniki sprawne': warstwaCzujniki,
    'Ostrzezenia (lokalne piki)': warstwaOstrz,
    'Awarie (<1 ug/m3)': warstwaAwarie
  }).addTo(mapa);

  if (dane.prognoza_24h && dane.prognoza_24h.length) {
    const p24 = dane.prognoza_24h.slice(0, 24);
    const maxV = Math.max(...p24.map(x => x.pm25_ml), 20);
    const best = p24.reduce((a, b) => a.pm25_ml <= b.pm25_ml ? a : b);
    const barsHtml = p24.map((x, idx) => {
      const hPct = Math.max(8, Math.round((x.pm25_ml / maxV) * 100));
      const lbl = (idx % 4 === 0) ? x.godzina_etykieta.slice(0, 2) : '';
      const border = (x.czas_lokalny === best.czas_lokalny) ? 'outline:2px solid #fff;' : '';
      return `<div class="bar-wrap" title="${x.czas_lokalny}: ${x.pm25_ml} ug/m3 (temp ${x.temp_c} C, wiatr ${x.wiatr_kmh} km/h)">
        <div class="bar" style="height:${hPct}%;background:${kolor(x.pm25_ml)};${border}"></div>
        <div class="bar-lbl">${lbl}</div>
      </div>`;
    }).join('');
    document.getElementById('prognozaCard').innerHTML = `
      <b>Kiedy biegac? Prognoza ML 24h</b>
      <div style="font-size:11.5px;color:#cbd5e1;margin-top:3px;">
        Najlepsza pora: <span class="badge-good">${best.czas_lokalny.slice(11)} (${best.pm25_ml} &micro;g/m&sup3;)</span><br>
        <span style="color:#94a3b8;font-size:10.5px;">${dane.opis_walidacji}</span>
      </div>
      <div class="bars">${barsHtml}</div>
    `;
  }

  const warstwaTrasy = L.layerGroup().addTo(mapa);

  function pobierzGPX(trasa, nazwa) {
    const pts = trasa.coords.map(c => `      <trkpt lat="${c[0]}" lon="${c[1]}"></trkpt>`).join('\\n');
    const gpx = `<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="AplikacjaBieganie-MLAlg">
  <trk><name>${nazwa}</name><trkseg>
${pts}
  </trkseg></trk>
</gpx>`;
    const blob = new Blob([gpx], {type: 'application/gpx+xml'});
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'trasa_biegowa.gpx';
    a.click();
  }

  function pokazScenariusz(idx) {
    document.querySelectorAll('.btn').forEach((b, i) => b.classList.toggle('active', i === idx));
    warstwaTrasy.clearLayers();
    const s = dane.scenariusze[idx];

    L.polyline(s.baza.coords, {
      color: '#ef4444', weight: 4.5, opacity: 0.85, dashArray: '8 6'
    }).addTo(warstwaTrasy);
    L.polyline(s.biegowa.coords, {
      color: '#16a34a', weight: 5.5, opacity: 0.95
    }).addTo(warstwaTrasy);

    const start = s.biegowa.coords[0];
    const koniec = s.biegowa.coords[s.biegowa.coords.length - 1];
    L.circleMarker(start, {radius: 7, color: '#fff', weight: 2, fillColor: '#0284c7', fillOpacity: 1})
      .addTo(warstwaTrasy).bindPopup('<b>Start</b>');
    if (s.typ === 'ab') {
      L.circleMarker(koniec, {radius: 7, color: '#fff', weight: 2, fillColor: '#16a34a', fillOpacity: 1})
        .addTo(warstwaTrasy).bindPopup('<b>Meta</b>');
    }

    mapa.fitBounds(L.latLngBounds(s.baza.coords.concat(s.biegowa.coords)), {padding: [40, 40]});

    const dDist = ((s.biegowa.dystans_km - s.baza.dystans_km) / s.baza.dystans_km * 100);
    const dExp = ((s.biegowa.ekspozycja - s.baza.ekspozycja) / s.baza.ekspozycja * 100);

    document.getElementById('statystyki').innerHTML = `
      <b>${s.nazwa}</b>
      <table>
        <tr><th>Metryka</th><th>Najkrotsza</th><th>Biegowa</th></tr>
        <tr><td>Dystans</td><td>${s.baza.dystans_km} km</td><td>${s.biegowa.dystans_km} km (${dDist >= 0 ? '+' : ''}${dDist.toFixed(1)}%)</td></tr>
        <tr><td>Czas (6:00/km)</td><td>${s.baza.czas_min} min</td><td>${s.biegowa.czas_min} min</td></tr>
        <tr><td>Parki / sciezki</td><td>${s.baza.udzial_sciezek}%</td><td class="badge-good">${s.biegowa.udzial_sciezek}%</td></tr>
        <tr><td>Sr. PM2.5</td><td>${s.baza.sr_pm25} &micro;g/m&sup3;</td><td>${s.biegowa.sr_pm25} &micro;g/m&sup3;</td></tr>
        <tr><td>Ekspozycja</td><td>${s.baza.ekspozycja}</td><td>${s.biegowa.ekspozycja} (${dExp >= 0 ? '+' : ''}${dExp.toFixed(1)}%)</td></tr>
      </table>
      <button class="gpx-btn" id="gpxBtn">Pobierz trase biegowa (.GPX)</button>
    `;
    document.getElementById('gpxBtn').onclick = () => pobierzGPX(s.biegowa, s.nazwa);
  }

  const lista = document.getElementById('scenariusze');
  dane.scenariusze.forEach((s, i) => {
    const btn = document.createElement('button');
    btn.className = 'btn';
    btn.textContent = s.nazwa;
    btn.onclick = () => pokazScenariusz(i);
    lista.appendChild(btn);
  });

  const legenda = L.control({position: 'bottomright'});
  legenda.onAdd = function () {
    const div = L.DomUtil.create('div', 'legenda');
    div.innerHTML = '<b>PM2.5 (&micro;g/m&sup3;)</b><br>' +
      KLASY.map(k => '<i style="background:' + k[1] + '"></i>' + k[2]).join('<br>');
    return div;
  };
  legenda.addTo(mapa);

  pokazScenariusz(0);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    wygeneruj_mape()
