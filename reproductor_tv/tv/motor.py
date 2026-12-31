"""
Motor del reproductor (copia del de reproductor/motor.py adaptada al TV): decide qué suena, qué sigue y ejecuta los comandos del admin.

No depende de la pantalla ni de Google: recibe un `backend` (la hoja), un
`descargas` (yt-dlp) y una `pantalla` (la UI). Todo corre en UN solo bucle
asyncio, así que no hay condiciones de carrera; lo bloqueante (Sheets, yt-dlp)
se manda a hilos con asyncio.to_thread.

Reglas:
  * Solo cuentan las filas de HOY. Suena la de Estado2 = "En reproduccion"; si no hay,
    la primera "Siguiente"/"En cola".
  * Si no hay cola, suena al azar una canción de fechas anteriores (relleno).
  * El reproductor habla con la API de Railway (BackendApi), nunca con la base directo.
  * Si llega una canción nueva mientras suena RELLENO, NO se corta: queda de siguiente
    (ya descargada) y suena apenas termine la aleatoria.
  * Si suena una canción pedida, la nueva espera su turno.
  * Comandos del admin (hoja CONTROL): pausar, reanudar, siguiente, anterior.
"""
import asyncio
import json
import os
import random
import time
from pathlib import Path
from collections import deque

from tv import cola as C

from tv.config import CARPETA as CARPETA_DATOS
INTERVALO = 4.0        # segundos entre lecturas de la hoja (cuota: 60 lecturas/min)
LATIDO = 15.0          # segundos entre latidos al panel admin
ESPEJO_DESFASE_SEG = 3.0  # televisor espejo: si va más de 3 s corrido del principal, se empareja
PRECARGA = 3           # canciones pedidas por delante que se descargan
RELLENO_LISTOS = 8     # aleatorias ya resueltas por adelantado (pasar varias seguidas sin esperar)
RELLENO_GUARDAR = 2    # de ellas, cuántas se guardan ya en el TV (las demás solo dejan su enlace listo)
RECIENTES = 15         # relleno: no repetir las últimas N
COMANDO_MAX_EDAD = 120  # ignorar comandos más viejos (p. ej. de antes de reiniciar)
# False (por defecto): la canción pedida queda de SIGUIENTE y espera a que termine la
#   canción aleatoria que está sonando (no se corta). Mientras tanto ya se descarga.
# True: la canción pedida entra apenas se descarga (corta el aleatorio).
INTERRUMPIR_RELLENO = os.getenv("INTERRUMPIR_RELLENO", "0").strip().lower() in ("1", "true", "si", "sí")
RULETA_DESDE = int(os.environ.get("PLAYBAR_RULETA_DESDE", "7"))  # ruleta con 7+ en cola


class BackendApi:
    """Acceso del reproductor a la API de PlayBar GO (con la llave de su negocio)."""

    def __init__(self, api, cliente=""):
        self.api = api                 # services.api_cliente.ApiCliente
        self.cliente = str(cliente)
        self.ultimo = None
        self._config = None
        self._pool = []                # aleatorio: lo pedido en fechas anteriores
        self._t_pool = 0.0
        self._playlist = None          # canciones de la playlist del negocio
        self._t_playlist = 0.0
        self._ronda = None             # relleno: las que ya sonaron en esta vuelta (ver ya_sono)

    # -- relleno sin repetir: como barajar un mazo. Cada canción del repertorio suena UNA vez
    # antes de que se repita cualquiera; cuando ya sonaron todas, empieza otra vuelta. Se
    # guarda en el equipo, así que tampoco se repiten al reiniciar el reproductor.
    def _archivo_ronda(self):
        return CARPETA_DATOS / f"relleno_ronda_{self.cliente or 'bar'}.json"

    def _cargar_ronda(self):
        if self._ronda is None:
            try:
                self._ronda = set(json.loads(self._archivo_ronda().read_text(encoding="utf-8")))
            except Exception:
                self._ronda = set()
        return self._ronda

    def _guardar_ronda(self):
        try:
            CARPETA_DATOS.mkdir(parents=True, exist_ok=True)
            self._archivo_ronda().write_text(json.dumps(sorted(self._ronda)), encoding="utf-8")
        except Exception:
            pass

    def ya_sono(self, video_id):
        """La canción sonó (pedida o de relleno): no vuelve de relleno en esta vuelta."""
        ronda = self._cargar_ronda()
        if video_id and video_id not in ronda:
            ronda.add(video_id)
            self._guardar_ronda()

    def instantanea(self):
        snap = self.api.instantanea()
        self.ultimo = snap
        return snap

    def reordenar(self, filas):
        self.api.reordenar(filas)

    def suscripcion(self):
        try:
            return self.api.suscripcion()
        except Exception as ex:
            if "404" in str(ex):  # servidor viejo sin planes: se sigue como siempre
                return {"permitido": True}
            raise

    def marcar(self, fila, estado2=None, estado=None):
        self.api.marcar(fila, estado2=estado2, estado=estado)

    def publicar(self, estado, actual, siguiente, ack=None, instancia=None, equipo="",
                 video=None):
        try:
            return self.api.estado(estado, actual, siguiente, ack, instancia, equipo, video)
        except TypeError:  # cliente sin "un solo reproductor"
            return self.api.estado(estado, actual, siguiente, ack)

    def reclamar(self, instancia, equipo="", forzar=False, info=None):
        if not hasattr(self.api, "reclamar"):
            return {"activo": True}
        return self.api.reclamar(instancia, equipo, forzar, info)

    def registrar(self, item):
        pass  # el historial ya queda en la base (estado2 = Reproducido)

    def preparar(self, item):
        if not hasattr(self.api, "preparar"):
            return {}
        return self.api.preparar(item.video_id, item.titulo or "", item.canal or "")

    def encargo(self, equipo=""):
        if not hasattr(self.api, "encargo"):
            return {}
        try:
            return self.api.encargo(equipo)
        except Exception as ex:
            if "404" in str(ex):  # API vieja sin encargos
                return {}
            raise

    def encargo_listo(self, video_id, ok, error=""):
        if hasattr(self.api, "encargo_listo"):
            self.api.encargo_listo(video_id, ok, error)

    def config(self):
        if self._config is None:
            self._config = self.api.config()
        return self._config

    def aleatorio(self):
        """Lo pedido en fechas anteriores (se pide a la API cada 15 min, no a cada rato)."""
        if not self._pool or time.time() - self._t_pool > 900:
            try:
                self._pool, self._t_pool = self.api.aleatorio(), time.time()
                print(f"🎲 Aleatorio: {len(self._pool)} canciones del historial")
            except Exception as ex:
                print("⚠️ No se pudo traer el aleatorio (sigo con el anterior):", ex)
        return self._pool

    def canciones_playlist(self):
        """Playlist de YouTube del negocio (la define el super admin), leída con
        yt-dlp (sin cuota de API). Se guarda en disco y se refresca cada 12 h."""
        if self._playlist is not None and time.time() - self._t_playlist < 12 * 3600:
            return self._playlist
        cache = CARPETA_DATOS / f"playlist_{self.cliente or 'bar'}.json"
        try:
            pl = str(self.config().get("playlist", "")).strip()
            if not pl:
                self._playlist, self._t_playlist = [], time.time()
                return []
            url = pl if pl.startswith("http") else f"https://www.youtube.com/playlist?list={pl}"
            import yt_dlp
            with yt_dlp.YoutubeDL({"extract_flat": "in_playlist", "quiet": True,
                                   "skip_download": True, "ignoreerrors": True}) as ydl:
                info = ydl.extract_info(url, download=False) or {}
            lista = [
                {"id": e["id"], "t": e.get("title") or "", "c": e.get("channel") or e.get("uploader") or ""}
                for e in (info.get("entries") or []) if e and e.get("id")
                and (e.get("title") or "") not in ("[Private video]", "[Deleted video]")
            ]
            if lista:
                CARPETA_DATOS.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps(lista, ensure_ascii=False), encoding="utf-8")
            print(f"📃 Playlist del negocio: {len(lista)} canciones")
        except Exception as ex:
            print("⚠️ No se pudo leer la playlist del negocio:", ex)
            try:
                lista = json.loads(cache.read_text(encoding="utf-8"))
            except Exception:
                lista = []
        self._playlist, self._t_playlist = lista, time.time()
        return lista

    def elegir_relleno(self, excluir, generos=None, artistas=None, preferir=None):
        """Canción al azar: playlist del negocio + lo pedido en fechas anteriores,
        evitando las que sonaron hace poco. Si el admin escogió géneros o artistas, solo
        de esos (si no hay ninguna, se usa todo para no quedarse en silencio).
        `preferir`: si alguna de esas canciones sirve, sale una de ellas (p. ej. las ya
        guardadas en el TV, que suenan al instante)."""
        excluir = set(excluir)
        pool = list(self.aleatorio())
        ya = {i.video_id for i in pool}
        pool += [C.Item(None, p["t"], p["c"], p["id"]) for p in self.canciones_playlist()
                 if p["id"] not in ya]
        if generos or artistas:
            from tv.generos import clasificar, es_de_artistas
            del_genero = [i for i in pool
                          if (generos and (getattr(i, "genero", "") or clasificar(i.titulo, i.canal)) in generos)
                          or es_de_artistas(i.titulo, i.canal, artistas or ())]
            if del_genero:
                pool = del_genero
            else:
                print(f"ℹ️ No hay canciones de {', '.join(sorted(set(generos or ()) | set(artistas or ())))}: uso todas")
        ronda = self._cargar_ronda()
        candidatas = [i for i in pool if i.video_id not in excluir and i.video_id not in ronda]
        if not candidatas and pool:
            # ya sonó todo el repertorio: empieza otra vuelta (sin las que sonaron hace poco)
            print(f"🔁 Relleno: sonaron las {len(pool)} canciones; empieza otra vuelta")
            ronda.clear()
            self._guardar_ronda()
            candidatas = [i for i in pool if i.video_id not in excluir] or pool
        if not candidatas:
            return None
        if preferir:
            mejores = [i for i in candidatas if i.video_id in preferir]
            if mejores:
                candidatas = mejores
        it = random.choice(candidatas)
        return C.Item(None, it.titulo, it.canal, it.video_id)


