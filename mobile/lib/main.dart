import 'package:material_ui/material_ui.dart';

import 'home_page.dart';
import 'mock_api.dart';

void main() => runApp(const RunApp(api: MockApi()));

class RunApp extends StatelessWidget {
  const RunApp({super.key, required this.api, this.showTiles = true});

  final RunApi api;

  /// Testy wylaczaja kafelki mapy, zeby nie siegac do sieci.
  final bool showTiles;

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'Bieganie po Wrocławiu',
      theme: ThemeData(
        colorScheme: ColorScheme.fromSeed(seedColor: const Color(0xFF0284C7)),
      ),
      home: HomePage(api: api, showTiles: showTiles),
    );
  }
}
