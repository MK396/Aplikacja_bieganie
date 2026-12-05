"""Kolektor: cyklicznie pobiera dane, zapisuje je do bazy i przelicza oszacowanie.

  co 15 minut: czujniki Sensor.Community -> measurements, potem refresh_grid_pm()
  co 1 godz. : tlo Open-Meteo            -> background_pm,  potem refresh_grid_pm()

Uruchomienie lokalnie (z aktywnym .venv):
    python scripts/kolektor.py            # petla bez konca, Ctrl+C konczy
    python scripts/kolektor.py --once     # jeden przebieg obu zadan i koniec (test)
W Dockerze startuje sam jako usluga "collector" (docker compose up -d).
"""
import argparse
import logging
import time

from zapisz_open_meteo import pobierz as pobierz_tlo
from zapisz_open_meteo import zapisz as zapisz_tlo
from zapisz_sensor_community import pobierz_najnowsze, polacz_z_baza
from zapisz_sensor_community import zapisz as zapisz_czujniki

INTERWAL_CZUJNIKI = 15 * 60
INTERWAL_TLO = 60 * 60

log = logging.getLogger("kolektor")


def odswiez_oszacowanie(conn) -> None:
    """Przelicza IDW (funkcja SQL refresh_grid_pm) dla calej siatki."""
    with conn.cursor() as cur:
        cur.execute("SELECT refresh_grid_pm()")
        punkty = cur.fetchone()[0]
    conn.commit()
    log.info("Oszacowanie przeliczone dla %s punktow siatki", punkty)


def zadanie_czujniki() -> None:
    rekordy = pobierz_najnowsze()
    with polacz_z_baza() as conn:
        stacje, nowe = zapisz_czujniki(conn, rekordy)
        log.info("Czujniki: przetworzono %s, nowych pomiarow %s", stacje, nowe)
        odswiez_oszacowanie(conn)


def zadanie_tlo() -> None:
    odpowiedzi = pobierz_tlo()
    with polacz_z_baza() as conn:
        punkty, godziny = zapisz_tlo(conn, odpowiedzi)
        log.info("Tlo: %s punktow, %s godzin", punkty, godziny)
        odswiez_oszacowanie(conn)


def uruchom(nazwa: str, zadanie) -> None:
    """Blad jednego zadania (np. brak sieci) nie moze zatrzymac kolektora."""
    try:
        zadanie()
    except Exception:
        log.exception("Zadanie '%s' zakonczone bledem - sprobuje przy nastepnym cyklu", nazwa)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="jeden przebieg i koniec")
    argumenty = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    # najpierw tlo, zeby pierwsze oszacowanie od razu je mialo
    uruchom("tlo", zadanie_tlo)
    uruchom("czujniki", zadanie_czujniki)
    if argumenty.once:
        return

    nastepne_tlo = time.monotonic() + INTERWAL_TLO
    nastepne_czujniki = time.monotonic() + INTERWAL_CZUJNIKI
    while True:
        time.sleep(5)
        teraz = time.monotonic()
        if teraz >= nastepne_tlo:
            uruchom("tlo", zadanie_tlo)
            nastepne_tlo = time.monotonic() + INTERWAL_TLO
        if teraz >= nastepne_czujniki:
            uruchom("czujniki", zadanie_czujniki)
            nastepne_czujniki = time.monotonic() + INTERWAL_CZUJNIKI


if __name__ == "__main__":
    main()
