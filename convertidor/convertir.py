"""Convertidor de Piano de luz.

  python convertir.py piano AUDIO "Nombre"
      Piano solo -> MIDI (modelo de ByteDance, con pedal).
  python convertir.py separar AUDIO "Nombre" CARPETA
      Separa la canción en pistas (Demucs 6 pistas), mide cuánto suena cada una
      y guarda las pistas + info.json en CARPETA.
  python convertir.py instrumentos CARPETA "Nombre" voz,piano,bajo
      Convierte a MIDI solo los instrumentos elegidos y los junta en un archivo.

Los MIDI quedan en canciones/ y /tmp/salida; /tmp/resultado.json lista lo nuevo.
"""
import sys, os, json, re, glob, subprocess, datetime, unicodedata, shutil
import numpy as np, librosa, pretty_midi

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'canciones')
# nombre en español -> pista de Demucs
PISTAS = {'voz': 'vocals', 'piano': 'piano', 'guitarra': 'guitar', 'bajo': 'bass', 'otros': 'other', 'bateria': 'drums'}
NOMBRES = {'voz': 'Voz', 'piano': 'Piano', 'guitarra': 'Guitarra', 'bajo': 'Bajo', 'otros': 'Otros instrumentos'}


def log(*a):
    print('>>', *a, flush=True)


def slug(s):
    s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode()
    return re.sub(r'[^A-Za-z0-9]+', '-', s).strip('-').lower() or 'cancion'


# ---------- transcripción polifónica (modelo de piano de ByteDance) ----------
def piano_notes(path):
    from piano_transcription_inference import PianoTranscription
    audio, _ = librosa.load(path, sr=16000, mono=True)
    if np.max(np.abs(audio)) < 1e-3:
        return []
    PianoTranscription(device='cpu', checkpoint_path=None).transcribe(audio, '/tmp/raw.mid')
    pm = pretty_midi.PrettyMIDI('/tmp/raw.mid')
    return sorted((n.start, n.end, n.pitch, n.velocity) for i in pm.instruments for n in i.notes)


# ---------- transcripción de una sola línea (voz, bajo) con pYIN ----------
def mono_notes(path, fmin, fmax, min_len=0.09, sr=22050):
    from scipy.signal import medfilt, find_peaks
    y, sr = librosa.load(path, sr=sr, mono=True)
    if np.max(np.abs(y)) < 1e-3:
        return []
    hop = 256
    f0, voiced, _ = librosa.pyin(y, fmin=fmin, fmax=fmax, sr=sr, hop_length=hop, frame_length=2048)
    rms = librosa.feature.rms(y=y, frame_length=2048, hop_length=hop)[0][:len(f0)]
    thr = max(np.percentile(rms, 30), 0.01 * rms.max())
    midi = np.where(voiced & (rms > thr), np.round(librosa.hz_to_midi(np.nan_to_num(f0, nan=1.0))), -1)
    midi = medfilt(midi, 5)
    t = librosa.frames_to_time(np.arange(len(midi)), sr=sr, hop_length=hop)
    notes, cur, st = [], -1, 0
    for i, m in enumerate(list(midi) + [-1]):
        if m != cur:
            e = t[min(i, len(t) - 1)]
            if cur > 0 and e - t[st] >= min_len:
                vel = int(np.clip(40 + 80 * rms[st:i].mean() / (rms.max() + 1e-9), 40, 110))
                notes.append([t[st], e, int(cur), vel])
            cur, st = m, i
    merged = []
    for n in notes:
        if merged and n[2] == merged[-1][2] and n[0] - merged[-1][1] < 0.02:
            merged[-1][1] = n[1]
        else:
            merged.append(n)
    # notas repetidas: cortar en cada nuevo ataque o caída de energía
    onsets = librosa.onset.onset_detect(y=y, sr=sr, hop_length=hop, units='time', backtrack=False)
    dips, _ = find_peaks(-rms, prominence=0.25 * rms.max())
    cuts = np.sort(np.concatenate([onsets, librosa.frames_to_time(dips, sr=sr, hop_length=hop)]))
    gap = max(min_len, 0.14)
    out = []
    for a, b, p, v in merged:
        st = a
        for c in cuts:
            if st + gap <= c <= b - gap:
                out.append((st, c - 0.01, p, v))
                st = c
        out.append((st, b, p, v))
    return out