AVISAR_SIN_RED_SEG = 45
AYUDA_CADA_SEG = 20  # cada cuánto se pregunta si hay canciones para subir a la nube
YT_BLOQUEO_SEG = 30 * 60  # tras un "confirma que no eres un bot", este equipo no ayuda a la nube
ESPERANDO_CADA_SEG = 8    # cada cuánto se revisa si ya llegaron a la nube las que se esperan
ESPERA_NUBE_MAX_SEG = 15 * 60


def _youtube_bloqueado(ex):
    """YouTube pide iniciar sesión ("confirm you're not a bot"): bloqueo a la conexión del
    equipo, no a la canción."""
    t = str(ex).lower()
    return "not a bot" in t or "sign in to confirm" in t
PLAN_CADA_SEG = 60
PLAN_BLOQUEADO_SEG = 15


def _explicar(ex):
    texto = f"{type(ex).__name__}: {ex}"
    if "Timeout" in texto or "timed out" in texto:
        return "El servidor no responde (internet lento o caído)."
    if "Connection" in texto or "Max retries" in texto or "NameResolution" in texto:
        return "Sin internet o sin conexión con el servidor."
    return texto[:120]


def _disco_lleno(ex):
    t = str(ex)
    return type(ex).__name__ == "DiscoLleno" or "No space left" in t or "Errno 28" in t


