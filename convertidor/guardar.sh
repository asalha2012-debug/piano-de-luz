#!/usr/bin/env bash
# Sube a la rama main los MIDI nuevos (/tmp/salida) y los agrega a canciones/index.json,
# reintentando si otra conversión guardó al mismo tiempo.
set -u
MENSAJE="$1"
git config user.name "piano-de-luz-bot"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
for i in 1 2 3 4 5; do
  git fetch -q origin main
  git reset -q --hard origin/main
  python - <<'PY'
import json, shutil
nuevas = json.load(open('/tmp/resultado.json'))
idx = json.load(open('canciones/index.json'))
arch = {x['archivo'] for x in nuevas}
for x in nuevas:
    shutil.copy('/tmp/salida/' + x['archivo'], 'canciones/' + x['archivo'])
json.dump(nuevas + [x for x in idx if x['archivo'] not in arch], open('canciones/index.json', 'w'), ensure_ascii=False, indent=1)
PY
  git add canciones
  git commit -q -m "$MENSAJE" || exit 0
  if git push -q origin HEAD:main; then echo "Guardada."; exit 0; fi
  sleep $((i*5))
done
echo "::error::No pude guardar la canción en el repositorio."
exit 1