def to_range(notes, lo, hi):
    """Transpone por octavas para que la mediana quede entre lo y hi (tocable en piano)."""
    if not notes:
        return notes
    med, shift = np.median([n[2] for n in notes]), 0
    while med + shift > hi: shift -= 12
    while med + shift < lo: shift += 12
    return [(a, b, int(np.clip(p + shift, 21, 108)), v) for a, b, p, v in notes]


def groups(notes, win=0.05):
    notes = sorted(notes)
    i = 0
    while i < len(notes):
        j = i
        while j + 1 < len(notes) and notes[j + 1][0] - notes[i][0] < win:
            j += 1
        yield notes[i:j + 1]
        i = j + 1


def split_hands(notes):
    """Por grupo de notas simultáneas: si abarca mucho, corta en el salto más grande; si no, en el Do central."""
    R, L = [], []
    for g in groups(notes):
        g = sorted(g, key=lambda n: n[2])
        ps, cut = [n[2] for n in g], 60
        if len(g) > 1 and ps[-1] - ps[0] >= 12:
            gaps = [ps[k + 1] - ps[k] for k in range(len(ps) - 1)]
            k = int(np.argmax(gaps))
            if gaps[k] >= 5:
                cut = min(64, max(52, ps[k] + 1))
        for n in g:
            (R if n[2] >= cut else L).append(n)
    return R, L


def thin(notes, maxn=4):
    out = []
    for g in groups(notes):
        out += sorted(g, key=lambda n: -n[3])[:maxn]
    return sorted(out)


def beat_grid(path):
    y, sr = librosa.load(path, sr=22050, mono=True)
    tempo, beats = librosa.beat.beat_track(y=y, sr=sr, units='time')
    tempo = float(np.atleast_1d(tempo)[0]) or 120.0
    while tempo < 80: tempo *= 2
    while tempo > 170: tempo /= 2
    return tempo, (float(beats[0]) if len(beats) else 0.0)


def write_midi(fname, tracks, tempo, first_beat):
    """tracks: lista de (nombre_pista, notas). El nombre lleva 'derecha' o 'izquierda' para la página."""
    tracks = [(n, ns) for n, ns in tracks if ns]
    pm = pretty_midi.PrettyMIDI(initial_tempo=tempo)
    pm.time_signature_changes.append(pretty_midi.TimeSignature(4, 4, 0))
    bar = 4 * 60.0 / tempo
    t0 = min(n[0] for _, ns in tracks for n in ns)
    start = first_beat
    while start > t0:
        start -= bar
    for name, ns in tracks:
        ins = pretty_midi.Instrument(0, name=name)
        for a, b, p, v in ns:
            ins.notes.append(pretty_midi.Note(int(v), int(p), a - start, max(b - start, a - start + 0.05)))
        pm.instruments.append(ins)
    pm.write(fname)
    return sum(len(ns) for _, ns in tracks)


def publicar(nuevos, tempo):
    """Actualiza canciones/index.json y deja copia en /tmp/salida para el paso de guardado."""
    os.makedirs('/tmp/salida', exist_ok=True)
    idx_path = os.path.join(OUT, 'index.json')
    try:
        idx = json.load(open(idx_path))
    except Exception:
        idx = []
    hoy = datetime.date.today().isoformat()
    for x in nuevos:
        x['fecha'], x['tempo'] = hoy, round(tempo)
        shutil.copy(os.path.join(OUT, x['archivo']), '/tmp/salida/' + x['archivo'])
    arch = {x['archivo'] for x in nuevos}
    json.dump(nuevos + [x for x in idx if x['archivo'] not in arch], open(idx_path, 'w'), ensure_ascii=False, indent=1)
    json.dump(nuevos, open('/tmp/resultado.json', 'w'), ensure_ascii=False)
    for x in nuevos:
        log(f"Listo: {x['archivo']} ({x['notas']} notas)")


# ---------- modos ----------
def modo_piano(path, nombre):
    tempo, first = beat_grid(path)
    log(f'Tempo estimado: {tempo:.0f} pulsos por minuto')
    log('Transcribiendo piano (modelo de ByteDance)…')
    R, L = split_hands(piano_notes(path))
    f = f'{slug(nombre)}.mid'
    n = write_midi(os.path.join(OUT, f), [('Piano mano derecha', R), ('Piano mano izquierda', L)], tempo, first)
    publicar([{'titulo': nombre, 'archivo': f, 'version': 'Piano', 'notas': n}], tempo)


