"""Convierte un audio en MIDI para Piano de luz.

Uso: python convertir.py AUDIO.wav TIPO "Nombre de la canción"
  TIPO = "piano"   -> transcripción de piano solo (modelo de ByteDance, con pedal)
  TIPO = "cancion" -> separa voz/bajo/instrumentos (Demucs) y arma:
                      * versión fácil: melodía de la voz (derecha) + bajo (izquierda)
                      * versión completa: melodía + acompañamiento transcrito
Escribe los .mid en canciones/ y actualiza canciones/index.json.
"""
import sys, os, json, re, glob, subprocess, datetime, unicodedata
import numpy as np, librosa, pretty_midi

SR_PIANO = 16000
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'canciones')


def log(*a):
    print('>>', *a, flush=True)


def slug(s):
    s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode()
    s = re.sub(r'[^A-Za-z0-9]+', '-', s).strip('-').lower()
    return s or 'cancion'


# ---------- piano (ByteDance) ----------
def piano_notes(path):
    from piano_transcription_inference import PianoTranscription
    audio, _ = librosa.load(path, sr=SR_PIANO, mono=True)
    tmp = '/tmp/piano_raw.mid'
    PianoTranscription(device='cpu', checkpoint_path=None).transcribe(audio, tmp)
    pm = pretty_midi.PrettyMIDI(tmp)
    notes = [(n.start, n.end, n.pitch, n.velocity) for i in pm.instruments for n in i.notes]
    notes.sort()
    return notes


# ---------- melodía / bajo monofónicos (pYIN) ----------
def mono_notes(path, fmin, fmax, min_len=0.09, sr=22050):
    y, sr = librosa.load(path, sr=sr, mono=True)
    if np.max(np.abs(y)) < 1e-3:
        return []
    hop = 256
    f0, voiced, prob = librosa.pyin(y, fmin=fmin, fmax=fmax, sr=sr, hop_length=hop, frame_length=2048)
    rms = librosa.feature.rms(y=y, frame_length=2048, hop_length=hop)[0]
    rms = rms[:len(f0)]
    thr = max(np.percentile(rms, 30), 0.01 * rms.max())
    midi = np.where(voiced & (rms > thr), np.round(librosa.hz_to_midi(np.nan_to_num(f0, nan=1.0))), -1)
    # suavizar: mediana de 5 cuadros
    from scipy.signal import medfilt
    midi = medfilt(midi, 5)
    t = librosa.frames_to_time(np.arange(len(midi)), sr=sr, hop_length=hop)
    notes, cur, st = [], -1, 0
    for i, m in enumerate(list(midi) + [-1]):
        if m != cur:
            if cur > 0 and t[min(i, len(t) - 1)] - t[st] >= min_len:
                seg = rms[st:i]
                vel = int(np.clip(40 + 80 * seg.mean() / (rms.max() + 1e-9), 40, 110))
                notes.append([t[st], t[min(i, len(t) - 1)], int(cur), vel])
            cur, st = m, i
    # unir cortes mínimos de la misma nota
    merged = []
    for n in notes:
        if merged and n[2] == merged[-1][2] and n[0] - merged[-1][1] < 0.02:
            merged[-1][1] = n[1]
        else:
            merged.append(n)
    # separar notas repetidas: cortar donde hay un nuevo golpe (ataque) dentro de la nota
    onsets = librosa.onset.onset_detect(y=y, sr=sr, hop_length=hop, units='time', backtrack=False)
    # también cortar donde la energía cae y vuelve a subir
    from scipy.signal import find_peaks
    dips, _ = find_peaks(-rms, prominence=0.25 * rms.max())
    cuts = np.sort(np.concatenate([onsets, librosa.frames_to_time(dips, sr=sr, hop_length=hop)]))
    out = []
    for a, b, p, v in merged:
        st = a
        for c in cuts:
            if st + max(min_len, 0.14) <= c <= b - max(min_len, 0.14):
                out.append((st, c - 0.01, p, v))
                st = c
        out.append((st, b, p, v))
    return out


