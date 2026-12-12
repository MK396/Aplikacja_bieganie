// Interfejs danych aplikacji i jego atrapa. Nazwy pol odpowiadaja odpowiedziom
// ml_alg/service.py, wartosci sa zmyslone.
import 'dart:math' as math;

import 'package:latlong2/latlong.dart';

class RouteVariant {
  const RouteVariant({
    required this.coords,
    required this.distanceKm,
    required this.timeMin,
    required this.meanPm25,
    required this.exposure,
    required this.pathShare,
  });

  final List<LatLng> coords;
  final double distanceKm; // dystans_km
  final double timeMin; // czas_min
  final double meanPm25; // sr_pm25
  final double exposure; // ekspozycja
  final int pathShare; // udzial_sciezek
}

/// Odpowiedz /route i /loop: trasa bazowa i biegowa.
class RoutePair {
  const RoutePair({required this.base, required this.running});

  final RouteVariant base; // baza
  final RouteVariant running; // biegowa
}

class HourForecast {
  const HourForecast({required this.label, required this.pm25});

  final String label; // godzina_etykieta
  final double pm25; // pm25_ml
}

/// Regularna siatka PM2.5; `values[wiersz][kolumna]`, od poludniowego zachodu.
class PmGrid {
  const PmGrid({
    required this.south,
    required this.west,
    required this.latStep,
    required this.lonStep,
    required this.values,
  });

  final double south;
  final double west;
  final double latStep;
  final double lonStep;
  final List<List<double>> values;
}

abstract class RunApi {
  Future<RoutePair> route(LatLng start, LatLng end, double lam);
  Future<RoutePair> loop(LatLng start, double km, double lam);
  Future<List<HourForecast>> forecast();
  Future<PmGrid> grid();
}

class MockApi implements RunApi {
  const MockApi();

  static const _distance = Distance();

  /// Gladkie, powtarzalne "pole smogu".
  static double _pm25At(LatLng p) =>
      18 + 8 * math.sin(p.latitude * 140) + 6 * math.cos(p.longitude * 90);

  static RouteVariant _describe(List<LatLng> coords, int pathShare) {
    var meters = 0.0;
    for (var i = 1; i < coords.length; i++) {
      meters += _distance.as(LengthUnit.Meter, coords[i - 1], coords[i]);
    }
    final km = meters / 1000;
    final mean = coords.map(_pm25At).reduce((a, b) => a + b) / coords.length;
    return RouteVariant(
      coords: coords,
      distanceKm: km,
      timeMin: km * 6,
      meanPm25: mean,
      exposure: km * mean,
      pathShare: pathShare,
    );
  }

  /// Linia A -> B wygieta w bok o [bend].
  static List<LatLng> _line(LatLng a, LatLng b, double bend) {
    final dLat = b.latitude - a.latitude;
    final dLon = b.longitude - a.longitude;
    return List.generate(41, (i) {
      final t = i / 40;
      final off = bend * math.sin(math.pi * t);
      return LatLng(
        a.latitude + dLat * t - dLon * off,
        a.longitude + dLon * t + dLat * off,
      );
    });
  }

  /// Okrag o obwodzie ok. [km], przechodzacy przez punkt startu.
  static List<LatLng> _circle(LatLng start, double km, double heading) {
    final r = km / (2 * math.pi) / 111.32;
    final k = math.cos(start.latitudeInRad);
    return List.generate(49, (i) {
      final a = heading + math.pi + 2 * math.pi * i / 48;
      return LatLng(
        start.latitude + r * (math.sin(heading) + math.sin(a)),
        start.longitude + r * (math.cos(heading) + math.cos(a)) / k,
      );
    });
  }

  @override
  Future<RoutePair> route(LatLng start, LatLng end, double lam) async =>
      RoutePair(
        base: _describe(_line(start, end, 0), 60),
        running: _describe(_line(start, end, 0.04 + 0.02 * lam), 90),
      );

  @override
  Future<RoutePair> loop(LatLng start, double km, double lam) async =>
      RoutePair(
        base: _describe(_circle(start, km, 0), 65),
        running: _describe(_circle(start, km * 1.05, 2), 92),
      );

  @override
  Future<List<HourForecast>> forecast() async {
    final now = DateTime.now();
    return List.generate(24, (i) {
      final hour = now.add(Duration(hours: i + 1)).hour;
      return HourForecast(
        label: '${hour.toString().padLeft(2, '0')}:00',
        pm25: 18 + 9 * math.cos((hour - 20) * math.pi / 12),
      );
    });
  }

  @override
  Future<PmGrid> grid() async => PmGrid(
    south: 51.07,
    west: 16.97,
    latStep: 0.009,
    lonStep: 0.014,
    values: [
      for (var i = 0; i < 9; i++)
        [
          for (var j = 0; j < 11; j++)
            _pm25At(LatLng(51.07 + i * 0.009, 16.97 + j * 0.014)),
        ],
    ],
  );
}
