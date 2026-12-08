import 'package:flutter_test/flutter_test.dart';
import 'package:latlong2/latlong.dart';
import 'package:material_ui/material_ui.dart';

import 'package:aplikacja_bieganie/heatmap.dart';
import 'package:aplikacja_bieganie/main.dart';
import 'package:aplikacja_bieganie/mock_api.dart';

void main() {
  test('atrapa: petla ma dlugosc zblizona do zadanej', () async {
    const start = LatLng(51.1094, 17.0598);
    final pair = await const MockApi().loop(start, 5, 2);

    expect(pair.base.distanceKm, closeTo(5, 0.1));
    expect(pair.base.coords.first.latitude, closeTo(start.latitude, 1e-5));
    expect(pair.base.coords.first.longitude, closeTo(start.longitude, 1e-5));
  });

  test('interpolacja dwuliniowa miedzy punktami siatki', () {
    const values = [
      [0.0, 10.0],
      [20.0, 30.0],
    ];
    expect(bilinear(values, 0, 0), 0);
    expect(bilinear(values, 1, 1), 30);
    expect(bilinear(values, 0, 0.5), 5);
    expect(bilinear(values, 0.5, 0.5), 15);
  });

  testWidgets('ekran: porownanie tras i przelaczenie na petle', (tester) async {
    tester.view.physicalSize = const Size(400, 900);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);

    await tester.pumpWidget(const RunApp(api: MockApi(), showTiles: false));
    await tester.pumpAndSettle();

    expect(find.textContaining('Dane przykładowe'), findsOneWidget);
    expect(find.text('Biegowa'), findsOneWidget);
    expect(find.byType(Slider), findsOneWidget);

    await tester.tap(find.text('Pętla'));
    await tester.pumpAndSettle();

    expect(find.byType(Slider), findsNWidgets(2));
    expect(find.text('Biegowa'), findsOneWidget);
  });
}
