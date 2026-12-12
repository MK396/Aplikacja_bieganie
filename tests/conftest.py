"""Wspolna konfiguracja testow: moduly z scripts/ i ml_alg/ sa plaskie (bez pakietu),
wiec dodajemy oba katalogi do sys.path - tak samo widza je kontenery Dockera."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for katalog in ("scripts", "ml_alg"):
    sciezka = str(ROOT / katalog)
    if sciezka not in sys.path:
        sys.path.insert(0, sciezka)
