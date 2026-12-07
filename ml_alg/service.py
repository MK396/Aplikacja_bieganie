"""Mikroserwis HTTP modułu ML/Alg z endpointami JSON oraz panelem diagnostycznym.

Uruchomienie w Dockerze:
    docker compose --profile ml up -d --build ml_alg
Panel testowy: http://localhost:8090/
"""
import json
import math
import os
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import numpy as np

from db import pobierz_granice_miasta
from historia import pobierz_szereg_miejski
from mapa_tras import _serializuj_trase, _wczytaj_dane_prognozy
from ml_model import prognozuj_24h
from routing import SilnikRoutingu

PORT = int(os.environ.get("ML_ALG_PORT", "8090"))
REFRESH_TTL_S = int(os.environ.get("ML_REFRESH_TTL_S", "300"))
FORECAST_TTL_S = int(os.environ.get("ML_FORECAST_TTL_S", "3600"))
OUTPUT_DIR = Path(os.environ.get("ML_OUTPUT_DIR", "/output"))
RAPORT_ML_PATH = OUTPUT_DIR / "raport_ml.json"

# Zakres wspolrzednych okolic Wroclawia do walidacji wejscia HTTP
WROCLAW_LAT_MIN, WROCLAW_LAT_MAX = 50.90, 51.30
WROCLAW_LON_MIN, WROCLAW_LON_MAX = 16.70, 17.30