def modo_separar(path, nombre, carpeta):
    os.makedirs(carpeta, exist_ok=True)
    tempo, first = beat_grid(path)
    log(f'Tempo estimado: {tempo:.0f} pulsos por minuto')
    log('Separando la canción en pistas (Demucs)…')
    subprocess.run([sys.executable, '-m', 'demucs', '-n', 'htdemucs_6s', '-o', '/tmp/sep', path], check=True)
    d = glob.glob('/tmp/sep/htdemucs_6s/*')[0]
    mix, _ = librosa.load(path, sr=22050, mono=True)
    ref = np.sqrt(np.mean(mix ** 2)) + 1e-9
    info = {'nombre': nombre, 'tempo': tempo, 'primer_pulso': first, 'pistas': {}}
    for es, en in PISTAS.items():
        src = os.path.join(d, en + '.wav')
        dst = os.path.join(carpeta, es + '.flac')
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', src, '-ac', '1', '-ar', '22050', dst], check=True)
        y, _ = librosa.load(dst, sr=22050, mono=True)
        # nivel: energía de los momentos en que la pista suena, relativa a la mezcla
        fr = librosa.feature.rms(y=y)[0]
        db = 20 * np.log10(np.sqrt(np.mean(y ** 2)) / ref + 1e-9)
        # momentos en que la pista suena de verdad (no solo ruido de la separación)
        activo = float(np.mean(fr > max(0.1 * fr.max(), 0.03 * ref))) if db > -40 else 0.0
        nivel = 'fuerte' if db > -12 else 'medio' if db > -20 else 'suave' if db > -30 else 'casi no suena'
        info['pistas'][es] = {'db': round(float(db), 1), 'activo': round(activo, 2), 'nivel': nivel}
        log(f'{es}: {nivel} ({db:.1f} dB, suena {activo*100:.0f}% del tiempo)')
    json.dump(info, open(os.path.join(carpeta, 'info.json'), 'w'), ensure_ascii=False, indent=1)


def modo_instrumentos(carpeta, nombre, elegidos):
    info = json.load(open(os.path.join(carpeta, 'info.json')))
    tempo, first = info['tempo'], info['primer_pulso']
    nombre = nombre or info['nombre']
    tracks, usados = [], []
    for es in elegidos:
        p = os.path.join(carpeta, es + '.flac')
        if es not in NOMBRES or not os.path.exists(p):
            continue
        log(f'Convirtiendo {NOMBRES[es]}…')
        if es == 'voz':
            ns = to_range(mono_notes(p, librosa.note_to_hz('C2'), librosa.note_to_hz('C6')), 64, 74)
            tracks.append(('Voz (melodía) mano derecha', ns))
        elif es == 'bajo':
            ns = to_range(mono_notes(p, librosa.note_to_hz('E1'), librosa.note_to_hz('G3'), min_len=0.12), 40, 50)
            tracks.append(('Bajo mano izquierda', ns))
        else:
            ns = piano_notes(p)
            if es != 'piano':
                ns = [n for n in thin(ns) if 36 <= n[2] <= 96]
            R, L = split_hands(ns)
            tracks += [(f'{NOMBRES[es]} mano derecha', R), (f'{NOMBRES[es]} mano izquierda', L)]
        if ns:
            usados.append(NOMBRES[es])
        log(f'{NOMBRES[es]}: {len(ns)} notas')
    if not usados:
        raise SystemExit('No salieron notas de los instrumentos elegidos.')
    f = f"{slug(nombre)}-{'-'.join(slug(u) for u in usados)}.mid"
    n = write_midi(os.path.join(OUT, f), tracks, tempo, first)
    publicar([{'titulo': nombre, 'archivo': f, 'version': ' + '.join(usados), 'notas': n}], tempo)


if __name__ == '__main__':
    os.makedirs(OUT, exist_ok=True)
    modo = sys.argv[1]
    if modo == 'piano':
        modo_piano(sys.argv[2], sys.argv[3])
    elif modo == 'separar':
        modo_separar(sys.argv[2], sys.argv[3], sys.argv[4])
    elif modo == 'instrumentos':
        modo_instrumentos(sys.argv[2], sys.argv[3], [x.strip() for x in sys.argv[4].split(',') if x.strip()])
    else:
        raise SystemExit('Modo desconocido: ' + modo)
