"""
Descarga de canciones para el TV (yt-dlp SIN ffmpeg).

YouTube ya casi no entrega archivos con video y audio juntos. En el PC ffmpeg los une;
en Android no hay ffmpeg. Por eso aquí se bajan video (h264) y audio (m4a) por separado y
se unen en un solo .mp4 con unir_mp4.py (Python puro, sin recodificar: es rápido).

Cada canción se baja UNA vez y queda guardada. Antes de que la memoria del TV se llene
(menos de 1,5 GB libres, antes del aviso de 1 GB), se borra la mitad de canciones que hace más tiempo no suenan (ver
liberar_espacio); si vuelven a pedirlas, se bajan de nuevo. Si un video no sirve se busca otro de
la misma canción.
"""
import json
import os
import queue
import re
import shutil
import sys
import threading
import time
from pathlib import Path

_EXT_TEMP = (".part", ".ytdl", ".temp", ".tmp")
_EXT_VIDEO = (".mp4", ".webm", ".mkv", ".m4v", ".mov", ".ts")
LIVIANA = 480  # calidad para TV básicos (menos de 2 GB de RAM) o videos que fallaron
LARGA_SEG = 15 * 60      # desde aquí es una mezcla/video largo: se baja más liviano
MUY_LARGA_SEG = 45 * 60  # mezclas de horas: más liviano todavía


def altura_para(dur, altura):
    """Calidad con la que se baja según la duración. Una mezcla de 1 hora en 720p pesa ~1 GB:
    tarda minutos en bajar y no cabe en la nube (tope 300 MB). En 360p/240p (casi siempre es
    una imagen fija) baja en segundos y sí sube a la nube. Los videos normales no cambian."""
    if dur and dur >= MUY_LARGA_SEG:
        return min(altura, 240)
    if dur and dur >= LARGA_SEG:
        return min(altura, 360)
    return altura

# Un TV o TV Box tiene poca memoria (8-16 GB): los avisos son más bajos que en el PC.
LIMPIAR_DEBAJO = 1536 * 1024 ** 2  # menos de 1,5 GB: se borran canciones viejas (antes del aviso)
LIBRE_AVISO = 1 * 1024 ** 3      # menos de 1 GB: "queda poco espacio" (si la limpieza no alcanzó)
LIBRE_CRITICO = 300 * 1024 ** 2  # menos de 300 MB: no se descarga
RECIENTE_SEG = 30 * 60           # lo que sonó o se bajó hace menos de 30 min no se borra
LIMPIEZA_CADA_SEG = 6 * 3600     # si la limpieza no alcanzó, no se repite antes de 6 h


class DiscoLleno(RuntimeError):
    """La memoria del TV está llena: NO es culpa del video."""


def es_disco_lleno(ex):
    t = str(ex)
    return isinstance(ex, DiscoLleno) or "No space left" in t or "Errno 28" in t


# --- yt-dlp al día (YouTube cambia seguido y la versión vieja da "403 Forbidden") ------
YTDLP_ZIP_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp"
YTDLP_CADA_DIAS = 2


def activar_ytdlp_actualizado(carpeta):
    """Si hay un yt-dlp más nuevo descargado, se usa ese (antes de importarlo)."""
    zip_ = Path(carpeta) / "yt-dlp.zip"
    siguiente = Path(carpeta) / "yt-dlp.siguiente.zip"
    if siguiente.is_file() and str(zip_) not in sys.path:
        try:  # la que se bajó mientras el reproductor estaba abierto: se activa al arrancar
            os.replace(siguiente, zip_)
        except OSError as ex:
            print(f"ℹ️ No se pudo activar el yt-dlp nuevo: {ex}")
    if zip_.is_file() and str(zip_) not in sys.path:
        sys.path.insert(0, str(zip_))


