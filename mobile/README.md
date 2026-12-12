# Aplikacja mobilna (prototyp na danych przykładowych)

Flutter: mapa z warstwą PM2.5, trasa A → B, pętla, prognoza 24h. Wszystkie dane pochodzą z
`lib/mock_api.dart`: **stężenia są zmyślone, a trasy nie biegną po ulicach**. Aplikacja nie łączy
się z backendem (pobiera tylko kafelki OpenStreetMap), więc nie trzeba uruchamiać Dockera.

## Jak uruchomić

1. Zainstaluj [Flutter](https://docs.flutter.dev/get-started/install) (napisane na 3.50.1) i dodaj
   `flutter/bin` do `PATH`.
2. Sprawdź środowisko: `flutter doctor`.
3. Z katalogu głównego repo:

```bash
cd mobile
flutter pub get
flutter run -d linux
```

- **Linux (sprawdzony tylko build):** potrzebne są narzędzia z sekcji "Linux toolchain" w
  `flutter doctor` (clang, cmake, ninja, GTK 3).
- **Android (nieprzetestowany):** zainstaluj Android SDK, podłącz telefon z włączonym debugowaniem
  USB albo uruchom emulator, potem `flutter devices` i `flutter run -d <id>`.
- **iOS (nieprzetestowany):** wymaga macOS i Xcode.

## Obsługa

- **Trasa A → B:** dotknij mapy, aby wybrać start, a potem metę. Kolejne dotknięcie zaczyna nową parę.
- **Pętla:** wybierz zakładkę, dotknij punktu startu i ustaw dystans.
- **λ:** siła unikania smogu.
- Prognoza 24h jest niżej na przewijanym panelu.

## Testy

```bash
flutter analyze
flutter test
```
