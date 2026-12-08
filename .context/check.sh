#!/usr/bin/env bash
# Wykrywa nieaktualny .context/CONTEXT.md.
#   check.sh            historia: commity ze zmianami kodu po ostatniej aktualizacji kontekstu
#   check.sh --pr BASE  CI: blad, gdy PR zmienia kod, a nie zmienia kontekstu
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

PLIK=.context/CONTEXT.md
KOD=(scripts ml_alg db mobile .github 'docker-compose*.yml' .env.example)

if [[ "${1:-}" == "--pr" ]]; then
    zmiany=$(git diff --name-only "$2...HEAD" -- "${KOD[@]}")
    kontekst=$(git diff --name-only "$2...HEAD" -- "$PLIK")
    if [[ -n "$zmiany" && -z "$kontekst" ]]; then
        echo "PR zmienia kod, ale nie $PLIK:"
        echo "$zmiany"
        echo "Zaktualizuj plik albo dodaj [no-context] do tytulu PR."
        exit 1
    fi
    echo "Kontekst OK."
else
    ostatni=$(git log -1 --format=%H -- "$PLIK")
    [[ -n "$ostatni" ]] || exit 0
    commity=$(git log --oneline --no-merges "$ostatni..HEAD" -- "${KOD[@]}")
    if [[ -n "$commity" ]]; then
        echo "$PLIK may be stale. Code changed after its last update in:"
        echo "$commity"
        echo "Compare these commits with the file and update it if needed."
    fi
fi