def actualizar_ytdlp(carpeta):
    """Baja la última versión de yt-dlp y la deja lista para el próximo arranque.
    Así el TV no depende de que se publique un .apk nuevo cada vez que YouTube cambia."""
    import zipfile
    zip_ = Path(carpeta) / "yt-dlp.zip"
    try:
        siguiente = Path(carpeta) / "yt-dlp.siguiente.zip"
        if siguiente.is_file() or (
                zip_.is_file() and time.time() - zip_.stat().st_mtime < YTDLP_CADA_DIAS * 86400):
            return
        import requests
        Path(carpeta).mkdir(parents=True, exist_ok=True)
        nuevo = zip_.with_suffix(".nuevo")
        with requests.get(YTDLP_ZIP_URL, stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(nuevo, "wb") as f:
                for trozo in r.iter_content(256 * 1024):
                    f.write(trozo)
        with zipfile.ZipFile(nuevo) as z:
            if "yt_dlp/__init__.py" not in z.namelist():
                raise ValueError("no es yt-dlp")
        # El que está en uso NO se toca (si cambia mientras el reproductor lo usa, todas las
        # descargas fallan con "bad local file header" hasta reiniciar): queda esperando.
        os.replace(nuevo, siguiente if str(zip_) in sys.path else zip_)
        print("⬆️ yt-dlp actualizado (se usa desde el próximo arranque)")
    except Exception as ex:
        print(f"ℹ️ No se pudo actualizar yt-dlp: {ex}")


ALT_VENCE_SEG = 7 * 86400


def _bono_duracion(dur, ref):
    """Puntos extra (o menos) según la duración de un video que reemplaza a otro."""
    if ref and dur:
        return 0.3 if abs(dur - ref) <= max(20, ref * 0.15) else -0.5  # misma versión
    if dur:
        return 0.15 if dur >= 150 else -0.4  # menos de 2:30: casi siempre recortada
    return 0.0


# Las canciones que ya están en la nube suenan directo desde allá (como un video de YouTube):
# empiezan en un par de segundos y no ocupan la memoria del TV. Solo las que todavía no están
# en la nube se bajan (y se suben para todos).
SONAR_DESDE_NUBE = True
ENLACE_VALE_SEG = 4 * 3600  # la API firma las direcciones por 6 h


class Descargador:
    def __init__(self, carpeta, cookies=None, altura_max=720):
        self.carpeta = Path(carpeta)
        self.carpeta.mkdir(parents=True, exist_ok=True)
        self.cookies = cookies if cookies and os.path.exists(cookies) else None
        self.altura = altura_max
        self.livianos = set()  # videos que el TV no pudo reproducir: se vuelven a bajar en 480p
        self.nube = None       # nube_cliente.Nube (la pone la app si hay llave); None = sin nube
        self.max_nube_bytes = 3 * 1024 ** 3  # con nube: el TV guarda solo ~3 GB de canciones
        self._enlaces = {}  # video_id -> (dirección de la nube, hasta cuándo sirve)
        self._archivo_alt = self.carpeta / "alternativas.json"
        try:
            self._alt = json.loads(self._archivo_alt.read_text("utf-8"))
        except Exception:
            self._alt = {}
        # cuándo se escogió cada reemplazo: pasados ALT_VENCE_SEG se vuelve a probar el original
        # (un error de YouTube puede ser pasajero y el reemplazo puede ser una versión corta)
        self._archivo_alt_fecha = self.carpeta / "alternativas_fechas.json"
        try:
            self._alt_fecha = json.loads(self._archivo_alt_fecha.read_text("utf-8"))
        except Exception:
            self._alt_fecha = {}
        self._lock = threading.Lock()
        # Las que están en la nube se guardan en el TV por adelantado (de a una, en segundo
        # plano): así entran al instante y sin pausa, en vez de esperar a que cargue de internet.
        # (prioridad, orden, canción): 0 = la que suena después (primero), 1 = las demás
        self._por_guardar = queue.PriorityQueue()
        self._orden_guardar = 0
        self._guardando = set()
        self._sonando = ""  # la que suena directo de la nube (no se baja a la vez: no se corta)
        threading.Thread(target=self.revisar_cache, daemon=True).start()
        threading.Thread(target=self._guardar_en_orden, daemon=True).start()

    def reintentar_liviano(self, video_id):
        """El TV no pudo reproducir este video: se borra y la próxima vez se baja en 480p
        (más liviano para TV básicos). False si ya se intentó así (entonces se salta)."""
        if video_id in self.livianos:
            return False
        self.livianos.add(video_id)
        for vid in {video_id, self._alt.get(video_id, video_id)}:
            self._enlaces.pop(vid, None)  # si sonaba directo de la nube, ahora se baja liviana
            for p in list(self.carpeta.glob(f"{vid}.*")) + list(self.carpeta.glob(f"{vid}_*")):
                try:
                    p.unlink()
                except OSError:
                    pass
        print(f"↩️ {video_id}: se vuelve a bajar en {min(self.altura, LIVIANA)}p")
        return True

    # -- caché ---------------------------------------------------------
    def guardadas(self):
        """video_id de las canciones ya guardadas en el TV (suenan al instante, sin internet).
        Se lee la carpeta como mucho cada 20 s."""
        import re
        ahora = time.time()
        if getattr(self, "_t_guardadas", 0) > ahora - 20:
            return self._guardadas
        ids = set()
        try:
            for p in self.carpeta.iterdir():
                if p.suffix.lower() in _EXT_VIDEO and re.fullmatch(r"[A-Za-z0-9_-]{11}", p.stem):
                    try:
                        if p.stat().st_size > 50_000:
                            ids.add(p.stem)
                    except OSError:
                        pass
        except OSError:
            pass
        self._guardadas, self._t_guardadas = ids, ahora
        return ids

    def ruta(self, video_id):
        """Archivo guardado en el TV o, si ya se sabe que está en la nube, su dirección."""
        directa = self._ruta_directa(video_id) or self._enlace_guardado(video_id)
        if directa is None and video_id in self._alt and self._alias_vigente(video_id):
            alt = self._alt[video_id]
            return self._ruta_directa(alt) or self._enlace_guardado(alt)
        return directa

    # -- sonar directo de la nube (sin bajar la canción a la memoria del TV) ----------
    def _enlace_guardado(self, video_id):
        e = self._enlaces.get(video_id)
        return e[0] if e and e[1] > time.time() else None

    def enlace_nube(self, video_id):
        if not SONAR_DESDE_NUBE or self.nube is None or video_id in self.livianos:
            return None
        url = self._enlace_guardado(video_id) or self.nube.enlace(self._archivo_nube(video_id))
        if url:
            if len(self._enlaces) > 2000:
                self._enlaces.clear()
            self._enlaces[video_id] = (url, time.time() + ENLACE_VALE_SEG)
        return url

    def rapido(self, video_id, guardar=True):
        """Lo que suena YA, sin bajar de YouTube: la canción guardada en el TV o su dirección
        en la nube (y entonces se deja guardando en el TV para la próxima). None si no está."""
        ya = self.ruta(video_id)
        if ya and not str(ya).startswith("http"):
            return ya
        url = ya or self.enlace_nube(video_id)
        if url and guardar:
            self.guardar_luego(video_id)
        return url

    def guardar_luego(self, video_id, urgente=False):
        """Anota la canción para guardarla en el TV. `urgente`: es la que suena después de la
        actual; pasa delante de todas las demás para que entre al instante, sin esperar."""
        if (self.nube is None or video_id in self.livianos or self._ruta_directa(video_id)):
            return
        if video_id in self._guardando and not urgente:
            return
        self._guardando.add(video_id)
        self._orden_guardar += 1
        self._por_guardar.put((0 if urgente else 1, self._orden_guardar, video_id))

    def marcar_uso(self, ruta):
        """La que empieza a sonar (la llama la pantalla)."""
        r = str(ruta or "")
        self._sonando = r if r.startswith("http") else ""

    def _guardar_en_orden(self):
        while True:
            _prio, _orden, vid = self._por_guardar.get()
            try:
                if self._ruta_directa(vid) or f"/v/{self._archivo_nube(vid)}" in self._sonando:
                    continue  # ya está, o está sonando de internet (bajarla a la vez la cortaría)
                self.liberar_espacio()
                if self.espacio_libre() < LIBRE_AVISO:
                    continue
                self._de_nube(vid)
            except Exception as ex:
                print(f"ℹ️ No se pudo guardar {vid} en el TV: {str(ex)[:80]}")
            finally:
                self._guardando.discard(vid)

    def _alias_vigente(self, video_id):
        return time.time() - float(self._alt_fecha.get(video_id) or 0) < ALT_VENCE_SEG

    def _guardar_alias(self, video_id, alt):
        self._alt[video_id] = alt
        self._alt_fecha[video_id] = time.time()
        try:
            self._archivo_alt.write_text(json.dumps(self._alt), "utf-8")
            self._archivo_alt_fecha.write_text(json.dumps(self._alt_fecha), "utf-8")
        except Exception:
            pass

    def _ruta_directa(self, video_id):
        for ext in _EXT_VIDEO:
            p = self.carpeta / f"{video_id}{ext}"
            try:
                if p.stat().st_size > 50_000:
                    return str(p)
            except OSError:
                pass
        return None

    def _partes(self, video_id):
        """(video, audio) ya bajados por separado, o None."""
        def una(sufijo):
            for p in self.carpeta.glob(f"{video_id}_{sufijo}.*"):
                try:
                    if p.suffix.lower() not in _EXT_TEMP and p.stat().st_size > 20_000:
                        return p
                except OSError:
                    pass
            return None
        v, a = una("v"), una("a")
        if not (v and a):  # partes con el nombre de yt-dlp (ID.f136.mp4 + ID.f140.m4a)
            vids = [p for p in self.carpeta.glob(f"{video_id}.f*.mp4")]
            auds = [p for p in self.carpeta.glob(f"{video_id}.f*.m4a")]
            if vids and auds:
                v, a = vids[0], auds[0]
        return (v, a) if v and a else None

    def revisar_cache(self):
        """Al abrir: borra pedazos viejos de descargas que quedaron a medias."""
        ahora = time.time()
        try:
            archivos = list(self.carpeta.iterdir())
        except OSError:
            return
        for p in archivos:
            try:
                if p.is_file() and ("." in p.stem or p.suffix.lower() in _EXT_TEMP) \
                        and p.suffix.lower() != ".json" and ahora - p.stat().st_mtime > 1800:
                    p.unlink()
                    print(f"🧹 Pedazo de descarga incompleta borrado: {p.name}")
            except OSError:
                pass

    def espacio_libre(self):
        try:
            return shutil.disk_usage(self.carpeta).free
        except Exception:
            return 10 ** 12

    # -- nube (Cloudflare R2) -------------------------------------------
    def _archivo_nube(self, video_id):
        return f"{video_id}_{self.altura}.mp4"

    def _de_nube(self, video_id):
        """Si otro bar ya subió la canción (en esta calidad), se baja de la nube."""
        if self.nube is None or video_id in self.livianos:
            return None
        destino = self.carpeta / f"{video_id}.mp4"
        if self.nube.bajar(self._archivo_nube(video_id), destino):
            return str(destino)
        return None

    def _a_nube(self, video_id, ruta):
        """Recién bajada de YouTube: se sube a la nube para los demás (en segundo plano)."""
        if self.nube is not None and ruta and video_id not in self.livianos:
            self.nube.subir_luego(self._archivo_nube(video_id), ruta)
        return ruta

    def liberar_espacio(self):
        """Si queda menos de 1,5 GB (antes de que salga el aviso de 1 GB): borra la MITAD de las canciones guardadas, las que hace
        más tiempo no suenan (cada vez que una suena se le actualiza la fecha). Nunca toca lo
        que sonó o se bajó en los últimos 30 minutos (la que suena y las que están listas).
        Si aun así falta espacio (otras apps llenan el TV), no vuelve a borrar hasta dentro
        de 6 horas, salvo que la memoria esté del todo llena."""
        if self.nube is not None and not getattr(self.nube, "_apagada_hasta", 0) > time.time():
            from tv.nube_cliente import limpiar_por_tamano
            limpiar_por_tamano(self.carpeta, self.max_nube_bytes)
        libre = self.espacio_libre()
        if libre >= LIMPIAR_DEBAJO:
            return 0
        ahora = time.time()
        if libre >= LIBRE_CRITICO and ahora - getattr(self, "_t_limpieza", 0) < LIMPIEZA_CADA_SEG:
            return 0
        self._t_limpieza = ahora
        canciones = []
        for p in self.carpeta.iterdir():
            try:
                if p.is_file() and p.suffix.lower() in _EXT_VIDEO:
                    st = p.stat()
                    if ahora - st.st_mtime > RECIENTE_SEG:
                        canciones.append((st.st_mtime, st.st_size, p))
            except OSError:
                pass
        canciones.sort(key=lambda c: c[0])  # las que hace más tiempo no suenan, primero
        borradas, bytes_ = 0, 0
        for _, tam, p in canciones[:(len(canciones) + 1) // 2]:
            try:
                p.unlink()
                borradas += 1
                bytes_ += tam
            except OSError:
                pass
        if borradas:
            print(f"🧹 Poco espacio: se borraron {borradas} canciones viejas "
                  f"({bytes_ / 1024 ** 3:.1f} GB); se vuelven a bajar si las piden")
        return borradas

    def asegurar_espacio(self):
        self.liberar_espacio()  # antes de cada descarga: limpia antes de que falte espacio
        if self.espacio_libre() >= LIBRE_CRITICO:
            return
        for p in list(self.carpeta.iterdir()):
            if p.is_file() and p.suffix.lower() != ".json" and (
                    "." in p.stem or p.suffix.lower() in _EXT_TEMP):
                try:
                    p.unlink()
                except OSError:
                    pass
        libre = self.espacio_libre()
        if libre < LIBRE_CRITICO:
            raise DiscoLleno(f"La memoria del TV está llena (quedan {libre / 1048576:.0f} MB).")

    # -- descarga ------------------------------------------------------
    def obtener(self, video_id, titulo=None, canal=None):
        """Descarga (si hace falta) y devuelve la ruta. Bloqueante. Si el video no sirve
        y se conoce el nombre, busca otro video de la MISMA canción."""
        ya = self._ruta_directa(video_id)
        if ya:
            try:
                os.utime(ya, None)
            except OSError:
                pass
            return ya
        en_nube = self.enlace_nube(video_id)
        if en_nube:  # suena directo de la nube al instante; mientras, se guarda en el TV
            self.guardar_luego(video_id)
            return en_nube
        self.asegurar_espacio()
        de_nube = self._de_nube(video_id)
        if de_nube:
            return de_nube
        try:
            if self._partes(video_id):  # quedaron video y audio de antes: solo se unen
                return self._a_nube(video_id, self._unir(video_id, *self._partes(video_id)))
            return self._a_nube(video_id, self._bajar(video_id))
        except Exception as ex:
            if es_disco_lleno(ex):
                raise DiscoLleno(str(ex)) from ex
            if not titulo or "not a bot" in str(ex).lower():
                raise  # YouTube bloqueó la conexión: otros videos tampoco van a bajar
            print(f"⚠️ El video {video_id} no sirve ({str(ex)[:120]}): busco otro de «{titulo}»")
            error = ex
        previo = self._alt.get(video_id)
        candidatos = self.alternativas(titulo, canal, excluir={video_id})
        if previo and previo not in candidatos:
            candidatos.append(previo)  # el de antes, solo si no hay uno mejor
        for alt in candidatos[:4]:
            try:
                ruta = (self._ruta_directa(alt) or self.enlace_nube(alt) or self._de_nube(alt)
                        or self._a_nube(alt, self._bajar(alt)))
            except Exception as ex:
                if es_disco_lleno(ex):
                    raise DiscoLleno(str(ex)) from ex
                print(f"   ✗ {alt} tampoco sirve: {str(ex)[:80]}")
                continue
            with self._lock:
                self._guardar_alias(video_id, alt)
            print(f"   ✓ Uso {alt} en lugar de {video_id}")
            return ruta
        raise RuntimeError(f"Ningún video de «{titulo}» se pudo usar ({str(error)[:100]})")

    @staticmethod
    def _palabras(texto):
        import unicodedata
        texto = re.sub(r"[\(\[].*?[\)\]]", " ", str(texto or "").lower())
        texto = "".join(c for c in unicodedata.normalize("NFD", texto)
                        if unicodedata.category(c) != "Mn")
        ruido = {"video", "oficial", "official", "lyric", "lyrics", "letra", "audio", "hd",
                 "en", "vivo", "live", "ft", "feat", "the", "de", "la", "el", "los", "las", "y"}
        return {w for w in re.findall(r"[a-z0-9]+", texto) if len(w) > 1 and w not in ruido}

    def alternativas(self, titulo, canal=None, excluir=(), maximo=6):
        import yt_dlp

        canal_txt = "" if not canal or re.search(r"(?i)vevo|topic|records|music", canal) else canal
        consulta = f"{titulo} {canal_txt}".strip()
        opts = {"quiet": True, "no_warnings": True, "extract_flat": True,
                "skip_download": True, "socket_timeout": 20}
        if self.cookies:
            opts["cookiefile"] = self.cookies
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                datos = ydl.extract_info(f"ytsearch{maximo + 4}:{consulta}", download=False)
        except Exception as ex:
            print(f"⚠️ No se pudo buscar otro video: {ex}")
            return []
        buscadas = self._palabras(titulo)
        puntajes = []
        entradas = [e for e in (datos or {}).get("entries") or [] if e and e.get("id")]
        # el video original suele salir en la búsqueda: su duración dice cuánto debe durar
        ref = next((e.get("duration") for e in entradas if e["id"] in excluir and e.get("duration")), 0)
        for e in entradas:
            vid = e.get("id")
            if not vid or vid in excluir:
                continue
            dur = e.get("duration") or 0
            if dur and (dur < 60 or dur > 15 * 60):
                continue
            if e.get("live_status") in ("is_live", "is_upcoming"):
                continue
            parecido = len(buscadas & self._palabras(e.get("title"))) / max(1, len(buscadas))
            if parecido >= 0.6:
                puntajes.append((parecido + _bono_duracion(dur, ref), vid))
        puntajes.sort(key=lambda x: -x[0])
        return [vid for _, vid in puntajes[:maximo]]

    @staticmethod
    def _formato(h, liviano=False):
        """Qué pedir a yt-dlp. 1º video h264 + audio m4a (lo que mejor decodifica un TV), luego
        cualquiera, y si YouTube diera un archivo con todo junto, ese.
        Solo MP4 + M4A: es lo que unir_mp4 sabe juntar sin ffmpeg.
        `liviano` (mezcla larga): audio de hasta ~160 kbps (el de 256 kbps pesa el doble)."""
        audio = "ba[ext=m4a][abr<=?160]" if liviano else "ba[ext=m4a]"
        # Siempre video H.264 (avc1): AV1/VP9 muchos TV lo muestran como bloques de colores.
        return (f"bv*[height<={h}][vcodec^=avc1]+{audio}/"
                f"bv*[vcodec^=avc1]+{audio}/"
                f"bv*[height<={h}][vcodec^=avc1]+ba[ext=m4a]/"
                f"b[height<={h}][vcodec^=avc1][acodec!=none]/"
                f"bv*[height<={h}][ext=mp4][vcodec!^=av01][vcodec!^=vp]+ba[ext=m4a]/"
                f"b[height<={h}][acodec!=none]/b[acodec!=none]")

    def _bajar(self, video_id):
        """Consulta y descarga en UNA sola sesión de yt-dlp (igual que el reproductor del
        PC; si se hacen dos pedidos distintos a YouTube, responde 403). Sin ffmpeg, yt-dlp
        deja el video y el audio como dos archivos (ID.f136.mp4 + ID.f140.m4a) en vez de unirlos."""
        import yt_dlp

        h = min(self.altura, LIVIANA) if video_id in self.livianos else self.altura
        formato = self._formato(h)
        opts = {
            "format": formato,
            "outtmpl": str(self.carpeta / "%(id)s.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            # Sin esto, al no haber ffmpeg yt-dlp se niega a bajar video y audio aparte.
            # Los errores se siguen viendo en el registro; aquí se revisan los archivos.
            "ignoreerrors": True,
            "retries": 3,
            "fragment_retries": 3,
            "socket_timeout": 20,
            "concurrent_fragment_downloads": 4,
            "overwrites": False,
            "fixup": "never",
        }
        if self.cookies:
            opts["cookiefile"] = self.cookies
        url = f"https://www.youtube.com/watch?v={video_id}"

        def resultado(info):
            """(ruta, partes) de lo que quedó bajado; (None, None) si no se pudo."""
            ruta = self._ruta_directa(video_id)
            if ruta:  # ffmpeg presente (PC) o archivo con todo junto
                return ruta, None
            # yt-dlp los deja como ID.f<formato>.<ext>, en el orden pedido: video y luego audio
            pedidos = (info or {}).get("requested_formats") or []
            archivos = [self.carpeta / f"{video_id}.f{f.get('format_id')}.{f.get('ext')}" for f in pedidos]
            if len(archivos) == 2 and all(a.is_file() and a.stat().st_size > 20_000 for a in archivos):
                return None, archivos
            return None, None

        with yt_dlp.YoutubeDL(opts) as ydl:
            # Primero se consulta (sin bajar) para saber cuánto dura: si es una mezcla larga se
            # baja en menor calidad (ver altura_para). Luego se baja con ESA misma consulta.
            sonda = ydl.extract_info(url, download=False, process=False)
            info = None
            ruta, partes = None, None
            if sonda:
                dur = sonda.get("duration") or 0
                h2 = altura_para(dur, h)
                cambio = False
                if h2 < h:
                    try:
                        liviano = self._formato(h2, liviano=True)
                        ydl.params["format"] = liviano
                        ydl.format_selector = ydl.build_format_selector(liviano)
                        ydl.params["concurrent_fragment_downloads"] = 8
                        cambio = True
                        print(f"⏱️ {video_id}: dura {int(dur // 60)} min → se baja en {h2}p para que cargue rápido")
                    except Exception as ex:  # otra versión de yt-dlp: se baja normal
                        print(f"ℹ️ No se pudo bajar la calidad de {video_id}: {ex}")
                try:
                    info = ydl.process_ie_result(sonda, download=True)
                except Exception as ex:
                    print(f"⚠️ {video_id}: {str(ex)[:150]}")
                    if es_disco_lleno(ex):
                        raise DiscoLleno(str(ex)) from ex
                ruta, partes = resultado(info)
                if cambio and not ruta and not partes:
                    # con la calidad baja no se pudo: se limpia y se baja como siempre
                    print(f"↩️ {video_id}: falló en {h2}p; se baja como siempre")
                    for p in self.carpeta.glob(f"{video_id}.f*"):
                        try:
                            p.unlink()
                        except OSError:
                            pass
                    ydl.params["format"] = formato
                    ydl.format_selector = ydl.build_format_selector(formato)
                    info = ydl.extract_info(url, download=True)
                    ruta, partes = resultado(info)

        if ruta:
            return ruta
        if not partes:
            raise RuntimeError(f"YouTube no dejó descargar {video_id} (mira el error de arriba)")
        return self._unir(video_id, *partes)

    def _unir(self, video_id, video, audio):
        """Une video y audio en ID.mp4 (Python puro) y borra las partes."""
        from tv.unir_mp4 import unir
        destino = self.carpeta / f"{video_id}.mp4"
        t = time.time()
        unir(video, audio, destino)
        for p in (video, audio, self.carpeta / f"{video_id}.edl"):
            try:
                Path(p).unlink()
            except OSError:
                pass
        print(f"⬇️ {video_id}: video + audio unidos en {destino.name} "
              f"({destino.stat().st_size / 1048576:.1f} MB, {time.time() - t:.1f} s)")
        return str(destino)
