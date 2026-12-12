import 'dart:math' as math;

import 'package:flutter_map/flutter_map.dart';
import 'package:latlong2/latlong.dart';
import 'package:material_ui/material_ui.dart';

import 'heatmap.dart';
import 'mock_api.dart';

enum Mode { ab, loop }

const _baseColor = Color(0xFFEF4444);
const _runColor = Color(0xFF16A34A);

Color pm25Color(double pm) {
  if (pm <= 10) return const Color(0xFF22C55E);
  if (pm <= 20) return const Color(0xFFA3E635);
  if (pm <= 30) return const Color(0xFFFACC15);
  if (pm <= 40) return const Color(0xFFFB923C);
  return const Color(0xFFEF4444);
}

class HomePage extends StatefulWidget {
  const HomePage({super.key, required this.api, required this.showTiles});

  final RunApi api;
  final bool showTiles;

  @override
  State<HomePage> createState() => _HomePageState();
}

class _HomePageState extends State<HomePage> {
  final _map = MapController();
  var _mapReady = false;

  var _mode = Mode.ab;
  LatLng? _start = const LatLng(51.1094, 17.0598);
  LatLng? _end = const LatLng(51.0775, 17.0110);
  var _km = 5.0;
  var _lam = 2.0;

  RoutePair? _routes;
  var _request = 0;
  PmGrid? _grid;
  List<HourForecast> _forecast = const [];

  @override
  void initState() {
    super.initState();
    widget.api.grid().then((g) {
      if (mounted) setState(() => _grid = g);
    });
    widget.api.forecast().then((f) {
      if (mounted) setState(() => _forecast = f);
    });
    _update();
  }

  @override
  void dispose() {
    _map.dispose();
    super.dispose();
  }

  Future<void> _update() async {
    final id = ++_request;
    setState(() => _routes = null);
    final start = _start;
    final end = _end;
    if (start == null || (_mode == Mode.ab && end == null)) return;

    final routes = _mode == Mode.ab
        ? await widget.api.route(start, end!, _lam)
        : await widget.api.loop(start, _km, _lam);
    // odpowiedz na starsze zapytanie ignorujemy
    if (!mounted || id != _request) return;
    setState(() => _routes = routes);
    _fit();
  }

  void _fit() {
    final routes = _routes;
    if (!_mapReady || routes == null) return;
    _map.fitCamera(
      CameraFit.coordinates(
        coordinates: [...routes.base.coords, ...routes.running.coords],
        padding: const EdgeInsets.all(40),
      ),
    );
  }

  void _onTap(LatLng point) {
    if (_mode == Mode.loop) {
      _start = point;
    } else if (_start != null && _end == null) {
      _end = point;
    } else {
      _start = point;
      _end = null;
    }
    _update();
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('Bieganie po Wrocławiu')),
      body: SafeArea(
        child: Column(
          children: [
            const _MockBanner(),
            Expanded(flex: 5, child: _buildMap()),
            Expanded(flex: 4, child: _buildPanel()),
          ],
        ),
      ),
    );
  }

  Widget _buildMap() {
    final routes = _routes;
    return FlutterMap(
      mapController: _map,
      options: MapOptions(
        initialCenter: const LatLng(51.105, 17.04),
        initialZoom: 13,
        onTap: (_, point) => _onTap(point),
        onMapReady: () {
          _mapReady = true;
          _fit();
        },
      ),
      children: [
        if (widget.showTiles)
          TileLayer(
            urlTemplate: 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
            userAgentPackageName: 'pl.aplikacjabieganie',
          ),
        if (_grid case final grid?) HeatmapLayer(grid: grid),
        if (routes != null)
          PolylineLayer(
            polylines: [
              Polyline(
                points: routes.base.coords,
                color: _baseColor,
                strokeWidth: 4,
                pattern: StrokePattern.dashed(segments: const [10, 8]),
              ),
              Polyline(
                points: routes.running.coords,
                color: _runColor,
                strokeWidth: 5,
              ),
            ],
          ),
        CircleLayer(
          circles: [
            if (_start case final start?) _marker(start, Colors.blue),
            if (_mode == Mode.ab)
              if (_end case final end?) _marker(end, _runColor),
          ],
        ),
        const Align(
          alignment: Alignment.bottomRight,
          child: ColoredBox(
            color: Colors.white70,
            child: Text(
              '© OpenStreetMap contributors',
              style: TextStyle(fontSize: 10, color: Colors.black),
            ),
          ),
        ),
      ],
    );
  }

  CircleMarker _marker(LatLng point, Color color) => CircleMarker(
    point: point,
    radius: 8,
    color: color,
    borderColor: Colors.white,
    borderStrokeWidth: 2,
  );

  Widget _buildPanel() {
    final routes = _routes;
    return ListView(
      padding: const EdgeInsets.all(12),
      children: [
        SegmentedButton<Mode>(
          segments: const [
            ButtonSegment(value: Mode.ab, label: Text('Trasa A → B')),
            ButtonSegment(value: Mode.loop, label: Text('Pętla')),
          ],
          selected: {_mode},
          onSelectionChanged: (selection) {
            _mode = selection.first;
            _update();
          },
        ),
        const SizedBox(height: 8),
        Text(
          _mode == Mode.ab
              ? 'Dotknij mapy: najpierw start, potem metę.'
              : 'Dotknij mapy, aby wybrać start pętli.',
        ),
        if (_mode == Mode.loop)
          _slider(
            'Dystans: ${_km.toStringAsFixed(1)} km',
            value: _km,
            min: 3,
            max: 12,
            divisions: 18,
            onChanged: (v) => _km = v,
          ),
        _slider(
          'Unikanie smogu (λ): ${_lam.toStringAsFixed(1)}',
          value: _lam,
          min: 0.5,
          max: 6,
          divisions: 11,
          onChanged: (v) => _lam = v,
        ),
        if (routes != null) _RouteTable(routes),
        if (_forecast.isNotEmpty) _ForecastChart(_forecast),
      ],
    );
  }

  Widget _slider(
    String label, {
    required double value,
    required double min,
    required double max,
    required int divisions,
    required ValueChanged<double> onChanged,
  }) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Padding(padding: const EdgeInsets.only(top: 8), child: Text(label)),
        Slider(
          value: value,
          min: min,
          max: max,
          divisions: divisions,
          onChanged: (v) => setState(() => onChanged(v)),
          onChangeEnd: (_) => _update(),
        ),
      ],
    );
  }
}