class Motor:
    def __init__(self, backend, descargas, pantalla, ahora=time.time):
        self.backend = backend
        self.desc = descargas
        self.ui = pantalla
        self.ahora = ahora

        self.actual = None       # Item que suena
        self.relleno = False
        self.pausado = False
        self.previo = None       # para "anterior"
        self.token = 0           # identifica la reproducción vigente
        self.ocupado = False     # preparando una canción
        self.recientes = deque(maxlen=RECIENTES)
        self.snap = None

        self._en_curso = {}      # video_id -> Task de descarga
        self._sem = asyncio.Semaphore(2)
        self._lock = asyncio.Lock()  # una sola operación de estado a la vez
        self._fallos = {}        # video_id -> descargas fallidas
        self._pend = []          # marcas que no se pudieron escribir [(fila, estado2, estado)]
        self._hechas = set()     # filas que ya sonaron en esta sesión (aunque la hoja no lo sepa)
        self._rellenos = []  # próximas aleatorias, elegidas y descargadas por adelantado (en orden)
        self._marcas = set()      # escrituras a la API en segundo plano
        self._preparando_relleno = False
        self._gastadas = 0  # aleatorias listas que ya se usaron (para reponerlas sin esperar)
        self._ultimo_cid = None
        # Un solo reproductor activo por bar (como Spotify): si el bar se abre en otro
        # equipo, este se detiene y muestra "Usar aquí".
        import socket
        import uuid
        self.instancia = uuid.uuid4().hex
        try:
            self.equipo = socket.gethostname()[:40] or "Reproductor"
        except Exception:
            self.equipo = "Reproductor"
        try:
            from tv.config import es_android
            if es_android() or self.equipo.lower() == "localhost":
                self.equipo = "Televisor"
        except Exception:
            pass
        self.inactivo = False
        self.otro_equipo = ""
        # Bar con varios televisores: el principal maneja la cola; este, si es "espejo",
        # muestra la misma canción que el principal, en la misma parte.
        self.espejo = False
        self._espejo_vid = ""      # video del principal que este espejo ya está mostrando
        self._espejo_tarea = None  # descarga en curso de la canción del principal
        self.info = {}  # modelo, sistema, RAM... del equipo (lo llena la app; se ve en /super)
        self.alerta = ""          # aviso que se queda hasta que se arregle (ej. disco lleno)
        self.plan = None          # prueba gratis / plan del negocio (lo dice la API)
        self.bloqueado = False    # prueba terminada o plan vencido: no suena nada nuevo
        self._t_plan = 0.0
        self._ack = None
        self._pub = None
        self._t_pub = 0.0
        self.error = ""
        self._t_ayuda = 0.0
        self._ayudando = False
        # YouTube bloqueó este equipo ("confirma que no eres un bot"): las canciones nuevas se
        # piden a la nube (las sube un equipo de otro bar) en vez de marcarlas con error.
        self._yt_bloqueado_hasta = 0.0
        self._esperando = {}      # video_id -> (desde, item): esperando que llegue a la nube
        self._puente = False      # suena una aleatoria mientras baja la canción pedida
        self._puente_vid = ""     # la última canción pedida que se esperó así
        self._t_esperando = 0.0

    # ------------------------------------------------------------------ bucle
    async def correr(self):
        desde = None  # cuándo empezó a fallar la conexión
        await self._reclamar()  # ¿ya suena en otro equipo? (si no hay red, sigue normal)
        while True:
            if self.inactivo:  # suena en otro equipo: espera a que toquen "Usar aquí"
                await asyncio.sleep(1)
                continue
            try:
                if self.espejo:
                    await self._tick_espejo()
                else:
                    await self.tick()
                if desde is not None:
                    print(f"✅ Conexión recuperada ({int(self.ahora() - desde)} s sin servidor)")
                desde = None
                if self.error:
                    self.error = ""
                    if self.snap is not None:
                        await self._ui_lista(self.snap)
            except Exception as ex:  # nunca morir por un fallo de red
                print(f"⚠️ Motor: {type(ex).__name__}: {ex}")
                desde = desde if desde is not None else self.ahora()
                # Un corte de segundos (internet, el servidor reiniciándose) no se muestra:
                # la música sigue igual. Solo se avisa si dura más de AVISAR_SIN_RED_SEG.
                if self.ahora() - desde >= AVISAR_SIN_RED_SEG and not self.error:
                    self.error = _explicar(ex)
                    await self._ui_estado()
                    if self.snap is not None:
                        await self._ui_lista(self.snap)
            await asyncio.sleep(INTERVALO)

    async def _revisar_plan(self):
        """Cada minuto (cada 15 s si está bloqueado): ¿el negocio puede seguir sonando?
        Si la API no responde se conserva lo último (un corte de internet no bloquea)."""
        if not hasattr(self.backend, "suscripcion"):
            return
        cada = PLAN_BLOQUEADO_SEG if self.bloqueado else PLAN_CADA_SEG
        if self.ahora() - self._t_plan < cada:
            return
        self._t_plan = self.ahora()
        try:
            info = await asyncio.to_thread(self.backend.suscripcion)
        except Exception as ex:
            print(f"ℹ️ No se pudo revisar el plan: {ex}")
            return
        self.plan = info
        bloquear = not info.get("permitido", True)
        if bloquear != self.bloqueado:
            self.bloqueado = bloquear
            print(("🔒 " if bloquear else "🔓 ") + str(info.get("titulo", "")))
            if bloquear and hasattr(self.ui, "preparar_siguiente"):
                await self.ui.preparar_siguiente(None)  # no dejar lista otra canción
        if hasattr(self.ui, "mostrar_plan"):
            await self.ui.mostrar_plan(info, self.actual is not None)

    async def _revisar_disco(self):
        """Cada minuto: si queda poco espacio, el TV borra canciones viejas; si aun así falta,
        avisa en pantalla."""
        if not hasattr(self.desc, "espacio_libre") or self.ahora() - getattr(self, "_t_disco", 0) < 60:
            return
        self._t_disco = self.ahora()
        from tv.descargas_tv import LIBRE_AVISO, LIBRE_CRITICO
        if hasattr(self.desc, "liberar_espacio"):  # TV: borra lo que hace tiempo no suena
            try:
                await asyncio.to_thread(self.desc.liberar_espacio)
            except Exception as ex:
                print(f"⚠️ No se pudo liberar espacio: {ex}")
        libre = await asyncio.to_thread(self.desc.espacio_libre)
        gb = libre / 1024 ** 3
        if libre < LIBRE_CRITICO:
            await self._avisar_disco(f"quedan {gb:.1f} GB")
        elif libre < LIBRE_AVISO and getattr(self.desc, "nube", None) is None:
            texto = (f"💾 Queda poco espacio en la memoria del TV ({gb:.1f} GB). Desinstala apps que no "
                     "uses para que las canciones nuevas se puedan seguir descargando.")
            if self.alerta != texto:
                print(f"💾 Poco espacio: {gb:.1f} GB libres")
                self.alerta = texto
                if self.snap is not None:
                    await self._ui_lista(self.snap)
        elif self.alerta.startswith("💾"):
            self.alerta = ""  # ya liberaron espacio
            if self.snap is not None:
                await self._ui_lista(self.snap)

    async def tick(self):
        # Lo que va por internet se hace SIN el candado: si el servidor tarda, el cambio
        # de canción (al_terminar) no queda esperando y la música nunca se detiene.
        await self._revisar_plan()
        try:
            await self._revisar_disco()
        except Exception as ex:
            print("ℹ️ revisar disco:", ex)
        await self._reintentar_marcas()
        self._ayudar_nube()
        await self._revisar_esperando()
        try:
            snap = await asyncio.to_thread(self.backend.instantanea)
        except Exception:
            # Sin servidor (internet...): si no suena nada, seguir con la última
            # lectura para no quedarse en silencio. Los cambios se escriben después.
            async with self._lock:
                if self.actual is None and not self.ocupado and self.snap is not None:
                    await self._decidir(self.snap)
            if self.snap is not None:
                await self._ui_lista(self.snap)
            raise
        async with self._lock:
            self.snap = snap
            self._revisar_generos()
            self._revisar_volumen()
            if await self._comandos(snap):
                # el comando cambió el estado: la lectura quedó vieja, se relee
                try:
                    snap = await asyncio.to_thread(self.backend.instantanea)
                    self.snap = snap
                except Exception:
                    pass
            await self._decidir(snap)
            self._precargar(snap)
            await self._anticipar(snap)
        await self._publicar(snap)
        await self._ui_lista(snap)

    # ----------------------------------------------------------- decisiones
    def _filas_pendientes(self):
        return {f for f, _, _ in self._pend}

    async def _decidir(self, snap):
        if self.bloqueado and self.actual is None:
            return  # prueba terminada / plan vencido: la canción que sonaba terminó y se para
        omitir = self._filas_pendientes() | self._hechas
        marcada = snap.actual
        if marcada and marcada.fila in omitir:
            marcada = None
        cola = [i for i in snap.cola if i.fila not in omitir
                and not (self.actual is not None and i.fila == self.actual.fila)
                and i.video_id not in self._esperando]  # las que vienen de la nube esperan
        if marcada is not None and marcada.video_id in self._esperando:
            marcada = None

        if self.actual is None:
            if marcada:
                await self._tomar(marcada, ya_marcada=True)
            elif cola:
                # La pedida todavía no bajó: mientras tanto suena una que ya esté guardada
                # (nunca silencio); apenas baje, entra la pedida.
                # Solo una vez por canción: si tampoco bajó en ese tiempo, se intenta directo
                # (y si falla se marca el error, en vez de quedar esperando para siempre).
                vid = cola[0].video_id
                if not self.desc.ruta(vid) and vid != self._puente_vid and hasattr(self.desc, "rapido"):
                    try:  # ¿está en la nube? entonces suena ya (unos segundos como mucho)
                        await asyncio.wait_for(asyncio.to_thread(self.desc.rapido, vid), 6)
                    except Exception:
                        pass
                if not self.desc.ruta(vid) and vid != self._puente_vid:
                    if vid not in self._en_curso:
                        self._lanzar_descarga(vid, cola[0])
                    await self._poner_relleno(solo_listas=True)
                    self._puente = self.actual is not None
                    self._puente_vid = vid
                if self.actual is None:
                    await self._tomar(cola[0])
            else:
                await self._poner_relleno()
        elif self.relleno:
            if cola and (INTERRUMPIR_RELLENO or (self._puente and self.desc.ruta(cola[0].video_id))):
                self._puente = False
                await self._tomar(cola[0])
        elif self.actual.fila is not None and self.actual.fila not in self._filas_pendientes():
            # Solo se corta si en la hoja ESA fila fue quitada a propósito (admin la
            # eliminó). Que otra fila diga "En reproduccion" es un dato viejo: se corrige.
            fila_hoja = next((i for i in snap.items if i.fila == self.actual.fila), None)
            if fila_hoja is not None and fila_hoja.estado2 in (C.E_ELIM, C.E_ERROR):
                await self._terminar("externo")
            elif marcada and marcada.fila != self.actual.fila:
                await self._corregir_marcada(marcada)

    async def _corregir_marcada(self, marcada):
        """Otra fila quedó como "En reproduccion" en la hoja (escritura atrasada)."""
        if marcada.fila in self._filas_pendientes():
            return
        estado = C.E_HECHO if marcada.fila in self._hechas else C.E_SIGUE
        print(f"🩹 Corrigiendo fila {marcada.fila}: {estado}")
        await self._marcar(marcada.fila, e2=estado)
        if self.actual and self.actual.fila is not None:
            await self._marcar(self.actual.fila, e2=C.E_PLAY)

    async def _tomar(self, item, ya_marcada=False):
        """Descarga `item` (el relleno sigue sonando) y lo pone a sonar."""
        self.ocupado = True
        try:
            await self._ui_estado(f"Preparando: {item.titulo}")
            try:
                ruta = await self._descargar(item.video_id, item)
                self.alerta = ""
            except Exception as ex:
                if _disco_lleno(ex):  # culpa del PC, no del video: no se marca ni se quita
                    await self._avisar_disco(ex)
                    return
                if _youtube_bloqueado(ex) and hasattr(self.backend, "preparar"):
                    # no es culpa de la canción: se pide a la nube y mientras suenan otras
                    self._yt_bloqueado_hasta = self.ahora() + YT_BLOQUEO_SEG
                    if item.video_id not in self._esperando:
                        print(f"⏳ YouTube no deja bajar «{item.titulo}» en este equipo: se pide a la nube")
                        self._esperando[item.video_id] = (self.ahora(), item)
                        self._t_esperando = 0.0
                    if ya_marcada and item.fila is not None:
                        self._marcar_luego(item.fila, e2=C.E_SIGUE)  # vuelve a la cola mientras llega
                    return
                n = self._fallos.get(item.video_id, 0) + 1
                self._fallos[item.video_id] = n
                print(f"❌ No se pudo descargar {item.video_id} (intento {n}): {ex}")
                if n >= 2:  # un corte de red momentáneo no debe descartar la canción
                    await self._marcar(item.fila, e2=C.E_ERROR, estado=C.E_ERROR)
                return
            if self.actual is not None and self.relleno:
                self.previo = self.actual
            await self._reproducir(item, ruta, relleno=False)  # primero suena…
            if not ya_marcada:  # …y la marca viaja a la API en segundo plano
                self._marcar_luego(item.fila, e2=C.E_PLAY,
                                   estado=None if item.estado == "Agregado" else "Agregado")
        finally:
            self.ocupado = False

    def _lanzar_ruleta(self):
        """Ruleta de la suerte (7 o más en cola): al empezar una canción, la ruleta elige al azar
        una de la cola desde el 2.º puesto y la deja justo debajo de la siguiente (la siguiente
        no se mueve: ya está lista para sonar). Se guarda el orden y luego se anima en pantalla."""
        try:
            if self.espejo or self.snap is None or not hasattr(self.ui, "girar_lista"):
                return
            if str((self.snap.control or {}).get("ruleta", True)).lower() in ("false", "0", "no"):
                return
            omitir = self._hechas | ({self.actual.fila} if self.actual and self.actual.fila is not None
                                     else set())
            cola = [i for i in self.snap.cola if i.fila not in omitir]
            if len(cola) < RULETA_DESDE:
                return
            ganador = random.choice(cola[1:])
            nuevo = [cola[0], ganador] + [i for i in cola[1:] if i.fila != ganador.fila]
            asyncio.ensure_future(self._girar_ruleta(cola, ganador, [i.fila for i in nuevo]))
        except Exception as ex:
            print(f"ℹ️ Ruleta: {ex}")

    async def _girar_ruleta(self, cola, ganador, filas):
        try:
            await asyncio.to_thread(self.backend.reordenar, filas)  # primero queda guardado
        except Exception as ex:
            print(f"⚠️ Ruleta: no se pudo guardar el orden ({ex}); esta vez no gira")
            return
        print(f"🎰 Ruleta: ganó «{ganador.titulo[:50]}» (suena después de «{cola[0].titulo[:40]}»)")
        try:
            self.snap = await asyncio.to_thread(self.backend.instantanea)
        except Exception:
            pass
        try:
            await self.ui.girar_lista(cola, ganador)
        except Exception as ex:
            print(f"ℹ️ Ruleta (pantalla): {ex}")

    async def _avisar_disco(self, ex):
        texto = ("💾 Memoria del TV llena: desinstala apps que no uses para liberar espacio. "
                 "Las canciones guardadas siguen sonando; las nuevas se descargan cuando haya espacio.")
        if self.alerta != texto:
            print(f"💾 DISCO LLENO: {ex}")
        self.alerta = texto
        if self.snap is not None:
            await self._ui_lista(self.snap)

    def _generos(self):
        from tv.generos import lista
        return lista(((self.snap.control if self.snap else {}) or {}).get("generos", ""))

    def _artistas(self):
        from tv.generos import artistas
        return artistas(((self.snap.control if self.snap else {}) or {}).get("generos", ""))

    async def _elegir_relleno(self, extra=(), preferir=None):
        gen, art = self._generos(), self._artistas()
        evitar = self._evitar() + list(extra)
        if preferir:
            try:
                return await asyncio.to_thread(self.backend.elegir_relleno, evitar, gen, art, preferir)
            except TypeError:  # un backend sin `preferir`
                pass
        try:
            return await asyncio.to_thread(self.backend.elegir_relleno, evitar, gen, art)
        except TypeError:  # respaldo para un backend sin filtro de géneros
            return await asyncio.to_thread(self.backend.elegir_relleno, evitar)

    def _en_tv(self, video_id):
        """True si la canción ya está guardada en el TV (no un enlace de internet): entra al
        instante, sin cargar nada."""
        r = self.desc.ruta(video_id)
        return bool(r) and not str(r).startswith(("http://", "https://"))

    def _indice_listo(self):
        """Cuál de las aleatorias listas suena primero: la primera ya guardada en el TV (las
        que solo tienen enlace tardan en cargar de internet); si no hay, la primera."""
        for n, it in enumerate(self._rellenos):
            if self._en_tv(it.video_id):
                return n
        return 0

    def _evitar(self):
        """Lo que no debe salir de nuevo: lo que sonó hace poco y lo que ya está en espera."""
        return list(self.recientes) + [i.video_id for i in self._rellenos]

    def _revisar_volumen(self):
        """El volumen del bar que pone el admin en su panel."""
        nivel = ((self.snap.control if self.snap else {}) or {}).get("volumen")
        if nivel is not None and hasattr(self.ui, "fundido"):
            self.ui.fundido.poner_nivel(int(nivel))

    def _revisar_generos(self):
        """Si el admin cambió los géneros, las aleatorias ya escogidas se descartan."""
        gen = (frozenset(self._generos()), frozenset(self._artistas()))
        if gen != getattr(self, "_gen_previos", None):
            if getattr(self, "_gen_previos", None) is not None:
                print(f"🎚️ Relleno: {', '.join(sorted(gen[0] | gen[1])) or 'todo'}")
                self._rellenos = []
            self._gen_previos = gen

    async def _preparar_relleno(self):
        """Mientras suena una canción, deja resueltas las próximas aleatorias (RELLENO_LISTOS):
        así se puede pasar varias seguidas sin esperar. Se escogen una tras otra (es instantáneo)
        y se resuelven TODAS A LA VEZ (cada una pide su enlace a la nube: en serie tardaba varios
        segundos por canción y al pasar 3 seguidas se agotaban)."""
        lenta = None
        for _ronda in range(3):
            falta = RELLENO_LISTOS - len(self._rellenos)
            if falta <= 0:
                break
            candidatas = []
            for _ in range(falta + 2):
                try:
                    item = await self._elegir_relleno(extra=[c.video_id for c in candidatas])
                except Exception as ex:
                    print(f"⚠️ No se pudo preparar un aleatorio: {ex}")
                    break
                if item is None:
                    break
                if item.video_id in self._evitar() or any(c.video_id == item.video_id for c in candidatas):
                    continue  # el historial es corto: no hay más canciones distintas
                candidatas.append(item)
            if not candidatas:
                break
            ya = len(self._rellenos)
            res = await asyncio.gather(
                *(self._rapida(c, guardar=(ya + n) < RELLENO_GUARDAR) for n, c in enumerate(candidatas)),
                return_exceptions=True)
            for c, r in zip(candidatas, res):
                if isinstance(r, Exception):
                    print(f"⚠️ No se pudo preparar un aleatorio: {r}")
                elif r:
                    if len(self._rellenos) < RELLENO_LISTOS and c.video_id not in self._evitar():
                        self._rellenos.append(c)
                elif lenta is None:
                    lenta = c  # hay que bajarla de YouTube (lento): solo si no hay otra
            if len(self._rellenos) >= RELLENO_LISTOS:
                break
        if not self._rellenos and lenta is not None:
            try:
                await self._descargar(lenta.video_id, lenta)
                self._rellenos.append(lenta)
            except Exception as ex:
                print(f"⚠️ No se pudo preparar un aleatorio: {ex}")

    async def _rapida(self, item, guardar=True):
        """Ruta si la canción está guardada en el TV o en la nube (suena ya); si no, None.
        `guardar`: además se anota para guardarla en el TV (si no, solo se deja listo su enlace)."""
        if not hasattr(self.desc, "rapido"):
            return self.desc.ruta(item.video_id)
        try:
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(self.desc.rapido, item.video_id, guardar), 10)
            except TypeError:  # un descargador sin ese parámetro
                return await asyncio.wait_for(asyncio.to_thread(self.desc.rapido, item.video_id), 10)
        except Exception:
            return None

    async def _relleno_guardado(self, intentos=15):
        """Una aleatoria que YA está guardada en el TV (para cuando pasan varias seguidas:
        suena al instante, sin cargar de internet)."""
        if hasattr(self.desc, "guardadas"):
            try:
                ids = await asyncio.to_thread(self.desc.guardadas)
            except Exception:
                ids = set()
            ids = set(ids) - set(self.recientes)
            if ids:
                item = await self._elegir_relleno(preferir=ids)
                if item is not None and self._en_tv(item.video_id):
                    return item
            return None
        for _ in range(intentos):
            item = await self._elegir_relleno()
            if item is None:
                return None
            if self._en_tv(item.video_id):
                return item
        return None

    async def _poner_relleno(self, solo_listas=False):
        """`solo_listas`: únicamente una que ya esté guardada en el equipo (sin descargar)."""
        self.ocupado = True
        try:
            self._rellenos = [i for i in self._rellenos if i.video_id not in self.recientes]
            # 1) una de las listas que ya está guardada en el TV: entra al instante
            n = self._indice_listo()
            if self._rellenos and self._en_tv(self._rellenos[n].video_id):
                sig = self._rellenos.pop(n)
                self._gastadas += 1  # el grupo bajó: se repone enseguida
                await self._reproducir(sig, self.desc.ruta(sig.video_id), relleno=True)
                return
            # 2) ninguna de las listas está guardada aún (pasaron varias seguidas): una de las
            #    que ya están guardadas en el TV, antes que cargar una de internet (tarda)
            item = await self._relleno_guardado()
            if item is not None:
                await self._reproducir(item, self.desc.ruta(item.video_id), relleno=True)
                return
            # 2b) las listas que solo tienen su enlace de la nube
            while self._rellenos:
                sig = self._rellenos.pop(0)
                self._gastadas += 1
                ruta = self.desc.ruta(sig.video_id)
                if ruta:
                    await self._reproducir(sig, ruta, relleno=True)
                    return
            if solo_listas:
                return
            # 3) una que esté en la nube (entra en un par de segundos)
            for _ in range(2):
                cand = []
                for _n in range(4):
                    item = await self._elegir_relleno(extra=[c.video_id for c in cand])
                    if item is None:
                        break
                    if item.video_id not in self.recientes and not any(c.video_id == item.video_id for c in cand):
                        cand.append(item)
                if not cand:
                    break
                res = await asyncio.gather(*(self._rapida(c) for c in cand), return_exceptions=True)
                for c, r in zip(cand, res):
                    if r and not isinstance(r, Exception):
                        await self._reproducir(c, r, relleno=True)
                        return
            # 4) ninguna en la nube: se baja de YouTube
            for _ in range(3):
                item = await self._elegir_relleno()
                if item is None:
                    await self._ui_estado("Sin canciones en cola ni historial")
                    return
                try:
                    ruta = await self._descargar(item.video_id, item)
                    self.alerta = ""
                except Exception as ex:
                    if _disco_lleno(ex):
                        await self._avisar_disco(ex)
                        return
                    print(f"❌ Relleno {item.video_id}: {ex}")
                    self.recientes.append(item.video_id)
                    continue
                await self._reproducir(item, ruta, relleno=True)
                return
        finally:
            self.ocupado = False

    async def _reproducir(self, item, ruta, relleno):
        self.actual = item
        self.relleno = relleno
        self.pausado = False
        self.token += 1
        self.recientes.append(item.video_id)
        if hasattr(self.backend, "ya_sono"):
            self.backend.ya_sono(item.video_id)
        try:
            os.utime(ruta, None)  # "sonó hoy": al limpiar espacio, se borran las que hace más tiempo no suenan
        except (OSError, TypeError):
            pass
        await self.ui.reproducir(ruta, item, self.token)
        print(f"▶️ {'(relleno) ' if relleno else ''}{item.titulo}")
        self._lanzar_ruleta()
        await self._anticipar()
        if self.snap is not None:
            self._precargar(self.snap)  # prepara ya las próximas, sin esperar la próxima revisión

    async def _terminar(self, motivo):
        """Cierra la canción actual y pasa a la siguiente."""
        item = self.actual
        if item is not None and item.fila is not None and motivo != "externo":
            self._hechas.add(item.fila)
            self._marcar_luego(item.fila, e2=C.E_HECHO)  # no se espera a la API
        self.previo = item
        self.actual = None
        self.relleno = False
        self.token += 1  # invalida eventos tardíos del video anterior
        # La siguiente se decide con la última lectura (tiene máx. 4 s): sin esperar a la red.
        try:
            if self.snap is not None:
                await self._decidir(self.snap)
            else:
                self.snap = await asyncio.to_thread(self.backend.instantanea)
                await self._decidir(self.snap)
        except Exception as ex:
            print(f"⚠️ Siguiente canción se decidirá en el próximo ciclo: {ex}")
        if self.bloqueado and self.actual is None:
            try:
                await self.ui.pausar()  # que no siga sonando la que entró sola
            except Exception:
                pass
            if hasattr(self.ui, "mostrar_plan"):
                await self.ui.mostrar_plan(self.plan or {}, False)

    async def al_terminar(self, token):
        """La UI avisa que el video llegó al final."""
        if self.inactivo or self.espejo:  # el espejo espera la siguiente del principal
            return
        async with self._lock:
            if token == self.token and self.actual is not None:
                await self._terminar("ok")

    async def al_error(self, token, mensaje):
        """El reproductor no pudo abrir el archivo."""
        if self.espejo:
            reintentar = getattr(self.desc, "reintentar_liviano", None)
            if self.actual is not None and reintentar is not None:
                if await asyncio.to_thread(reintentar, self.actual.video_id):
                    self._espejo_vid = ""  # la próxima revisión la vuelve a poner
            return
        async with self._lock:
            if token != self.token or self.actual is None:
                return
            print(f"❌ Error de reproducción: {mensaje}")
            it = self.actual
            # TV: antes de descartarla, se vuelve a bajar en 480p (más liviana); la cola la
            # toma de nuevo sola. Si vuelve a fallar, entonces sí se salta.
            reintentar = getattr(self.desc, "reintentar_liviano", None)
            if reintentar is not None and await asyncio.to_thread(reintentar, it.video_id):
                self.actual = None
                self.relleno = False
                self.token += 1
                return
            if it.fila is not None:
                await self._marcar(it.fila, e2=C.E_ERROR, estado=C.E_ERROR)
            self.previo = None
            self.actual = None
            self.relleno = False
            self.token += 1

    # ------------------------------------------- ayudar a llenar la nube
    def _ayudar_nube(self):
        """Los TV Samsung/LG usan el reproductor del navegador, que no puede bajar de YouTube:
        las canciones que piden y no están en la nube las baja y sube un equipo con la app.
        Este equipo ayuda solo cuando no está bajando nada suyo, de a una canción."""
        if (self.ahora() - self._t_ayuda < AYUDA_CADA_SEG or self._ayudando or self._en_curso
                or self.bloqueado or self.inactivo or self.ahora() < self._yt_bloqueado_hasta
                or getattr(self.desc, "nube", None) is None or not hasattr(self.backend, "encargo")):
            return
        self._t_ayuda = self.ahora()
        self._ayudando = True

        async def _hacer():
            vid = ""
            try:
                e = await asyncio.to_thread(self.backend.encargo, self.equipo)
                vid = (e or {}).get("video_id") or ""
                if not vid:
                    return
                print(f"📦 Ayudando a la nube: «{e.get('titulo', '')[:60]}»")
                ok, error = False, ""
                try:
                    item = C.Item(None, e.get("titulo") or "", e.get("canal") or "", vid)
                    ruta = await self._descargar(vid, item)
                    # con el nombre que busca el navegador (aunque se haya usado otro video)
                    ok = await asyncio.to_thread(self.desc.nube.subir,
                                                 self.desc._archivo_nube(vid), ruta)
                    error = "" if ok else "no se pudo subir"
                except Exception as ex:
                    error = str(ex)[:300]
                    print(f"⚠️ No se pudo ayudar con {vid}: {error[:100]}")
                    if _youtube_bloqueado(ex):
                        self._yt_bloqueado_hasta = self.ahora() + YT_BLOQUEO_SEG
                await asyncio.to_thread(self.backend.encargo_listo, vid, ok, error)
            except Exception as ex:
                print(f"ℹ️ Ayuda a la nube: {type(ex).__name__}: {str(ex)[:80]}")
            finally:
                self._ayudando = False
                if vid:
                    self._t_ayuda = 0.0  # si hubo una, de una se pregunta por la siguiente

        t = asyncio.ensure_future(_hacer())
        self._marcas.add(t)
        t.add_done_callback(self._marcas.discard)

    async def _revisar_esperando(self):
        """Las canciones que YouTube no dejó bajar: si ya están en la nube se bajan de ahí
        (y entran en el próximo turno); si en 15 min nadie las subió, se marcan con error."""
        if not self._esperando or self.ahora() - self._t_esperando < ESPERANDO_CADA_SEG:
            return
        self._t_esperando = self.ahora()
        for vid, (desde, item) in list(self._esperando.items()):
            try:
                r = await asyncio.to_thread(self.backend.preparar, item) or {}
            except Exception as ex:
                print(f"ℹ️ No se pudo preguntar a la nube por {vid}: {ex}")
                return
            if r.get("listo") and r.get("archivo") and getattr(self.desc, "nube", None) is not None:
                destino = Path(self.desc.carpeta) / f"{vid}.mp4"
                if await asyncio.to_thread(self.desc.nube.bajar, r["archivo"], destino):
                    print(f"☁️ «{item.titulo}» llegó a la nube: entra a la cola")
                    self._esperando.pop(vid, None)
                    self._fallos.pop(vid, None)
            elif r.get("estado") == "fallo" or self.ahora() - desde > ESPERA_NUBE_MAX_SEG \
                    or not r.get("activo", True):
                print(f"❌ «{item.titulo}» no llegó a la nube: se descarta")
                self._esperando.pop(vid, None)
                await self._marcar(item.fila, e2=C.E_ERROR, estado=C.E_ERROR)

    # ------------------------------------------------------------- comandos
    async def _comandos(self, snap):
        """Ejecuta el comando pendiente del admin. True si cambió el estado."""
        c = snap.control
        cid = c.get("comando_id", "")
        if not cid or cid == c.get("ack") or cid == self._ultimo_cid:
            return False
        self._ultimo_cid = cid
        try:
            edad = self.ahora() - int(cid.split("-")[0])
        except ValueError:
            edad = 0
        cmd = c.get("comando", "")
        cambio = False
        if edad <= COMANDO_MAX_EDAD:
            print(f"🎛️ Comando admin: {cmd}")
            cambio = await self._ejecutar(cmd)
        self._ack = cid
        return cambio

    async def reordenar(self, filas):
        """Nuevo orden de la cola elegido en la pantalla (arrastrando)."""
        async with self._lock:
            try:
                await asyncio.to_thread(self.backend.reordenar, filas)
                self.snap = await asyncio.to_thread(self.backend.instantanea)
                await self._ui_lista(self.snap)
            except Exception as ex:
                print("⚠️ No se pudo guardar el nuevo orden:", ex)

    async def ejecutar(self, cmd):
        """Botones locales de la pantalla (toman el candado si cambian la cola)."""
        if self.inactivo:
            return  # suena en otro equipo: primero hay que tocar "Usar aquí"
        if cmd in ("pausar", "reanudar"):
            await self._ejecutar(cmd)
        else:
            async with self._lock:
                await self._ejecutar(cmd)
        if self.snap is not None:
            await self._ui_lista(self.snap)

    async def _ejecutar(self, cmd):
        """Lógica de cada comando. Devuelve True si cambió qué suena."""
        if cmd == "pausar" and self.actual:
            await self.ui.pausar()
            self.pausado = True
        elif cmd == "reanudar" and self.actual:
            await self.ui.reanudar()
            self.pausado = False
        elif cmd == "siguiente":
            if self.actual is not None:
                await self._terminar("saltada")
            elif self.snap is not None:
                await self._decidir(self.snap)
            return True
        elif cmd == "anterior":
            await self._anterior()
            return True
        return False

    async def _anterior(self):
        prev, cur = self.previo, self.actual
        if prev is None:
            return
        if prev.fila is not None:
            self._hechas.discard(prev.fila)
        if cur is not None and cur.fila is not None:
            await self._marcar(cur.fila, e2=C.E_COLA)  # vuelve al inicio de la cola
        if prev.fila is not None:
            await self._marcar(prev.fila, e2=C.E_PLAY)
        self.previo = None
        self.ocupado = True
        try:
            ruta = await self._descargar(prev.video_id, prev)
            await self._reproducir(prev, ruta, relleno=prev.fila is None)
        except Exception as ex:
            print(f"❌ No se pudo volver a la anterior: {ex}")
        finally:
            self.ocupado = False

    # ------------------------------------------------------- hoja / marcas
    async def _marcar(self, fila, e2=None, estado=None):
        if fila is None:
            return
        try:
            await asyncio.to_thread(self.backend.marcar, fila, e2, estado)
        except Exception as ex:
            print(f"⚠️ No se pudo escribir en la hoja (se reintenta): {ex}")
            self._pend.append((fila, e2, estado))

    def _marcar_luego(self, fila, e2=None, estado=None):
        """Escribe en la API sin frenar la música (si falla, se reintenta en el próximo ciclo)."""
        if fila is None:
            return
        self._pend.append((fila, e2, estado))  # cuenta como pendiente mientras viaja

        async def _ir():
            try:
                await asyncio.to_thread(self.backend.marcar, fila, e2, estado)
                try:
                    self._pend.remove((fila, e2, estado))
                except ValueError:
                    pass
            except Exception as ex:
                print(f"⚠️ No se pudo escribir (se reintenta): {ex}")

        t = asyncio.ensure_future(_ir())
        self._marcas.add(t)
        t.add_done_callback(self._marcas.discard)

    async def _reintentar_marcas(self):
        # las pendientes siguen anotadas mientras se reintenta (así _decidir las respeta)
        for marca in list(self._pend):
            try:
                await asyncio.to_thread(self.backend.marcar, *marca)
            except Exception:
                break  # sigue sin servidor: se reintenta en el próximo ciclo
            try:
                self._pend.remove(marca)
            except ValueError:
                pass

    # ------------------------------------------------------------ descargas
    async def _descargar(self, video_id, item=None):
        ruta = self.desc.ruta(video_id)
        if ruta:
            return ruta
        tarea = self._en_curso.get(video_id)
        if tarea is None:
            tarea = self._lanzar_descarga(video_id, item)
        return await tarea

    def _lanzar_descarga(self, video_id, item=None):
        titulo = getattr(item, "titulo", None)
        canal = getattr(item, "canal", None)

        async def _hacer():
            if hasattr(self.desc, "rapido"):
                ya = await asyncio.to_thread(self.desc.rapido, video_id)
                if ya:  # guardada o en la nube: sin esperar a que terminen otras descargas
                    return ya
            async with self._sem:
                if titulo:  # con el nombre puede buscar otro video si este no sirve
                    return await asyncio.to_thread(self.desc.obtener, video_id, titulo, canal)
                return await asyncio.to_thread(self.desc.obtener, video_id)

        tarea = asyncio.ensure_future(_hacer())
        self._en_curso[video_id] = tarea

        def _fin(t):
            self._en_curso.pop(video_id, None)
            if not t.cancelled():
                t.exception()  # evita "exception was never retrieved"

        tarea.add_done_callback(_fin)
        return tarea

    def _precargar(self, snap):
        omitir = self._hechas | ({self.actual.fila} if self.actual and self.actual.fila else set())
        pendientes = [i for i in snap.cola if i.fila not in omitir][:PRECARGA]
        for it in pendientes:
            if not self.desc.ruta(it.video_id) and it.video_id not in self._en_curso:
                self._lanzar_descarga(it.video_id, it)
        # si no hay pedidos esperando, deja lista la próxima aleatoria
        # (con pedidos, al menos una: es la que suena si la pedida no alcanza a bajar)
        if (self.actual is not None and not self._preparando_relleno
                and len(self._rellenos) < (1 if pendientes else RELLENO_LISTOS)):
            self._preparando_relleno = True

            async def _prep():
                antes = self._gastadas
                try:
                    await self._preparar_relleno()
                finally:
                    self._preparando_relleno = False
                if self._gastadas != antes and self.snap is not None:
                    self._precargar(self.snap)  # pasaron canciones mientras tanto: se repone ya

            t = asyncio.ensure_future(_prep())
            self._marcas.add(t)
            t.add_done_callback(self._marcas.discard)

    def mezcla_activa(self):
        """¿El bar prendió la mezcla tipo DJ en el panel? (barato: solo lee el control)"""
        try:
            return ((self.snap.control if self.snap else {}) or {}).get("mezcla") is True
        except Exception:
            return False

    def puede_mezclar(self, ruta):
        """¿Se puede hacer la mezcla tipo DJ hacia `ruta` (la siguiente ya lista)? Solo si el
        bar la prendió en el panel, suena relleno, la siguiente también es relleno (ningún
        pedido esperando), ya está descargada y las dos son del mismo género. Ante cualquier
        duda: no (y la canción cambia normal, como siempre)."""
        try:
            control = (self.snap.control if self.snap else {}) or {}
            if control.get("mezcla") is not True:
                return False
            if self.espejo or self.bloqueado or self.pausado or self.actual is None or not self.relleno:
                return False
            prox = self._proxima(self.snap)
            if prox is None or getattr(prox, "fila", None) is not None:
                return False
            lista = self.desc.ruta(prox.video_id)
            if not lista or not ruta:
                return False
            if os.path.normcase(os.path.abspath(str(lista))) != os.path.normcase(os.path.abspath(str(ruta))):
                return False
            from tv.generos import clasificar

            def genero(i):
                return getattr(i, "genero", "") or clasificar(i.titulo, i.canal)
            ga, gb = genero(self.actual), genero(prox)
            return ga == gb and ga not in ("", "otros")
        except Exception:
            return False

    def _proxima(self, snap):
        """La canción que sonará cuando termine la actual (misma regla que _decidir)."""
        if snap is None:
            return None
        omitir = self._filas_pendientes() | self._hechas
        if self.actual is not None and self.actual.fila is not None:
            omitir = omitir | {self.actual.fila}
        marcada = snap.actual
        if marcada is not None and marcada.fila not in omitir:
            return marcada
        cola = [i for i in snap.cola if i.fila not in omitir]
        if cola:
            return cola[0]
        return self._rellenos[self._indice_listo()] if self._rellenos else None

    async def _anticipar(self, snap=None):
        """Deja la próxima canción (si ya está descargada) lista en el reproductor, para
        que entre sola al terminar la actual: sin pausa y aunque la ventana esté minimizada."""
        if not hasattr(self.ui, "preparar_siguiente") or self.actual is None:
            return
        if self.bloqueado:
            await self.ui.preparar_siguiente(None)
            return
        it = self._proxima(snap if snap is not None else self.snap)
        ruta = self.desc.ruta(it.video_id) if it is not None else None
        if it is not None and ruta and str(ruta).startswith("http") and hasattr(self.desc, "guardar_luego"):
            # la que sigue todavía es solo un enlace de internet: se guarda primero en el TV
            # (antes que las demás) para que al terminar la actual entre sin esperar
            self.desc.guardar_luego(it.video_id, urgente=True)
        try:
            await self.ui.preparar_siguiente(ruta)
        except Exception as ex:
            print(f"⚠️ No se pudo dejar lista la siguiente: {ex}")

    # ----------------------------------------------------------- publicación
    def _estado_txt(self):
        if self.actual is None:
            return "esperando"
        if self.pausado:
            return "pausado"
        return "relleno" if self.relleno else "reproduciendo"

    async def _publicar(self, snap):
        omitir = self._hechas | ({self.actual.fila} if self.actual and self.actual.fila else set())
        cola = [i for i in snap.cola if i.fila not in omitir]
        actual = self.actual.titulo if self.actual else ""
        sig = cola[0].titulo if cola else ""
        vid = self.actual.video_id if self.actual else ""
        clave = (self._estado_txt(), actual, sig, self._ack, vid)
        ahora = self.ahora()
        if clave == self._pub and ahora - self._t_pub < LATIDO:
            return
        # para los televisores espejo: qué video suena, cuál sigue y en qué parte va
        prox = cola[0] if cola else (self._rellenos[0] if self._rellenos else None)
        video = {"id": vid, "canal": self.actual.canal if self.actual else "",
                 "siguiente": getattr(prox, "video_id", "") or "",
                 "pos": round(float(getattr(self.ui, "pos", 0) or 0), 2)}
        r = await asyncio.to_thread(
            self.backend.publicar, clave[0], actual, sig, self._ack, self.instancia, self.equipo,
            video
        )
        if isinstance(r, dict) and r.get("activo") is False:
            await self._quedar_inactivo(r.get("equipo", ""))
            return
        if isinstance(r, dict) and r.get("rol") == "espejo":
            await self._ser_espejo(r.get("equipo", ""))  # otro tomó la cola: este lo sigue
            return
        self._pub, self._t_pub = clave, ahora

    # ---------------------------------------------- un solo reproductor por bar
    async def _reclamar(self, forzar=False):
        try:
            r = await asyncio.to_thread(self.backend.reclamar, self.instancia, self.equipo, forzar,
                                        self.info)
        except Exception as ex:
            print(f"ℹ️ No se pudo revisar si suena en otro equipo: {ex}")
            return True
        if isinstance(r, dict) and r.get("activo") is False:
            await self._quedar_inactivo(r.get("equipo", ""))
            return False
        if isinstance(r, dict) and r.get("rol") == "espejo":
            await self._ser_espejo(r.get("equipo", ""))
        elif isinstance(r, dict) and r.get("rol") == "principal" and self.espejo:
            await self._dejar_espejo()
        return True

    # ------------------------------------- varios televisores: el espejo
    async def _ser_espejo(self, principal=""):
        """Este televisor sigue al principal: no maneja la cola ni los comandos."""
        if self.espejo:
            return
        print(f"🪞 Este equipo muestra lo mismo que «{principal or 'el principal'}»")
        self.espejo = True
        self._espejo_vid = ""
        self.relleno = False
        self._pub = None
        if hasattr(self.ui, "preparar_siguiente"):
            try:
                await self.ui.preparar_siguiente(None)
            except Exception:
                pass

    async def _dejar_espejo(self):
        """El principal se apagó y este quedó de principal: lo que suena se termina y
        después sigue la cola como siempre."""
        if not self.espejo:
            return
        print("👑 Este equipo quedó de principal: ahora maneja la cola")
        self.espejo = False
        self._espejo_vid = ""
        if self._espejo_tarea is not None and not self._espejo_tarea.done():
            self._espejo_tarea.cancel()
        self._espejo_tarea = None
        if self.actual is not None:
            self.actual.fila = None  # suena como aleatoria: no se marca en la cola
            self.relleno = True
        self._pub = None

    async def _tick_espejo(self):
        """Cada INTERVALO: pregunta qué suena en el principal y lo sigue."""
        r = await asyncio.to_thread(self.backend.reclamar, self.instancia, self.equipo, False,
                                    None)
        t_resp = self.ahora()
        if isinstance(r, dict) and r.get("activo") is False:
            await self._quedar_inactivo(r.get("equipo", ""))
            return
        if isinstance(r, dict) and r.get("volumen") is not None and hasattr(self.ui, "fundido"):
            self.ui.fundido.poner_nivel(int(r["volumen"]))
        if not isinstance(r, dict) or r.get("rol") != "espejo":
            await self._dejar_espejo()
            return
        s = r.get("sigue") or {}
        try:
            snap = await asyncio.to_thread(self.backend.instantanea)
            self.snap = snap
        except Exception:
            snap = self.snap
        vid = s.get("video") or ""
        quieto = s.get("estado") in ("pausado", "esperando", "")
        if not vid:
            if self.actual is not None and not self.pausado:
                await self.ui.pausar()
                self.pausado = True
        elif vid != self._espejo_vid:
            await self._espejo_poner(s, t_resp)
        else:
            if quieto and not self.pausado:
                await self.ui.pausar()
                self.pausado = True
            elif not quieto and self.pausado:
                await self.ui.reanudar()
                self.pausado = False
            if not quieto and hasattr(self.ui, "ir_a"):
                destino = float(s.get("pos") or 0) + (self.ahora() - t_resp)
                if abs(float(getattr(self.ui, "pos", 0) or 0) - destino) > ESPEJO_DESFASE_SEG:
                    await self.ui.ir_a(destino)  # se corrió: se empareja con el principal
        sig = s.get("siguiente") or ""
        if sig and sig != vid and not self.desc.ruta(sig) and sig not in self._en_curso:
            self._lanzar_descarga(sig)  # así cambia de canción casi al mismo tiempo
        if snap is not None:
            await self._ui_lista(snap)

    async def _espejo_poner(self, s, t_resp):
        vid = s["video"]
        item = C.Item(fila=None, titulo=s.get("titulo") or "", canal=s.get("canal") or "",
                      video_id=vid)
        ruta = self.desc.ruta(vid)
        if not ruta:
            if self._espejo_tarea is None or self._espejo_tarea.done():
                self._espejo_tarea = asyncio.ensure_future(self._descargar(vid, item))
            if not self._espejo_tarea.done():
                return  # se está bajando: la próxima revisión la pone
            try:
                ruta = self._espejo_tarea.result()
            except Exception as ex:
                print(f"⚠️ Espejo: no se pudo bajar «{item.titulo}»: {ex}")
                self._espejo_tarea = None
                return
            self._espejo_tarea = None
        self._espejo_vid = vid
        self.actual = item
        self.relleno = False
        self.token += 1
        await self.ui.reproducir(ruta, item, self.token)
        self.pausado = False
        print(f"🪞 ▶️ {item.titulo}")
        destino = float(s.get("pos") or 0) + (self.ahora() - t_resp)
        if destino > ESPEJO_DESFASE_SEG and hasattr(self.ui, "ir_a"):
            await asyncio.sleep(0.8)  # que el video alcance a abrir antes de adelantarlo
            await self.ui.ir_a(destino + 0.8)
        if s.get("estado") == "pausado":
            await self.ui.pausar()
            self.pausado = True

    async def _quedar_inactivo(self, equipo):
        """Otro equipo tomó el control del bar: este deja de sonar y lo avisa."""
        if self.inactivo:
            return
        self.inactivo, self.otro_equipo = True, equipo or "otro equipo"
        print(f"⏸️ El bar se está usando en «{self.otro_equipo}»: este reproductor se detiene")
        if self.actual is not None:
            try:
                await self.ui.pausar()
            except Exception:
                pass
            self.pausado = True
        if hasattr(self.ui, "mostrar_otro_equipo"):
            await self.ui.mostrar_otro_equipo(self.otro_equipo)

    async def usar_aqui(self):
        """Botón "Usar aquí": este equipo toma el control (el otro se detiene solo)."""
        if not await self._reclamar(forzar=True):
            return
        self.inactivo, self.otro_equipo = False, ""
        self._pub = None  # publica de una vez que suena aquí
        print("▶️ Este equipo tomó el control del bar")
        if hasattr(self.ui, "ocultar_otro_equipo"):
            await self.ui.ocultar_otro_equipo()
        if self.actual is not None and self.pausado:
            try:
                await self.ui.reanudar()
            except Exception:
                pass
            self.pausado = False

    async def _ui_lista(self, snap):
        omitir = self._hechas | ({self.actual.fila} if self.actual and self.actual.fila else set())
        await self.ui.mostrar(
            actual=self.actual,
            cola=[i for i in snap.cola if i.fila not in omitir],
            relleno=self.relleno,
            pausado=self.pausado,
            error=self.error or self.alerta,
        )

    async def _ui_estado(self, texto=""):
        if hasattr(self.ui, "estado"):
            await self.ui.estado(texto or self.error)
