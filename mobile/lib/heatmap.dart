// Ciagla warstwa PM2.5: interpolacja dwuliniowa miedzy punktami regularnej siatki.
import 'dart:typed_data';
import 'dart:ui' as ui;

import 'package:flutter_map/flutter_map.dart';
import 'package:latlong2/latlong.dart';
import 'package:material_ui/material_ui.dart';

import 'mock_api.dart';

/// Na ile czesci dzielimy bok komorki siatki.
const _steps = 6;

const _stops = [
  (5.0, Color(0xFF22C55E)),
  (15.0, Color(0xFFA3E635)),
  (25.0, Color(0xFFFACC15)),
  (35.0, Color(0xFFFB923C)),
  (45.0, Color(0xFFEF4444)),
];

/// Plynna skala barw (srodki klas z [pm25Color] w home_page.dart).
Color pm25Gradient(double pm) {
  if (pm <= _stops.first.$1) return _stops.first.$2;
  for (var i = 1; i < _stops.length; i++) {
    final (high, highColor) = _stops[i];
    final (low, lowColor) = _stops[i - 1];
    if (pm <= high) {
      return Color.lerp(lowColor, highColor, (pm - low) / (high - low))!;
    }
  }
  return _stops.last.$2;
}

/// Wartosc w punkcie o ulamkowych indeksach [row], [col] siatki.
double bilinear(List<List<double>> values, double row, double col) {
  final r = row.floor().clamp(0, values.length - 2);
  final c = col.floor().clamp(0, values[0].length - 2);
  final tr = row - r;
  final tc = col - c;
  final south = values[r][c] * (1 - tc) + values[r][c + 1] * tc;
  final north = values[r + 1][c] * (1 - tc) + values[r + 1][c + 1] * tc;
  return south * (1 - tr) + north * tr;
}

class HeatmapLayer extends StatelessWidget {
  const HeatmapLayer({super.key, required this.grid});

  final PmGrid grid;

  @override
  Widget build(BuildContext context) {
    return CustomPaint(
      size: Size.infinite,
      painter: _HeatmapPainter(grid, MapCamera.of(context)),
    );
  }
}

class _HeatmapPainter extends CustomPainter {
  const _HeatmapPainter(this.grid, this.camera);

  final PmGrid grid;
  final MapCamera camera;

  @override
  void paint(Canvas canvas, Size size) {
    final rows = (grid.values.length - 1) * _steps + 1;
    final cols = (grid.values[0].length - 1) * _steps + 1;
    final positions = <Offset>[];
    final colors = <Color>[];

    for (var i = 0; i < rows; i++) {
      final row = i / _steps;
      for (var j = 0; j < cols; j++) {
        final col = j / _steps;
        final point = LatLng(
          grid.south + row * grid.latStep,
          grid.west + col * grid.lonStep,
        );
        positions.add(camera.latLngToScreenOffset(point));
        colors.add(
          pm25Gradient(bilinear(grid.values, row, col)).withValues(alpha: 0.4),
        );
      }
    }

    // dwa trojkaty na kazde male pole; kolory przenikaja miedzy wierzcholkami
    final indices = <int>[];
    for (var i = 0; i < rows - 1; i++) {
      for (var j = 0; j < cols - 1; j++) {
        final a = i * cols + j;
        final b = a + cols;
        indices.addAll([a, a + 1, b, a + 1, b + 1, b]);
      }
    }

    canvas.drawVertices(
      ui.Vertices(
        ui.VertexMode.triangles,
        positions,
        colors: colors,
        indices: Uint16List.fromList(indices),
      ),
      BlendMode.dst,
      Paint(),
    );
  }

  @override
  bool shouldRepaint(_HeatmapPainter old) =>
      old.grid != grid || old.camera != camera;
}