class StanSerwisu:
    """Przechowuje w pamieci graf OSM, siatke PM2.5, kontrole jakosci oraz prognoze 24h."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.silnik = SilnikRoutingu(odfiltruj_awarie=True)
        self.granica = pobierz_granice_miasta()
        self._ostatnie_odswiezenie = time.monotonic()
        self._ostatnia_prognoza = 0.0

        prog, opis_wal = self._wczytaj_swieza_prognoze_z_pliku()
        if not prog:
            prog, opis_wal = self._policz_prognoze_na_zywo()
        self.prognoza_24h = prog
        self.opis_walidacji = opis_wal or "Ridge (28 dni historii)"
        self._ostatnia_prognoza = time.monotonic()

    def _wczytaj_swieza_prognoze_z_pliku(self) -> tuple[list[dict], str]:
        if not RAPORT_ML_PATH.exists():
            return [], ""
        wiek_s = time.time() - RAPORT_ML_PATH.stat().st_mtime
        if wiek_s > 2 * 3600:
            return [], ""
        return _wczytaj_dane_prognozy()

    def _policz_prognoze_na_zywo(self) -> tuple[list[dict], str]:
        print("[service] Liczenie swiezej prognozy 24h na zywo (Ridge, 28 dni)...")
        dane_hist = pobierz_szereg_miejski(dni=28, n_stacji=16)
        mediana = (
            float(np.median([c["pm25"] for c in self.silnik.czujniki_sprawne]))
            if self.silnik.czujniki_sprawne
            else None
        )
        prog = prognozuj_24h(dane_hist["szereg"], dane_hist["prognoza_wejscie"], biezace_pm25=mediana)
        _, opis_z_pliku = _wczytaj_dane_prognozy()
        return prog, opis_z_pliku or "Ridge (28 dni historii - tryb live)"

    def odswiez_jesli_potrzeba(self) -> None:
        with self._lock:
            teraz = time.monotonic()
            if teraz - self._ostatnie_odswiezenie >= REFRESH_TTL_S:
                try:
                    self.silnik.odswiez_jakosc_powietrza(odfiltruj_awarie=True)
                    self._ostatnie_odswiezenie = teraz
                except Exception as exc:
                    print(f"[service] Ostrzezenie: nie udalo sie odswiezyc danych z PostGIS: {exc}")
            if teraz - self._ostatnia_prognoza >= FORECAST_TTL_S:
                try:
                    self.prognoza_24h, self.opis_walidacji = self._policz_prognoze_na_zywo()
                    self._ostatnia_prognoza = teraz
                except Exception as exc:
                    print(f"[service] Ostrzezenie: nie udalo sie odswiezyc prognozy 24h: {exc}")

    def czas_bazy_str(self) -> str:
        czas = max(
            (p["computed_at"] for p in self.silnik.siatka_aktywna if p.get("computed_at")),
            default=None,
        )
        if not czas:
            return "-"
        return czas.astimezone(ZoneInfo("Europe/Warsaw")).strftime("%Y-%m-%d %H:%M")

    def health(self) -> dict:
        self.odswiez_jesli_potrzeba()
        with self._lock:
            return {
                "status": "ok",
                "nodes": self.silnik.G.number_of_nodes(),
                "edges": self.silnik.G.number_of_edges(),
                "grid_points": len(self.silnik.siatka_aktywna),
                "sensors_ok": len(self.silnik.czujniki_sprawne),
                "sensors_ostrzezenia": len(self.silnik.czujniki_ostrzezenia),
                "sensors_awarie": len(self.silnik.czujniki_awarie),
                "czas_bazy": self.czas_bazy_str(),
            }

    def state(self) -> dict:
        self.odswiez_jesli_potrzeba()
        with self._lock:
            return {
                "czas": self.czas_bazy_str(),
                "opis_walidacji": self.opis_walidacji,
                "granica": self.granica,
                "siatka": [
                    {
                        "lat": round(p["lat"], 5),
                        "lon": round(p["lon"], 5),
                        "pm25": round(p["pm25"], 1),
                        "w": round(p["bg_weight"], 2),
                    }
                    for p in self.silnik.siatka_aktywna
                ],
                "czujniki": [
                    {
                        "id": c["id"],
                        "lat": round(c["lat"], 5),
                        "lon": round(c["lon"], 5),
                        "pm25": round(c["pm25"], 1),
                    }
                    for c in self.silnik.czujniki_sprawne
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
                    for c in self.silnik.czujniki_ostrzezenia
                ],
                "awarie": [
                    {
                        "id": c["id"],
                        "lat": round(c["lat"], 5),
                        "lon": round(c["lon"], 5),
                        "pm25": round(c["pm25"], 1),
                        "powod": c["powod"],
                    }
                    for c in self.silnik.czujniki_awarie
                ],
                "prognoza_24h": self.prognoza_24h,
            }

    def qc(self) -> dict:
        self.odswiez_jesli_potrzeba()
        with self._lock:
            return {
                "czas": self.czas_bazy_str(),
                "n_sprawnych": len(self.silnik.czujniki_sprawne),
                "n_ostrzezen": len(self.silnik.czujniki_ostrzezenia),
                "n_awarii": len(self.silnik.czujniki_awarie),
                "sprawne": self.silnik.czujniki_sprawne,
                "ostrzezenia": self.silnik.czujniki_ostrzezenia,
                "awarie": self.silnik.czujniki_awarie,
            }

    def forecast(self) -> dict:
        if not self.prognoza_24h:
            with self._lock:
                self.prognoza_24h, self.opis_walidacji = self._policz_prognoze_na_zywo()
        posort = sorted(self.prognoza_24h, key=lambda x: x["pm25_ml"])
        return {
            "model": self.opis_walidacji,
            "najlepsza_pora": posort[0] if posort else None,
            "najgorsza_pora": posort[-1] if posort else None,
            "top3_najczystsze": posort[:3],
            "prognoza_24h": self.prognoza_24h,
        }

    def route(self, start_lat: float, start_lon: float, end_lat: float, end_lon: float, lam: float) -> dict:
        self.odswiez_jesli_potrzeba()
        t0 = time.perf_counter()
        with self._lock:
            baza = self.silnik.wyznacz_trase(
                start_lat, start_lon, end_lat, end_lon, lam=0.0, etykieta="Najkrotsza"
            )
            biegowa = self.silnik.wyznacz_trase(
                start_lat, start_lon, end_lat, end_lon, lam=lam, etykieta=f"Biegowa (lam={lam:g})"
            )
        dt_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "typ": "ab",
            "baza": _serializuj_trase(baza),
            "biegowa": _serializuj_trase(biegowa),
            "compute_ms": dt_ms,
        }

    def loop(self, lat: float, lon: float, km: float, lam: float) -> dict:
        self.odswiez_jesli_potrzeba()
        cel_km = min(20.0, max(1.5, km))
        t0 = time.perf_counter()
        with self._lock:
            baza = self.silnik.wyznacz_petle(lat, lon, cel_km=cel_km, lam=0.0)
            biegowa = self.silnik.wyznacz_petle(lat, lon, cel_km=cel_km, lam=lam)
        dt_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "typ": "loop",
            "cel_km": cel_km,
            "baza": _serializuj_trase(baza),
            "biegowa": _serializuj_trase(biegowa),
            "compute_ms": dt_ms,
        }


def _param_float(params: dict[str, list[str]], nazwa: str, domyslna: float | None = None) -> float:
    raw = params.get(nazwa, [None])[0]
    if raw is None:
        if domyslna is None:
            raise ValueError(f"Brak wymaganego parametru '{nazwa}'")
        return domyslna
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"Nieprawidlowa wartosc parametru '{nazwa}'")
    return val


def _sprawdz_wroclaw(lat: float, lon: float, etykieta: str) -> None:
    if not (WROCLAW_LAT_MIN <= lat <= WROCLAW_LAT_MAX and WROCLAW_LON_MIN <= lon <= WROCLAW_LON_MAX):
        raise ValueError(
            f"Punkt '{etykieta}' ({lat:.4f}, {lon:.4f}) lezy poza obslugiwanym obszarem Wroclawia"
        )


def utworz_handler(stan: StanSerwisu):
    class MlAlgHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, html: str) -> None:
            body = html.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            params = parse_qs(parsed.query)

            try:
                if path == "/":
                    self._send_html(HTML_PANEL)
                elif path == "/favicon.ico":
                    self.send_response(HTTPStatus.NO_CONTENT)
                    self.end_headers()
                elif path == "/health":
                    self._send_json(HTTPStatus.OK, stan.health())
                elif path == "/state":
                    self._send_json(HTTPStatus.OK, stan.state())
                elif path == "/qc":
                    self._send_json(HTTPStatus.OK, stan.qc())
                elif path == "/forecast":
                    self._send_json(HTTPStatus.OK, stan.forecast())
                elif path == "/route":
                    s_lat = _param_float(params, "start_lat")
                    s_lon = _param_float(params, "start_lon")
                    e_lat = _param_float(params, "end_lat")
                    e_lon = _param_float(params, "end_lon")
                    _sprawdz_wroclaw(s_lat, s_lon, "start")
                    _sprawdz_wroclaw(e_lat, e_lon, "end")
                    lam = _param_float(params, "lam", 2.0)
                    if lam < 0.0 or lam > 20.0:
                        raise ValueError("Parametr 'lam' musi byc w przedziale [0, 20]")
                    self._send_json(HTTPStatus.OK, stan.route(s_lat, s_lon, e_lat, e_lon, lam))
                elif path == "/loop":
                    lat = _param_float(params, "lat")
                    lon = _param_float(params, "lon")
                    _sprawdz_wroclaw(lat, lon, "start")
                    km = _param_float(params, "km", 5.0)
                    lam = _param_float(params, "lam", 2.0)
                    if lam < 0.0 or lam > 20.0:
                        raise ValueError("Parametr 'lam' musi byc w przedziale [0, 20]")
                    self._send_json(HTTPStatus.OK, stan.loop(lat, lon, km, lam))
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Nieznany endpoint: {path}"})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        def log_message(self, fmt: str, *args) -> None:
            print(f"[http] {self.address_string()} - {fmt % args}")

    return MlAlgHandler


HTML_PANEL = r"""<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="utf-8">
  <title>Panel diagnostyczny mikroserwisu ml_alg (Wrocław)</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <style>
    * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
    html, body { height: 100%; margin: 0; display: flex; }
    #panel {
      width: 390px; padding: 14px; background: #0f172a; color: #f1f5f9;
      overflow-y: auto; display: flex; flex-direction: column; gap: 10px;
    }
    #mapa { flex: 1; height: 100%; cursor: crosshair; }
    h2 { margin: 0; font-size: 17px; color: #38bdf8; }
    .proto-badge {
      display: inline-block; font-size: 10.5px; padding: 2px 7px; border-radius: 999px;
      background: #1e293b; border: 1px solid #38bdf8; color: #7dd3fc; margin-bottom: 4px;
    }
    .sub { font-size: 12px; color: #94a3b8; }
    .card { background: #1e293b; border-radius: 8px; padding: 11px; font-size: 12.5px; }
    .tabs { display: flex; gap: 6px; }
    .tab {
      flex: 1; padding: 8px; border-radius: 6px; border: 1px solid #334155;
      background: #0f172a; color: #cbd5e1; cursor: pointer; font-weight: 600; font-size: 12.5px;
    }
    .tab.active { background: #0284c7; border-color: #38bdf8; color: #fff; }
    .preset-row { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 8px; }
    .preset-btn {
      padding: 5px 8px; border-radius: 6px; border: 1px solid #334155;
      background: #0f172a; color: #e2e8f0; cursor: pointer; font-size: 11.5px;
    }
    .preset-btn:hover { background: #334155; }
    .slider-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: 8px; }
    input[type="range"] { flex: 1; accent-color: #38bdf8; }
    .api-bar {
      font-family: ui-monospace, Consolas, monospace; font-size: 11px;
      background: #020617; color: #a5f3fc; padding: 7px 9px; border-radius: 6px;
      border: 1px solid #1e293b; word-break: break-all;
    }
    table { width: 100%; border-collapse: collapse; margin-top: 6px; font-size: 12px; }
    th, td { padding: 4.5px 4px; border-bottom: 1px solid #334155; text-align: right; }
    th:first-child, td:first-child { text-align: left; }
    .badge-good { color: #4ade80; font-weight: 700; }
    .gpx-btn {
      margin-top: 9px; width: 100%; padding: 7px; border: none; border-radius: 6px;
      background: #0284c7; color: #fff; font-weight: 600; cursor: pointer;
    }
    .gpx-btn:hover { background: #0369a1; }
    .bars { display: flex; align-items: flex-end; gap: 3px; height: 60px; margin-top: 8px; padding-top: 6px; }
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
      <span class="proto-badge">Panel testowy usługi ML/Alg (prototyp)</span>
      <h2>Mikroserwis ml_alg &bull; Wrocław</h2>
      <div class="sub">OSM + PostGIS PM2.5 + Prognoza Ridge 24h<br>Stan bazy: <span id="czas">ładowanie...</span></div>
    </div>

    <div class="card">
      <div class="tabs">
        <button class="tab active" id="tabAB">Trasa A &rarr; B</button>
        <button class="tab" id="tabLoop">Pętla biegowa</button>
      </div>
      <div id="instrukcja" style="margin-top:8px;color:#cbd5e1;font-size:12px;">
        Kliknij <b>Start</b> i <b>Metę</b> na mapie (3. klik zaczyna nową parę).
      </div>
      <div id="loopControl" style="display:none;" class="slider-row">
        <span>Dystans: <b id="kmVal">5.0</b> km</span>
        <input type="range" id="kmSlider" min="3" max="12" step="0.5" value="5">
      </div>
      <div class="slider-row">
        <span>Waga PM2.5 (&lambda;): <b id="lamVal">2.0</b></span>
        <input type="range" id="lamSlider" min="0.5" max="6" step="0.5" value="2">
      </div>
      <div class="preset-row" id="presets">
        <button class="preset-btn" data-preset="wit">WIT &rarr; Park Południowy</button>
        <button class="preset-btn" data-preset="dworzec">Dworzec &rarr; Park Grabiszyński</button>
        <button class="preset-btn" data-preset="rynek">Rynek &rarr; Pergola</button>
      </div>
    </div>

    <div class="api-bar" id="apiStatus">Oczekiwanie na wybór punktów...</div>
    <div class="card" id="statystyki">Wybierz trasę z przycisków powyżej lub kliknij punkty na mapie.</div>
    <div class="card" id="prognozaCard">Ładowanie prognozy 24h...</div>

    <div class="card" style="font-size:11.5px;color:#cbd5e1;line-height:1.5;">
      <b>Oznaczenia:</b><br>
      <span style="color:#ef4444;font-weight:700;">&#9473;&#9473;</span> Najkrótsza / bazowa (&lambda;=0)<br>
      <span style="color:#22c55e;font-weight:700;">&#9473;&#9473;</span> Biegowa (parki/ścieżki + PM2.5)<br>
      <span style="color:#facc15;font-weight:700;">&#9679;</span> Ostrzeżenie: lokalny pik (<span id="nWarn">0</span>, zachowane)<br>
      <span style="color:#d946ef;font-weight:700;">&#10006;</span> Awaria czujnika &lt;1 &micro;g/m&sup3; (<span id="nAw">0</span>, wykluczone)
    </div>
  </div>
  <div id="mapa"></div>
<script>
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
  const warstwaCzujniki = L.layerGroup().addTo(mapa);
  const warstwaOstrz = L.layerGroup().addTo(mapa);
  const warstwaAwarie = L.layerGroup().addTo(mapa);
  const warstwaTrasy = L.layerGroup().addTo(mapa);
  const warstwaMarkery = L.layerGroup().addTo(mapa);

  L.control.layers(null, {
    'Siatka PM2.5 (IDW)': warstwaSmog,
    'Czujniki sprawne': warstwaCzujniki,
    'Ostrzeżenia (lokalne piki)': warstwaOstrz,
    'Awarie (<1 ug/m3)': warstwaAwarie
  }).addTo(mapa);

  const legenda = L.control({position: 'bottomright'});
  legenda.onAdd = function () {
    const div = L.DomUtil.create('div', 'legenda');
    div.innerHTML = '<b>PM2.5 (&micro;g/m&sup3;)</b><br>' +
      KLASY.map(k => '<i style="background:' + k[1] + '"></i>' + k[2]).join('<br>');
    return div;
  };
  legenda.addTo(mapa);

  let tryb = 'ab';
  let startPt = [51.1094, 17.0598];
  let endPt = [51.0775, 17.0110];
  let ostatniaTrasaBiegowa = null;

  const PRESETY = {
    wit:     { s: [51.1094, 17.0598], e: [51.0775, 17.0110], nazwa: 'WIT PWr -> Park Południowy' },
    dworzec: { s: [51.0987, 17.0366], e: [51.0910, 16.9850], nazwa: 'Dworzec Główny -> Park Grabiszyński' },
    rynek:   { s: [51.1099, 17.0326], e: [51.1072, 17.0772], nazwa: 'Rynek -> Pergola (Park Szczytnicki)' }
  };

  function ustawTryb(nowy) {
    tryb = nowy;
    document.getElementById('tabAB').classList.toggle('active', tryb === 'ab');
    document.getElementById('tabLoop').classList.toggle('active', tryb === 'loop');
    document.getElementById('loopControl').style.display = tryb === 'loop' ? 'flex' : 'none';
    document.getElementById('presets').style.display = tryb === 'ab' ? 'flex' : 'none';
    document.getElementById('instrukcja').innerHTML = tryb === 'ab'
      ? 'Kliknij <b>Start</b> i <b>Metę</b> na mapie (3. klik zaczyna nową parę).'
      : 'Kliknij punkt <b>Startu</b> pętli na mapie i wybierz dystans.';
    if (tryb === 'loop' && startPt) {
      odpytajPetle();
    } else if (tryb === 'ab' && startPt && endPt) {
      odpytajTrase();
    }
  }

  document.getElementById('tabAB').onclick = () => ustawTryb('ab');
  document.getElementById('tabLoop').onclick = () => ustawTryb('loop');

  const lamSlider = document.getElementById('lamSlider');
  const kmSlider = document.getElementById('kmSlider');
  lamSlider.oninput = () => { document.getElementById('lamVal').textContent = Number(lamSlider.value).toFixed(1); };
  lamSlider.onchange = () => (tryb === 'ab' ? odpytajTrase() : odpytajPetle());
  kmSlider.oninput = () => { document.getElementById('kmVal').textContent = Number(kmSlider.value).toFixed(1); };
  kmSlider.onchange = () => { if (tryb === 'loop') odpytajPetle(); };

  document.querySelectorAll('.preset-btn').forEach(btn => {
    btn.onclick = () => {
      const p = PRESETY[btn.dataset.preset];
      startPt = p.s;
      endPt = p.e;
      rysujMarkery();
      odpytajTrase(p.nazwa);
    };
  });

  function rysujMarkery() {
    warstwaMarkery.clearLayers();
    if (startPt) {
      L.circleMarker(startPt, {radius: 7, color: '#fff', weight: 2, fillColor: '#0284c7', fillOpacity: 1})
        .addTo(warstwaMarkery).bindPopup('<b>Start</b>');
    }
    if (tryb === 'ab' && endPt) {
      L.circleMarker(endPt, {radius: 7, color: '#fff', weight: 2, fillColor: '#16a34a', fillOpacity: 1})
        .addTo(warstwaMarkery).bindPopup('<b>Meta</b>');
    }
  }

  mapa.on('click', ev => {
    const pt = [Number(ev.latlng.lat.toFixed(5)), Number(ev.latlng.lng.toFixed(5))];
    if (tryb === 'loop') {
      startPt = pt;
      rysujMarkery();
      odpytajPetle();
      return;
    }
    if (startPt && endPt) {
      startPt = pt;
      endPt = null;
      warstwaTrasy.clearLayers();
      rysujMarkery();
      document.getElementById('statystyki').innerHTML = 'Start ustawiony. Teraz kliknij <b>Metę</b> na mapie.';
    } else if (!startPt) {
      startPt = pt;
      rysujMarkery();
    } else {
      endPt = pt;
      rysujMarkery();
      odpytajTrase();
    }
  });

  async function odpytajTrase(tytul) {
    if (!startPt || !endPt) return;
    const lam = lamSlider.value;
    const url = `/route?start_lat=${startPt[0]}&start_lon=${startPt[1]}&end_lat=${endPt[0]}&end_lon=${endPt[1]}&lam=${lam}`;
    document.getElementById('apiStatus').textContent = `GET ${url} ...`;
    const res = await fetch(url);
    const data = await res.json();
    if (!res.ok) {
      document.getElementById('apiStatus').textContent = `Błąd ${res.status}: ${data.error}`;
      return;
    }
    document.getElementById('apiStatus').textContent = `GET ${url} -> 200 OK (${data.compute_ms} ms)`;
    pokazWynik(data, tytul || `Trasa (${startPt[0].toFixed(3)}, ${startPt[1].toFixed(3)}) -> (${endPt[0].toFixed(3)}, ${endPt[1].toFixed(3)})`);
  }

  async function odpytajPetle() {
    if (!startPt) return;
    const km = kmSlider.value;
    const lam = lamSlider.value;
    const url = `/loop?lat=${startPt[0]}&lon=${startPt[1]}&km=${km}&lam=${lam}`;
    document.getElementById('apiStatus').textContent = `GET ${url} ...`;
    const res = await fetch(url);
    const data = await res.json();
    if (!res.ok) {
      document.getElementById('apiStatus').textContent = `Błąd ${res.status}: ${data.error}`;
      return;
    }
    document.getElementById('apiStatus').textContent = `GET ${url} -> 200 OK (${data.compute_ms} ms)`;
    pokazWynik(data, `Pętla biegowa ~${km} km (${startPt[0].toFixed(4)}, ${startPt[1].toFixed(4)})`);
  }

  function pokazWynik(data, nazwa) {
    warstwaTrasy.clearLayers();
    ostatniaTrasaBiegowa = { trasa: data.biegowa, nazwa };

    L.polyline(data.baza.coords, {
      color: '#ef4444', weight: 4.5, opacity: 0.85, dashArray: '8 6'
    }).addTo(warstwaTrasy);
    L.polyline(data.biegowa.coords, {
      color: '#16a34a', weight: 5.5, opacity: 0.95
    }).addTo(warstwaTrasy);

    rysujMarkery();
    mapa.fitBounds(L.latLngBounds(data.baza.coords.concat(data.biegowa.coords)), {padding: [40, 40]});

    const dDist = data.baza.dystans_km > 0 ? ((data.biegowa.dystans_km - data.baza.dystans_km) / data.baza.dystans_km * 100) : 0;
    const dExp = data.baza.ekspozycja > 0 ? ((data.biegowa.ekspozycja - data.baza.ekspozycja) / data.baza.ekspozycja * 100) : 0;
    const kolBaza = data.typ === 'loop' ? 'Bazowa' : 'Najkrótsza';
    const kolBieg = data.typ === 'loop' ? 'Zdrowa' : 'Biegowa';

    document.getElementById('statystyki').innerHTML = `
      <b>${nazwa}</b>
      <table>
        <tr><th>Metryka</th><th>${kolBaza}</th><th>${kolBieg}</th></tr>
        <tr><td>Dystans</td><td>${data.baza.dystans_km} km</td><td>${data.biegowa.dystans_km} km (${dDist >= 0 ? '+' : ''}${dDist.toFixed(1)}%)</td></tr>
        <tr><td>Czas (6:00/km)</td><td>${data.baza.czas_min} min</td><td>${data.biegowa.czas_min} min</td></tr>
        <tr><td>Parki / ścieżki</td><td>${data.baza.udzial_sciezek}%</td><td class="badge-good">${data.biegowa.udzial_sciezek}%</td></tr>
        <tr><td>Śr. PM2.5</td><td>${data.baza.sr_pm25} &micro;g/m&sup3;</td><td>${data.biegowa.sr_pm25} &micro;g/m&sup3;</td></tr>
        <tr><td>Ekspozycja</td><td>${data.baza.ekspozycja}</td><td>${data.biegowa.ekspozycja} (${dExp >= 0 ? '+' : ''}${dExp.toFixed(1)}%)</td></tr>
      </table>
      <button class="gpx-btn" id="gpxBtn">Pobierz trasę biegową (.GPX)</button>
    `;
    document.getElementById('gpxBtn').onclick = () => pobierzGPX(ostatniaTrasaBiegowa.trasa, ostatniaTrasaBiegowa.nazwa);
  }

  function pobierzGPX(trasa, nazwa) {
    const pts = trasa.coords.map(c => `      <trkpt lat="${c[0]}" lon="${c[1]}"></trkpt>`).join('\n');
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

  async function zaladujStanPoczatkowy() {
    const res = await fetch('/state');
    const dane = await res.json();
    document.getElementById('czas').textContent = dane.czas;
    document.getElementById('nWarn').textContent = dane.ostrzezenia.length;
    document.getElementById('nAw').textContent = dane.awarie.length;

    L.geoJSON(dane.granica, {style: {color: '#475569', weight: 1.5, fill: false}}).addTo(warstwaSmog);
    dane.siatka.forEach(p => {
      const krycie = 0.45 - 0.22 * (p.w || 0);
      L.circle([p.lat, p.lon], {
        radius: 260, stroke: false, fillColor: kolor(p.pm25), fillOpacity: krycie
      }).addTo(warstwaSmog).bindPopup('<b>PM2.5 (IDW): ' + p.pm25 + ' &micro;g/m&sup3;</b>');
    });

    dane.czujniki.forEach(c => {
      L.circleMarker([c.lat, c.lon], {
        radius: 5, color: '#0f172a', weight: 1.5, fillColor: kolor(c.pm25), fillOpacity: 1
      }).addTo(warstwaCzujniki).bindPopup('<b>Czujnik #' + c.id + '</b><br>PM2.5: ' + c.pm25 + ' &micro;g/m&sup3;');
    });

    dane.ostrzezenia.forEach(o => {
      L.circleMarker([o.lat, o.lon], {
        radius: 7, color: '#facc15', weight: 2.5, fillColor: kolor(o.pm25), fillOpacity: 1
      }).addTo(warstwaOstrz).bindPopup('<b>Ostrzeżenie (lokalny pik) #' + o.id + '</b><br>' + o.powod);
    });

    dane.awarie.forEach(a => {
      L.circleMarker([a.lat, a.lon], {
        radius: 8, color: '#d946ef', weight: 2.5, dashArray: '3 3', fillColor: '#1e1b4b', fillOpacity: 0.9
      }).addTo(warstwaAwarie).bindPopup('<b style="color:#c026d3;">AWARIA CZUJNIKA #' + a.id + '</b><br>' + a.powod);
    });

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
        <b>Kiedy biegać? Prognoza ML 24h</b>
        <div style="font-size:11.5px;color:#cbd5e1;margin-top:3px;">
          Najlepsza pora: <span class="badge-good">${best.czas_lokalny.slice(11)} (${best.pm25_ml} &micro;g/m&sup3;)</span><br>
          <span style="color:#94a3b8;font-size:10.5px;">${dane.opis_walidacji}</span>
        </div>
        <div class="bars">${barsHtml}</div>
      `;
    }

    rysujMarkery();
    odpytajTrase('WIT PWr -> Park Południowy');
  }

  zaladujStanPoczatkowy();
</script>
</body>
</html>
"""


def main() -> None:
    stan = StanSerwisu()
    serwer = ThreadingHTTPServer(("0.0.0.0", PORT), utworz_handler(stan))
    serwer.daemon_threads = True
    print(f"[service] Mikroserwis ml_alg slucha na http://0.0.0.0:{PORT} (panel: http://localhost:{PORT}/)")
    try:
        serwer.serve_forever()
    except KeyboardInterrupt:
        print("\n[service] Zatrzymano mikroserwis.")


if __name__ == "__main__":
    main()