def to_range(notes, lo, hi):
    """Transpone por octavas para que la mediana quede en [lo, hi]."""
    if not notes:
        return notes
    med = np.median([n[2] for n in notes])
    shift = 0
    while med + shift > hi:
        shift -= 12
    while med + shift < lo:
        shift += 12
    return [(a, b, int(np.clip(p + shift, 21, 108)), v) for a, b, p, v in notes]


def run_demucs(path):
    log('Separando voz, bajo e instrumentos (Demucs)…')
    subprocess.run([sys.executable, '-m', 'demucs', '-n', 'htdemucs_6s', '-o', '/tmp/sep', path], check=True)
    d = glob.glob('/tmp/sep/htdemucs_6s/*')[0]
    return {s: os.path.join(d, s + '.wav') for s in ['vocals', 'bass', 'piano', 'guitar', 'other', 'drums']}


def mix(paths, out):
    import soundfile as sf
    ys = [sf.read(p, always_2d=True) for p in paths]
    sr = ys[0][1]
    n = min(len(y) for y, _ in ys)
    y = sum(y[:n] for y, _ in ys)
    sf.write(out, y, sr)
    return out


# ---------- manos, compás y escritura ----------
def split_hands(notes):
    """Por cada grupo de notas simultáneas: si abarca mucho, corta en el salto más grande; si no, Do central."""
    out, i = [], 0
    notes = sorted(notes)
    while i < len(notes):
        j = i
        while j + 1 < len(notes) and notes[j + 1][0] - notes[i][0] < 0.05:
            j += 1
        grp = sorted(notes[i:j + 1], key=lambda n: n[2])
        ps = [n[2] for n in grp]
        cut = 60
        if len(grp) > 1 and ps[-1] - ps[0] >= 12:
            gaps = [ps[k + 1] - ps[k] for k in range(len(ps) - 1)]
            k = int(np.argmax(gaps))
            cut = min(64, max(52, ps[k] + 1)) if gaps[k] >= 5 else 60
        for n in grp:
            out.append((n, 'R' if n[2] >= cut else 'L'))
        i = j + 1
    return out


def beat_grid(path):
    y, sr = librosa.load(path, sr=22050, mono=True)
    tempo, beats = librosa.beat.beat_track(y=y, sr=sr, units='time')
    tempo = float(np.atleast_1d(tempo)[0]) or 120.0
    while tempo < 80: tempo *= 2
    while tempo > 170: tempo /= 2
    first = float(beats[0]) if len(beats) else 0.0
    return tempo, first


def write_midi(fname, hands, tempo, first_beat):
    """hands: lista de (nota, 'R'|'L'); alinea el primer pulso con el inicio de un compás."""
    pm = pretty_midi.PrettyMIDI(initial_tempo=tempo)
    pm.time_signature_changes.append(pretty_midi.TimeSignature(4, 4, 0))
    bar = 4 * 60.0 / tempo
    t0 = min(n[0][0] for n in hands)
    start = first_beat
    while start > t0:
        start -= bar
    R = pretty_midi.Instrument(0, name='Mano derecha')
    L = pretty_midi.Instrument(0, name='Mano izquierda')
    for (a, b, p, v), h in hands:
        (R if h == 'R' else L).notes.append(pretty_midi.Note(int(v), int(p), a - start, max(b - start, a - start + 0.05)))
    pm.instruments = [i for i in (R, L) if i.notes] or [R]
    pm.write(fname)
    return sum(len(i.notes) for i in pm.instruments)


def skyline(notes):
    """Melodía = la nota más aguda de cada momento (sin solaparse)."""
    notes = sorted(notes)
    out, i = [], 0
    while i < len(notes):
        j = i
        while j + 1 < len(notes) and notes[j + 1][0] - notes[i][0] < 0.05:
            j += 1
        top = max(notes[i:j + 1], key=lambda n: n[2])
        if top[2] >= 55:
            if out and out[-1][1] > top[0]:
                out[-1] = (out[-1][0], top[0] - 0.01, out[-1][2], out[-1][3])
            out.append(top)
        i = j + 1
    return [n for n in out if n[1] - n[0] > 0.05]


