"""Arma y lee el aviso (issue) donde se eligen los instrumentos.

  python aviso.py crear CARPETA URL_EJECUCION RUN_ID > cuerpo.md
  python aviso.py leer            (lee el cuerpo de la variable BODY; imprime run=… y elegidos=…)
  python aviso.py reiniciar       (BODY -> mismo cuerpo con "Convertir ahora" desmarcado)
"""
import sys, os, json, re

ORDEN = [('voz', 'Voz', 'melodía para la mano derecha'),
         ('piano', 'Piano', 'las dos manos'),
         ('guitarra', 'Guitarra', 'acordes, repartidos en las dos manos'),
         ('bajo', 'Bajo', 'línea de bajo para la mano izquierda'),
         ('otros', 'Otros instrumentos', 'teclados, cuerdas, vientos…')]
NIVEL_ICONO = {'fuerte': '🔊', 'medio': '🔉', 'suave': '🔈', 'casi no suena': '🔇'}
CONVERTIR = '**Convertir ahora**'


def crear(carpeta, url, run):
    info = json.load(open(os.path.join(carpeta, 'info.json')))
    p = info['pistas']
    lineas = []
    for k, nom, desc in ORDEN:
        x = p[k]
        marcar = k in ('voz', 'piano', 'bajo') and x['nivel'] in ('fuerte', 'medio') and x['activo'] > 0.1
        lineas.append(f"- [{'x' if marcar else ' '}] **{nom}**: {NIVEL_ICONO[x['nivel']]} {x['nivel']}, suena el {round(x['activo']*100)}% del tiempo ({desc})")
    bat = p['bateria']
    return f"""## 🎵 {info['nombre']}

Separé la canción en pistas. **Marca los instrumentos que quieres pasar a notas** y después marca **Convertir ahora** al final.

{chr(10).join(lineas)}

La batería ({bat['nivel']}) no se convierte, porque no tiene notas de piano.

🎧 Para escuchar cada pista por separado, descarga el archivo **pistas** que está al final de [esta página]({url}) (las pistas se guardan 14 días).

---

- [ ] {CONVERTIR}

Cuando termine te dejo un comentario aquí y la canción aparece en **Mis canciones** de [Piano de luz](https://asalha2012-debug.github.io/piano-de-luz/). Puedes probar otra combinación: cambia las casillas y vuelve a marcar **Convertir ahora**.

<!-- pdl run={run} -->
"""


def leer(body):
    run = re.search(r'<!-- pdl run=(\d+) -->', body)
    elegidos = [k for k, nom, _ in ORDEN if re.search(r'^\s*- \[[xX]\] \*\*' + re.escape(nom) + r'\*\*', body, re.M)]
    print(f"run={run.group(1) if run else ''}")
    print(f"elegidos={','.join(elegidos)}")
    print(f"nombres={' + '.join(nom for k, nom, _ in ORDEN if k in elegidos)}")


if __name__ == '__main__':
    m = sys.argv[1]
    if m == 'crear':
        print(crear(sys.argv[2], sys.argv[3], sys.argv[4]))
    elif m == 'leer':
        leer(os.environ['BODY'])
    elif m == 'reiniciar':
        print(re.sub(r'- \[[xX]\] ' + re.escape(CONVERTIR), '- [ ] ' + CONVERTIR, os.environ['BODY']))