class _MockBanner extends StatelessWidget {
  const _MockBanner();

  @override
  Widget build(BuildContext context) {
    return Container(
      width: double.infinity,
      color: Colors.amber.shade200,
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 4),
      child: const Text(
        'Dane przykładowe: trasy nie biegną po ulicach, a stężenia są zmyślone.',
        style: TextStyle(fontSize: 12, color: Colors.black),
      ),
    );
  }
}

class _RouteTable extends StatelessWidget {
  const _RouteTable(this.routes);

  final RoutePair routes;

  @override
  Widget build(BuildContext context) {
    TableRow row(String label, String Function(RouteVariant) value) => TableRow(
      children: [
        _cell(label),
        _cell(value(routes.base), end: true),
        _cell(value(routes.running), end: true),
      ],
    );

    return Table(
      children: [
        TableRow(
          children: [
            _cell(''),
            _cell('Bazowa', end: true, color: _baseColor),
            _cell('Biegowa', end: true, color: _runColor),
          ],
        ),
        row('Dystans', (r) => '${r.distanceKm.toStringAsFixed(2)} km'),
        row('Czas (6:00/km)', (r) => '${r.timeMin.toStringAsFixed(0)} min'),
        row('Ścieżki', (r) => '${r.pathShare}%'),
        row('Śr. PM2.5', (r) => '${r.meanPm25.toStringAsFixed(1)} µg/m³'),
        row('Ekspozycja', (r) => r.exposure.toStringAsFixed(1)),
      ],
    );
  }

  Widget _cell(String text, {bool end = false, Color? color}) => Padding(
    padding: const EdgeInsets.symmetric(vertical: 3),
    child: Text(
      text,
      textAlign: end ? TextAlign.end : TextAlign.start,
      style: TextStyle(
        color: color,
        fontWeight: color == null ? null : FontWeight.bold,
      ),
    ),
  );
}

class _ForecastChart extends StatelessWidget {
  const _ForecastChart(this.hours);

  final List<HourForecast> hours;

  @override
  Widget build(BuildContext context) {
    final best = hours.reduce((a, b) => a.pm25 <= b.pm25 ? a : b);
    final top = hours.map((h) => h.pm25).reduce(math.max);
    return Padding(
      padding: const EdgeInsets.only(top: 16),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text('Kiedy biegać?', style: Theme.of(context).textTheme.titleMedium),
          Text(
            'Najlepsza pora: ${best.label} '
            '(${best.pm25.toStringAsFixed(1)} µg/m³)',
          ),
          const SizedBox(height: 8),
          SizedBox(
            height: 60,
            child: Row(
              crossAxisAlignment: CrossAxisAlignment.end,
              children: [
                for (final h in hours)
                  Expanded(
                    child: Tooltip(
                      message: '${h.label}: ${h.pm25.toStringAsFixed(1)} µg/m³',
                      child: Container(
                        height: 60 * h.pm25 / top,
                        margin: const EdgeInsets.symmetric(horizontal: 1),
                        decoration: BoxDecoration(
                          color: pm25Color(h.pm25),
                          border: h == best ? Border.all(width: 2) : null,
                        ),
                      ),
                    ),
                  ),
              ],
            ),
          ),
        ],
      ),
    );
  }
}