def thin(notes, maxn=3):
    """Deja como máximo maxn notas por grupo simultáneo (las más fuertes)."""
    notes = sorted(notes)
    out, i = [], 0
    while i < len(notes):
        j = i
        while j + 1 < len(notes) and notes[j + 1][0] - notes[i][0] < 0.05:
            j += 1
        out += sorted(notes[i:j + 1], key=lambda n: -n[3])[:maxn]
        i = j + 1
    return sorted(out)


def main():
    path, tipo, nombre = sys.argv[1], sys.argv[2], sys.argv[3]
    os.makedirs(OUT, exist_ok=True)
    base = slug(nombre)
    tempo, first = beat_grid(path)
    log(f'Tempo estimado: {tempo:.0f} pulsos por minuto')
    nuevos = []
    if tipo == 'piano':
        log('Transcribiendo piano (modelo de ByteDance)…')
        notes = piano_notes(path)
        f = f'{base}.mid'
        n = write_midi(os.path.join(OUT, f), split_hands(notes), tempo, first)
        nuevos.append({'titulo': nombre, 'archivo': f, 'version': 'Piano', 'notas': n})
    else:
        st = run_demucs(path)
        log('Sacando la melodía de la voz…')
        mel = to_range(mono_notes(st['vocals'], librosa.note_to_hz('C2'), librosa.note_to_hz('C6')), 64, 74)
        log('Sacando el bajo…')
        bass = to_range(mono_notes(st['bass'], librosa.note_to_hz('E1'), librosa.note_to_hz('G3'), min_len=0.12), 40, 50)
        log('Transcribiendo el acompañamiento (piano, guitarra y otros)…')
        acc_path = mix([st['piano'], st['guitar'], st['other']], '/tmp/acomp.wav')
        acc_all = piano_notes(acc_path)
        if len(mel) < 8:
            log('No encontré voz clara: uso la línea más aguda de los instrumentos como melodía.')
            mel = to_range(skyline(acc_all), 64, 76)
            ids = {(round(n[0], 3), n[2]) for n in mel}
            acc_all = [n for n in acc_all if (round(n[0], 3), n[2]) not in ids]
        f1 = f'{base}-facil.mid'
        n1 = write_midi(os.path.join(OUT, f1), [(n, 'R') for n in mel] + [(n, 'L') for n in bass], tempo, first)
        nuevos.append({'titulo': nombre, 'archivo': f1, 'version': 'Fácil: melodía y bajo', 'notas': n1})
        acc = [n for n in thin(acc_all) if 48 <= n[2] <= 76]
        f2 = f'{base}-completa.mid'
        hands = [(n, 'R') for n in mel] + [(n, 'L') for n in bass] + [(n, 'R' if n[2] >= 60 else 'L') for n in acc]
        n2 = write_midi(os.path.join(OUT, f2), hands, tempo, first)
        nuevos.append({'titulo': nombre, 'archivo': f2, 'version': 'Completa: melodía, acompañamiento y bajo', 'notas': n2})
    # copia para el paso de guardado del workflow
    os.makedirs('/tmp/salida', exist_ok=True)
    import shutil
    for x in nuevos:
        shutil.copy(os.path.join(OUT, x['archivo']), '/tmp/salida/' + x['archivo'])
    idx_path = os.path.join(OUT, 'index.json')
    try:
        idx = json.load(open(idx_path))
    except Exception:
        idx = []
    hoy = datetime.date.today().isoformat()
    archivos = {x['archivo'] for x in nuevos}
    idx = [x for x in idx if x['archivo'] not in archivos]
    for x in nuevos:
        x['fecha'] = hoy
        x['tempo'] = round(tempo)
    idx = nuevos + idx
    json.dump(idx, open(idx_path, 'w'), ensure_ascii=False, indent=1)
    json.dump(nuevos, open('/tmp/resultado.json', 'w'), ensure_ascii=False)
    for x in nuevos:
        log(f"Listo: {x['archivo']} ({x['notas']} notas)")


if __name__ == '__main__':
    main()
