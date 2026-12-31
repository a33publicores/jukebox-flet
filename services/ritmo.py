"""
Ritmo de cada canción, para la mezcla tipo DJ.

El servidor ya baja una vez cada canción de la nube para medir su volumen (services/volumen.py);
con el mismo archivo se mide aquí:

- bpm: golpes por minuto (el pulso de la canción). Sirve para mezclar solo canciones de ritmo
  parecido, como hace un DJ (y como la mezcla automática del iPhone).
- fin: segundo en que de verdad termina la música (sin el silencio ni la cola muda del final del
  video). La mezcla arranca antes de ese punto y no sobre el silencio.

Solo usa el ffmpeg que ya trae el servidor (imageio-ffmpeg) y Python puro: sin librerías nuevas.
Si algo sale raro devuelve None en ese dato y la mezcla de esa canción usa los valores de siempre.
"""
import array
import math
import subprocess

TASA = 4000          # muestras por segundo (para el pulso alcanza de sobra)
CUADRO = 40          # 10 ms por cuadro
CUADROS_SEG = TASA // CUADRO
BPM_MIN, BPM_MAX = 70.0, 180.0


def _ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _muestras(ruta, ffmpeg=None):
    """Audio de la canción en mono, 4000 por segundo, enteros de 16 bits."""
    r = subprocess.run([ffmpeg or _ffmpeg(), "-hide_banner", "-nostats", "-loglevel", "error",
                        "-i", str(ruta), "-vn", "-ac", "1", "-ar", str(TASA), "-f", "s16le", "-"],
                       capture_output=True, timeout=300)
    datos = array.array("h")
    datos.frombytes(r.stdout[: len(r.stdout) // 2 * 2])
    return datos


def _energia(muestras):
    """Energía (raíz del promedio de cuadrados) de cada cuadro de 10 ms."""
    n = len(muestras) // CUADRO
    out = [0.0] * n
    for i in range(n):
        trozo = muestras[i * CUADRO:(i + 1) * CUADRO]
        out[i] = math.sqrt(sum(x * x for x in trozo) / CUADRO)
    return out


def _fin(energia):
    """Último segundo con música: donde la energía (en ventanas de medio segundo) cae por
    debajo de un 3% de la mediana de la canción y ya no vuelve a subir."""
    paso = CUADROS_SEG // 2
    ventanas = [sum(energia[i:i + paso]) / paso for i in range(0, len(energia) - paso + 1, paso)]
    if len(ventanas) < 20:
        return None
    mediana = sorted(ventanas)[len(ventanas) // 2]
    if mediana <= 0:
        return None
    umbral = mediana * 0.03
    for k in range(len(ventanas) - 1, -1, -1):
        if ventanas[k] > umbral:
            return round((k + 1) * paso / CUADROS_SEG, 1)
    return None


def _bpm(energia, fin):
    """Pulso: la repetición más fuerte en los cambios de energía (autocorrelación) de un
    tramo de 60 s de la mitad de la canción, llevado a un rango normal (75-150)."""
    total = len(energia)
    largo = 60 * CUADROS_SEG
    if total < 30 * CUADROS_SEG:
        return None
    fin_c = int(fin * CUADROS_SEG) if fin else total
    inicio = max(0, min(total - largo, (fin_c - largo) // 2))
    tramo = energia[inicio:inicio + largo]
    log = [math.log(1e-3 + e) for e in tramo]
    golpes = [max(0.0, log[i] - log[i - 1]) for i in range(1, len(log))]
    media = sum(golpes) / len(golpes)
    golpes = [g - media for g in golpes]
    mejor, mejor_lag = 0.0, None
    lag_min = int(round(60 * CUADROS_SEG / BPM_MAX))
    lag_max = int(round(60 * CUADROS_SEG / BPM_MIN))
    n = len(golpes)
    for lag in range(lag_min, lag_max + 1):
        s = sum(golpes[i] * golpes[i + lag] for i in range(n - lag)) / (n - lag)
        if s > mejor:
            mejor, mejor_lag = s, lag
    if not mejor_lag:
        return None
    bpm = 60.0 * CUADROS_SEG / mejor_lag
    while bpm < 75:
        bpm *= 2
    while bpm > 150:
        bpm /= 2
    return round(bpm, 1)


def analizar(ruta, ffmpeg=None):
    """{"bpm": float|None, "fin": float|None} de un archivo de audio o video."""
    try:
        energia = _energia(_muestras(ruta, ffmpeg))
    except Exception:
        return {"bpm": None, "fin": None}
    fin = _fin(energia)
    try:
        bpm = _bpm(energia, fin)
    except Exception:
        bpm = None
    return {"bpm": bpm, "fin": fin}


def compatibles(bpm_a, bpm_b, tolerancia=0.08):
    """¿Dos pulsos son parecidos (también si uno es el doble o la mitad del otro)?"""
    if not bpm_a or not bpm_b:
        return False
    for f in (1.0, 2.0, 0.5):
        if abs(bpm_a - bpm_b * f) <= tolerancia * bpm_a:
            return True
    return False
