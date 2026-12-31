"""
Pantalla del reproductor PlayBar GO (Flet de escritorio).

Se abre con:  python reproductor.py   (o INICIAR_REPRODUCTOR.bat en Windows)

Muestra el video, "En reproducción", "Sigue" y la playlist. El admin puede
controlarlo desde la app (pausar, avanzar, retroceder) y también desde aquí
con los botones o el teclado:  Espacio = pausa  ·  → = siguiente  ·  ← = anterior
· F = pantalla completa.
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import flet as ft
import flet_video as ftv

from reproductor import actualizador, diagnostico
from reproductor.version import REVISAR_CADA_HORAS, VERSION
from reproductor.descargas import Descargador
from reproductor.fundido import Fundido
from reproductor.tema_app import TemaApp
from reproductor.motor import BackendApi, Motor
from reproductor.version import API_POR_DEFECTO, APIS_VIEJAS
from services.api_cliente import ApiCliente

if getattr(sys, "frozen", False):  # instalado como .exe
    RAIZ = Path(sys.executable).resolve().parent
    ASSETS = Path(getattr(sys, "_MEIPASS", RAIZ)) / "assets"
else:
    RAIZ = Path(__file__).resolve().parent.parent
    ASSETS = RAIZ / "assets"
CARPETA = Path(os.environ.get("PLAYBAR_HOME", Path.home() / "PlayBarGo"))

if getattr(sys, "frozen", False):
    # Certificados para conexiones seguras (API de PlayBar GO, YouTube) dentro del .exe.
    _cert = Path(getattr(sys, "_MEIPASS", RAIZ)) / "certifi" / "cacert.pem"
    if _cert.is_file():
        os.environ.setdefault("REQUESTS_CA_BUNDLE", str(_cert))
        os.environ.setdefault("SSL_CERT_FILE", str(_cert))
CONFIG = CARPETA / "reproductor_config.json"


def _abrir_carpeta(e=None):
    try:
        CARPETA.mkdir(parents=True, exist_ok=True)
        os.startfile(str(CARPETA))  # solo Windows
    except Exception as ex:
        print("No se pudo abrir la carpeta:", ex)

PUESTOS = 3  # lugares fijos en la lista del video: el que suena, el siguiente y uno libre


def _misma(a, b):
    if not a or not b:
        return False
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


FONDO = "#020617"
PANEL = "#0b1220"
CYAN = "#00D4FF"
VIOLETA = "#B44CFF"


def _leer_config():
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if str(cfg.get("api") or "").rstrip("/") in APIS_VIEJAS:
        cfg["api"] = API_POR_DEFECTO  # dirección nueva de la API (con respaldo)
        try:
            _guardar_config(cfg)
        except Exception:
            pass
    return cfg


def _guardar_config(cfg):
    CARPETA.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def _segundos(d):
    """Convierte lo que manda el video (Duration, dict o milisegundos) a segundos."""
    if d is None:
        return 0.0
    if isinstance(d, (int, float)):
        return float(d) / 1000.0
    if isinstance(d, str):
        try:
            return float(d) / 1000.0
        except ValueError:
            return 0.0
    if isinstance(d, dict):
        g = d.get
    else:
        def g(k, v=0):
            return getattr(d, k, v)
    return ((g("days", 0) or 0) * 86400 + (g("hours", 0) or 0) * 3600
            + (g("minutes", 0) or 0) * 60 + (g("seconds", 0) or 0)
            + (g("milliseconds", 0) or 0) / 1000.0 + (g("microseconds", 0) or 0) / 1e6)


def _mmss(s):
    s = max(0, int(s))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _miniatura(video_id):
    return f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"


class Pantalla:
    """Interfaz que usa el Motor (reproducir, pausar, mostrar...)."""

    def __init__(self, page: ft.Page):
        self.page = page
        self.motor = None
        self.token = 0
        self._firma = None

        self.video = ftv.Video(
            expand=True,
            playlist=[],
            autoplay=True,
            controls=None,
            fill_color="#000000",
            playlist_mode=ftv.PlaylistMode.LOOP,
            # Es una rockola: minimizada o detrás de otra ventana debe seguir sonando.
            pause_upon_entering_background_mode=False,
            resume_upon_entering_foreground_mode=False,
            # saltos exactos (no al cuadro clave más cercano): la mezcla los usa para que
            # las dos canciones queden en el mismo punto (ver fundido.py)
            configuration=ftv.VideoConfiguration(mpv_properties={"hr-seek": "yes"}),
            on_complete=self._on_complete,
            on_track_change=self._on_pista,
            on_error=self._on_error,
            on_position_change=self._on_posicion,
            on_duration_change=self._on_duracion,
        )
        # Puestos fijos del reproductor (ver _poner_en_puesto): la lista del video se
        # arma una sola vez y después solo se SALTA entre puestos, porque cambiar la
        # lista necesita que Windows redibuje la ventana (y minimizada no redibuja).
        self.puestos = [CARPETA / "en_cola" / f"puesto{i}.mp4" for i in range(PUESTOS)]
        self.fuente = [None] * PUESTOS      # qué canción (ruta del caché) hay en cada puesto
        self.anticipada = [False] * PUESTOS  # True = es la próxima de verdad (no un sobrante)
        self.cur = 0
        self._lista_armada = False
        self._salto = None                  # puesto al que saltamos nosotros
        self._salto_t = 0.0
        self._girando = False               # la ruleta está moviendo la lista
        self._entro_sola = None             # (puesto, ruta) si la siguiente entró sola
        self._lock_puestos = asyncio.Lock()
        # Mezcla: un segundo video escondido detrás del principal hace sonar la siguiente
        # canción los últimos segundos de la que termina (ver fundido.py).
        self.video_mezcla = ftv.Video(
            expand=True, playlist=[], autoplay=False, controls=None, fill_color="#000000",
            volume=0, pause_upon_entering_background_mode=False,
            resume_upon_entering_foreground_mode=False,
            # solo el sonido (no decodifica la imagen): mucho más liviano, sirve en TV sencillos
            configuration=ftv.VideoConfiguration(mpv_properties={"vid": "no"}),
        ) if True else None
        self.fundido = Fundido(self.video, mezcla=self.video_mezcla, siguiente=self._ruta_siguiente,
                               saltar=self.ir_a, pos_mezcla=self._pos_mezcla,
                               volumen_de=self._volumen_de, pos_principal=self._pos_principal,
                               informar=self._informar, permitir=self._permitir_mezcla,
                               ritmo_de=self._ritmo_de, activa=self._mezcla_activa)
        self._volumenes = {}  # video_id -> volumen parejo (lo mide el servidor)
        self._ritmos = {}     # video_id -> {"bpm", "fin"} (o None: no medido) para la mezcla
        self.tema = TemaApp(FONDO)  # tema de temporada (Navidad, Halloween...)
        self.dur = 0.0
        self.pos = 0.0
        self._ult_seg = -1
        self._terminado_token = -1
        self._t_inicio = self._t_real = time.time()
        self.completa = False
        self._arrastrando = False
        self.tiempo = None
        self.capa_plan = self.aviso_plan = None
        self._ult_mouse = time.time()   # al abrir se ve la barra unos segundos
        self._mouse_dentro = False
        self.barra = ft.Slider(
            value=0, min=0, max=1, expand=True, active_color=CYAN,
            inactive_color="#334155", thumb_color="white",
            on_change_start=self._barra_inicio, on_change=self._barra_mueve,
            on_change_end=self._barra_suelta,
        )
        self.t_pos = ft.Text("0:00", size=14, color="white", weight=ft.FontWeight.BOLD)
        self.t_dur = ft.Text("0:00", size=14, color="#94A3B8")
        self.zona_controles = None
        self.logo_lista = None
        self.chip = ft.Text("Iniciando…", size=20, weight=ft.FontWeight.BOLD, color="white",
                            max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)
        self.encabezado = ft.Column(spacing=8)
        self.lista = ft.ReorderableListView(
            expand=True, padding=12, header=self.encabezado,
            show_default_drag_handles=True, on_reorder=self._on_reorder,
        )
        self._cola_vista = []
        self.cabecera = None
        self.btn_pausa = ft.IconButton(
            icon=ft.Icons.PAUSE_CIRCLE, icon_size=44, icon_color=CYAN,
            on_click=self._click_pausa,
        )

    # ------------------------------------------------------------ eventos
    async def _on_complete(self, e):
        # Con la lista de 3 puestos en bucle, el fin de una canción SIEMPRE llega como
        # cambio de puesto (_on_pista). Este aviso a veces llega TARDE, de la canción
        # anterior, y cortaba la nueva a los 2 s: ya no se usa para pasar de canción.
        print(f"ℹ️ aviso de fin ignorado (pos {self.pos:.0f}/{self.dur:.0f} s)")

    async def _on_pista(self, e):
        """El reproductor cambió de puesto: porque saltamos nosotros, o porque terminó la
        canción y entró sola la del puesto siguiente (funciona aunque esté minimizado)."""
        try:
            idx = int(str(e.data).strip())
        except Exception:
            return
        if self._salto is not None and idx == self._salto:
            self._salto = None
            self.cur = idx
            return
        if self._salto is not None and time.time() - self._salto_t < 6:
            # Aviso tardío del cambio de puesto ANTERIOR (cuando terminó la otra canción) que
            # llega después de saltar a la pedida: no es que la pedida terminó. Antes la
            # saltaba en el mismo segundo y quedaba marcada "sonando" sin sonar.
            print(f"ℹ️ cambio de puesto tardío ignorado ({idx}): se está saltando al {self._salto}")
            return
        self._salto = None
        if idx == self.cur or not self._lista_armada:
            return
        self.cur = idx
        if self.anticipada[idx] and self.fuente[idx]:
            self._entro_sola = (idx, self.fuente[idx])  # ya suena la correcta, sin pausa
        else:
            self._entro_sola = None
            try:
                await self.video.pause()  # era un sobrante: silencio hasta que el motor decida
            except Exception:
                pass
        nueva = self.fuente[idx] if self.anticipada[idx] else None
        self.anticipada[idx] = False
        self._reiniciar_tiempo(nueva)
        await self._terminar_una_vez()

    async def _terminar_una_vez(self):
        """Pasa a la siguiente solo una vez por canción (evento o vigilante)."""
        if self.motor and self._terminado_token != self.token:
            self._terminado_token = self.token
            await self.motor.al_terminar(self.token)

    async def vigilar_final(self):
        """Respaldo: si el video quedó quieto en el final 3 s, pasa a la siguiente.
        Antes de cortar le pregunta al reproductor la posición y duración REALES (los
        avisos de posición de la canción anterior llegan tarde y engañaban)."""
        quieto = 0
        ultimo = -1.0
        while True:
            await asyncio.sleep(1)
            try:
                if (not self.motor or self.motor.pausado or self.dur <= 0
                        or time.time() - self._t_real < 8):
                    quieto, ultimo = 0, self.pos
                    continue
                cerca_del_final = self.dur - 1.0 <= self.pos <= self.dur + 2
                quieto = quieto + 1 if abs(self.pos - ultimo) < 0.2 else 0
                ultimo = self.pos
                if cerca_del_final and quieto >= 3:
                    quieto = 0
                    token = self.token
                    try:
                        pos = _segundos(await self.video.get_current_position())
                        dur = _segundos(await self.video.get_duration())
                    except Exception:
                        continue
                    if token == self.token and dur > 0 and pos >= dur - 1.5:
                        print(f"⏭️ Fin detectado por el vigilante ({pos:.0f}/{dur:.0f} s)")
                        await self._terminar_una_vez()
            except Exception as ex:
                print("⚠️ vigilante:", ex)

    async def _on_duracion(self, e):
        dur = _segundos(e.data)
        if dur <= 0:
            return
        self.dur = dur
        self.t_dur.value = _mmss(self.dur)
        try:
            self.t_dur.update()
        except Exception:
            pass

    async def _on_posicion(self, e):
        pos = _segundos(e.data)
        # Aviso tardío de la canción anterior: una canción que empezó hace 1 s no puede
        # ir en el minuto 4. Se descarta (si no, parecía terminada y se saltaba).
        if pos > (time.time() - self._t_inicio) + 4:
            return
        self.pos = pos
        if int(pos) == self._ult_seg:  # actualiza la pantalla 1 vez por segundo
            return
        self._ult_seg = int(pos)
        self.fundido.posicion(pos, self.dur, bool(self.motor and self.motor.pausado),
                              actual=self.fuente[self.cur] if self._lista_armada else None)
        if self.dur <= 0:
            try:
                self.dur = _segundos(await self.video.get_duration())
                self.t_dur.value = _mmss(self.dur)
            except Exception:
                pass
        self.t_pos.value = _mmss(pos)
        if not self._arrastrando:
            self.barra.value = min(1.0, pos / self.dur) if self.dur > 0 else 0
        try:
            self.t_pos.update()
            self.t_dur.update()
            self.barra.update()
        except Exception:
            pass

    # ------------------------------------------- un solo reproductor por bar
    async def mostrar_otro_equipo(self, equipo):
        """El bar quedó sonando en otro equipo: este se detiene y ofrece "Usar aquí"."""
        try:
            self.t_otro.value = f"Ahora está sonando en «{equipo}»."
            self.capa_otro.visible = True
            self.page.update()
        except Exception:
            pass

    async def ocultar_otro_equipo(self):
        try:
            self.capa_otro.visible = False
            self.page.update()
        except Exception:
            pass

    def _usar_aqui(self, e=None):
        if getattr(self, "motor", None) is not None:
            self.page.run_task(self.motor.usar_aqui)

    # ------------------------------------------- prueba gratis / plan del bar
    def _abrir_pago(self, e=None):
        if self._url_pago:
            import webbrowser
            webbrowser.open(self._url_pago)

    async def mostrar_plan(self, info, sonando=False):
        """Lo llama el motor: bloquea con la capa de pago o muestra un aviso pequeño."""
        info = info or {}
        self._url_pago = info.get("url_pago") or self._url_pago
        permitido = info.get("permitido", True)
        titulo, msg = info.get("titulo", ""), info.get("mensaje", "")
        try:
            if not permitido and not sonando:
                self.t_plan_titulo.value = "🔒 " + (titulo or "Plan no activo")
                self.t_plan_msg.value = msg
                self.capa_plan.visible = True
                self.aviso_plan.visible = False
            else:
                self.capa_plan.visible = False
                if not permitido:  # termina la canción que ya sonaba y se detiene
                    self.t_aviso_plan.value = f"🔒 {titulo}: esta es la última canción. Toca para pagar."
                    self.aviso_plan.bgcolor = "#7f1d1d"
                    self.aviso_plan.visible = True
                elif info.get("aviso"):
                    self.t_aviso_plan.value = f"⏳ {titulo}: {msg} Toca para ver los planes."
                    self.aviso_plan.bgcolor = "#713f12"
                    self.aviso_plan.visible = True
                else:
                    self.aviso_plan.visible = False
            self.page.update()
        except Exception as ex:
            print("⚠️ aviso del plan:", ex)

    # ------------------------------- barra de tiempo: se muestra con el mouse
    OCULTAR_BARRA_SEG = 3

    def _mostrar_barra(self, visible):
        if self.tiempo is None or (self.tiempo.opacity == 1) == visible:
            return
        self.tiempo.opacity = 1 if visible else 0
        try:
            self.tiempo.update()
        except Exception:
            pass

    def _mouse_movido(self, e=None):
        self._ult_mouse = time.time()
        self._mouse_dentro = True
        self._mostrar_barra(True)

    def _mouse_fuera(self, e=None):
        self._mouse_dentro = False
        self._ult_mouse = time.time() - self.OCULTAR_BARRA_SEG + 1  # se va en ~1 s

    async def vigilar_barra(self):
        """Oculta la barra si el mouse lleva 3 s quieto (o se fue), salvo en pausa o
        mientras se arrastra para adelantar."""
        while True:
            await asyncio.sleep(0.5)
            try:
                quieta = time.time() - self._ult_mouse > self.OCULTAR_BARRA_SEG
                pausado = bool(self.motor and self.motor.pausado)
                self._mostrar_barra(not quieta or pausado or self._arrastrando)
            except Exception as ex:
                print("⚠️ barra:", ex)

    # ------------------------------------------- barra de tiempo (adelantar)
    def _barra_inicio(self, e):
        self._arrastrando = True
        self._ult_mouse = time.time()

    def _barra_mueve(self, e):
        if self.dur > 0:
            self.t_pos.value = _mmss(float(self.barra.value or 0) * self.dur)
            try:
                self.t_pos.update()
            except Exception:
                pass

    async def _barra_suelta(self, e):
        try:
            if self.dur > 0 and self.motor and self.motor.actual is not None:
                destino = max(0.0, min(self.dur - 1, float(self.barra.value or 0) * self.dur))
                await self.video.seek(ft.Duration(milliseconds=int(destino * 1000)))
                self.pos = destino
                self._t_inicio = time.time() - destino
                self._ult_seg = -1
        except Exception as ex:
            print("⚠️ No se pudo adelantar:", ex)
        finally:
            self._arrastrando = False

    # ------------------------------------------------- mover canciones
    async def _on_reorder(self, e):
        if self._girando:
            return
        viejo, nuevo = e.old_index, e.new_index
        if viejo is None or nuevo is None or not (0 <= viejo < len(self._cola_vista)):
            return
        nuevo = max(0, min(nuevo, len(self._cola_vista) - 1))
        it = self._cola_vista.pop(viejo)
        self._cola_vista.insert(nuevo, it)
        tarjeta = self.lista.controls.pop(viejo)
        self.lista.controls.insert(nuevo, tarjeta)
        self.lista.update()
        if self.motor:
            await self.motor.reordenar([i.fila for i in self._cola_vista])

    def _ruta_siguiente(self):
        """Archivo de la canción que ya quedó lista para sonar después (o None)."""
        sig = (self.cur + 1) % PUESTOS
        return self.fuente[sig] if self._lista_armada and self.anticipada[sig] else None

    def _permitir_mezcla(self, ruta):
        """La mezcla tipo DJ hacia `ruta`: la decide el motor (panel, relleno, mismo género)."""
        return bool(self.motor is not None and self.motor.puede_mezclar(ruta))

    def _mezcla_activa(self):
        return bool(self.motor is not None and self.motor.mezcla_activa())

    @staticmethod
    def _id_de(ruta):
        """Id de YouTube (11 caracteres) del nombre del archivo: sirve para ID.mp4, ID_720.mp4
        y para direcciones de la nube con parámetros (?...)."""
        try:
            nombre = str(ruta).replace("\\", "/").split("?")[0].rsplit("/", 1)[-1]
        except Exception:
            return None
        return nombre[:11] if len(nombre) >= 11 else None

    def _ritmo_de(self, ruta):
        """Ritmo medido por el servidor ({"bpm", "fin"}) o None. Si todavía no se preguntó, se
        pide en segundo plano (la mezcla se decide unos segundos después: para entonces ya está)."""
        vid = self._id_de(ruta)
        if not vid or self.motor is None:
            return None
        if vid not in self._ritmos:
            self._ritmos[vid] = None
            if len(self._ritmos) > 3000:
                self._ritmos.clear()
            try:
                asyncio.ensure_future(self._pedir_ritmo(vid))
            except RuntimeError:
                pass
        return self._ritmos.get(vid)

    async def _pedir_ritmo(self, vid):
        try:
            api = self.motor.backend.api
            d = await asyncio.to_thread(api.volumen, [vid]) if hasattr(api, "volumen") else {}
            r = (d.get("ritmo") or {}).get(vid)
            if isinstance(r, dict):
                self._ritmos[vid] = r
        except Exception:
            pass

    async def _volumen_de(self, video_id):
        """Volumen parejo de una canción (1 = sin cambio). Se pregunta a la API una vez."""
        if not video_id or self.motor is None:
            return 1.0
        if video_id in self._volumenes:
            return self._volumenes[video_id]
        try:
            api = self.motor.backend.api
            d = await asyncio.to_thread(api.volumen, [video_id]) if hasattr(api, "volumen") else {}
            valor = (d.get("volumen") or {}).get(video_id)
        except Exception:
            valor = None
        if valor is None:
            return 1.0  # todavía no está medida: suena normal (se vuelve a preguntar después)
        if len(self._volumenes) > 3000:
            self._volumenes.clear()
        self._volumenes[video_id] = float(valor)
        return float(valor)

    async def _ajustar_volumen(self, video_id):
        """Pone el volumen parejo de la canción antes de que suene (si la API tarda más de
        2 s, suena normal: nunca se frena la canción por esto)."""
        try:
            self.fundido.poner_ganancia(await asyncio.wait_for(self._volumen_de(video_id), 2.0))
        except Exception:
            pass

    async def _volumen_luego(self, ruta):
        """Pregunta de antemano el volumen parejo de la siguiente (así ya viene ajustada)."""
        try:
            await self._volumen_de(os.path.splitext(os.path.basename(str(ruta)))[0])
        except Exception:
            pass

    def _informar(self, texto):
        """Manda un aviso a los registros del servidor sin frenar nada."""
        async def _ir():
            try:
                api = self.motor.backend.api
                if hasattr(api, "reporte"):
                    await asyncio.to_thread(api.reporte, texto)
            except Exception:
                pass
        if self.motor is not None:
            self.page.run_task(_ir)

    async def _pos_principal(self):
        return _segundos(await self.video.get_current_position())

    async def _pos_mezcla(self):
        return _segundos(await self.video_mezcla.get_current_position())

    def _reiniciar_tiempo(self, ruta=None):
        self.fundido.nueva(ruta)  # la canción nueva: termina la mezcla o entra suave
        self.dur, self.pos, self._ult_seg = 0.0, 0.0, -1
        self._t_inicio = self._t_real = time.time()  # "inicio" se corre al adelantar
        self.t_pos.value, self.t_dur.value, self.barra.value = "0:00", "0:00", 0

    def pantalla_completa(self, valor=None):
        """Modo pantalla completa: el video (con nombre y tiempo), el logo y la playlist."""
        self.completa = (not self.completa) if valor is None else bool(valor)
        self.page.window.title_bar_hidden = self.completa
        self.page.window.full_screen = self.completa
        if self.cabecera is not None:
            self.cabecera.visible = not self.completa
        if self.zona_controles is not None:
            self.zona_controles.visible = not self.completa
        # El logo de PlayBar GO encima de la playlist se queda visible también en pantalla completa.
        self.page.update()

    async def _on_error(self, e):
        print(f"❌ Error del video: {e.data}")
        token = self.token
        # El aviso puede ser del archivo ANTERIOR (llega tarde al cambiar de canción):
        # solo cuenta si 2 s después la canción actual de verdad no está sonando.
        await asyncio.sleep(2)
        if token != self.token or self.pos >= 1.0 or (self.motor and self.motor.pausado):
            print("ℹ️ aviso de error ignorado: la canción actual suena bien")
            return
        if self.motor:
            await self.motor.al_error(token, str(e.data))

    async def _click_pausa(self, e):
        if self.motor:
            await self.motor.ejecutar("reanudar" if self.motor.pausado else "pausar")

    # --------------------------------------------- interfaz que usa el Motor
    async def reproducir(self, ruta, item, token):
        self.token = token
        entro = self._entro_sola
        if not (entro and entro[0] == self.cur and _misma(entro[1], ruta)):
            # (si entró sola por la mezcla, ya viene con su volumen parejo)
            await self._ajustar_volumen(getattr(item, "video_id", ""))
        entro = self._entro_sola
        self._entro_sola = None
        if entro and entro[0] == self.cur and _misma(entro[1], ruta):
            pass  # la siguiente ya entró sola y es la que el motor eligió: no se toca
        elif not self._lista_armada:
            await self._armar_lista(ruta)
        else:
            async with self._lock_puestos:
                destino = None
                for cand in ((self.cur + 1) % PUESTOS, (self.cur + 2) % PUESTOS):
                    try:
                        await asyncio.to_thread(self._poner_en_puesto, cand, ruta)
                        destino = cand
                        break
                    except Exception as ex:  # archivo ocupado: se prueba el otro puesto libre
                        print(f"⚠️ Puesto {cand} ocupado: {ex}")
                if destino is None:
                    raise RuntimeError("No hay puesto libre para la canción")
                self.anticipada[destino] = False
                self._salto = destino
                self._salto_t = time.time()
                self._reiniciar_tiempo(ruta)
                try:
                    await self.video.jump_to(destino)
                except Exception as ex:
                    print(f"⚠️ No se pudo saltar al puesto {destino}: {ex}")
                self.cur = destino
        try:
            await self.video.play()
        except Exception:
            pass
        self.chip.value = item.titulo
        self.page.update()

    async def girar_lista(self, cola, ganador):
        """Ruleta de la suerte en la playlist: las canciones desde el 2.º puesto giran (bajan
        una a una, como una ruleta), se van frenando y la ganadora queda justo debajo de la
        siguiente, resaltada. La siguiente no se mueve. La música no se toca."""
        if len(cola) < 3 or self._girando:
            return
        self._girando = True
        fija, resto = cola[0], [i for i in cola[1:30]]
        filas = {it.fila: self._fila_ruleta(it, "") for it in [fija] + resto}
        cartel = ft.Text("¡RULETA DE LA SUERTE! Girando…", size=15, color="#facc15",
                         weight=ft.FontWeight.BOLD)
        antes = list(self.encabezado.controls)
        banner = asyncio.ensure_future(self.mostrar_ruleta(
            [i.titulo for i in resto], ganador.titulo,
            arriba_fin=f"Después de «{fija.titulo[:34]}» suena:", abajo_fin="¡Tuvo suerte!"))
        try:
            self.encabezado.controls = (antes[:-1] if antes else []) + [cartel]
            orden = resto[:]
            espera = 0.06
            for _ in range(24):  # baja una a una, rápido y se va frenando (unos 4 s)
                orden = orden[-1:] + orden[:-1]
                self.lista.controls = [filas[fija.fila]] + [filas[i.fila] for i in orden]
                self.page.update()
                await asyncio.sleep(espera)
                espera = min(0.42, espera * 1.12)
            final = [ganador] + [i for i in resto if i.fila != ganador.fila]
            filas[ganador.fila] = self._fila_ruleta(ganador, "¡GANÓ LA RULETA! · suena después", resaltar=True)
            self.lista.controls = [filas[fija.fila]] + [filas[i.fila] for i in final]
            cartel.value = f"¡Ganó «{ganador.titulo[:40]}»! ¡Tuvo suerte!"
            self.page.update()
            await asyncio.sleep(6)
        except Exception as ex:
            print(f"ℹ️ Ruleta (lista): {ex}")
        finally:
            self._girando = False
            self._firma = None  # la próxima lectura vuelve a pintar la lista normal
            try:
                await banner
            except Exception:
                pass

    def _fila_ruleta(self, it, etiqueta, resaltar=False):
        t = self._tarjeta(it, etiqueta, quitar=False)
        if resaltar:
            t.border = ft.Border.all(2, "#facc15")
            t.bgcolor = "#2a2410"
        return ft.Container(key=f"f{it.fila}", padding=ft.Padding.only(bottom=8), content=t)

    async def mostrar_ruleta(self, titulos, elegido, arriba_fin="Siguiente canción:",
                             abajo_fin="¡Tuvo suerte!"):
        """Cola "a la suerte" (7 o más esperando): una ruleta corta (unos 6 s) abajo en la
        pantalla gira entre las canciones de la cola y termina en "Siguiente canción: X,
        ¡tuvo suerte!". No oscurece el video ni para la música. Se apaga por bar en el panel."""
        import random
        nombres = [str(t) for t in titulos if t] or [str(elegido)]
        arriba = ft.Text("¡A LA SUERTE!", size=22, weight=ft.FontWeight.BOLD, color=CYAN)
        texto = ft.Text("", size=28, weight=ft.FontWeight.BOLD, color="white",
                        text_align=ft.TextAlign.CENTER, max_lines=1,
                        overflow=ft.TextOverflow.ELLIPSIS)
        abajo = ft.Text("Girando…", size=18, color="#94A3B8")
        dado = ft.Icon(ft.Icons.CASINO, size=46, color=CYAN)
        tarjeta = ft.Container(
            content=ft.Row([
                dado,
                ft.Column([arriba, texto, abajo], spacing=2, tight=True, expand=True,
                          horizontal_alignment=ft.CrossAxisAlignment.CENTER),
            ], spacing=18, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            bgcolor="#E6020617", border_radius=22, padding=ft.Padding.symmetric(vertical=18, horizontal=26),
            width=820, border=ft.Border.all(2, CYAN),
        )
        capa = ft.Container(content=tarjeta, alignment=ft.Alignment.BOTTOM_CENTER,
                            left=0, right=0, bottom=40, opacity=1, animate_opacity=300)
        try:
            self.page.overlay.append(capa)
            self.page.update()
            orden = nombres[:]
            random.shuffle(orden)
            espera = 0.05
            for i in range(20):  # gira rápido y se va frenando (unos 3 s)
                texto.value = orden[i % len(orden)]
                dado.rotate = (i * 0.7) % 6.283
                self.page.update()
                await asyncio.sleep(espera)
                espera = min(0.35, espera * 1.13)
            arriba.value = arriba_fin
            texto.value = str(elegido)
            texto.color = CYAN
            abajo.value = abajo_fin
            abajo.color = "#facc15"
            abajo.weight = ft.FontWeight.BOLD
            dado.icon, dado.color, dado.rotate = ft.Icons.STARS, "#facc15", 0
            self.page.update()
            await asyncio.sleep(3)
            capa.opacity = 0
            self.page.update()
            await asyncio.sleep(0.35)
        except Exception as ex:
            print(f"ℹ️ Ruleta: {ex}")
        finally:
            try:
                self.page.overlay.remove(capa)
                self.page.update()
            except Exception:
                pass

    async def preparar_siguiente(self, ruta):
        """Deja en el puesto siguiente la próxima canción (el motor la conoce de antemano)."""
        self.page.run_task(self._volumen_luego, ruta)
        if not self._lista_armada:
            return
        async with self._lock_puestos:
            sig = (self.cur + 1) % PUESTOS
            if ruta is None:
                self.anticipada[sig] = False
                return
            if self.anticipada[sig] and _misma(self.fuente[sig], ruta):
                return
            try:
                await asyncio.to_thread(self._poner_en_puesto, sig, ruta)
                self.anticipada[sig] = True
            except Exception as ex:
                self.anticipada[sig] = False
                print(f"⚠️ No se pudo dejar lista la siguiente: {ex}")

    async def _armar_lista(self, ruta):
        """Primera canción: arma la lista fija de puestos (una sola vez)."""
        for i in range(PUESTOS):
            await asyncio.to_thread(self._poner_en_puesto, i, ruta)
        self.anticipada = [False] * PUESTOS
        self.cur = 0
        self._reiniciar_tiempo(ruta)
        self.video.playlist = [ftv.VideoMedia(resource=str(p)) for p in self.puestos]
        self.video.update()
        self._lista_armada = True

    def _poner_en_puesto(self, i, ruta):
        """Pone la canción `ruta` en el puesto i (enlace al archivo del caché: instantáneo
        y sin ocupar espacio; si no se puede, copia)."""
        destino = self.puestos[i]
        if _misma(self.fuente[i], ruta) and destino.exists():
            return
        destino.parent.mkdir(parents=True, exist_ok=True)
        tmp = destino.with_name(destino.stem + ".tmp")
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        try:
            os.link(ruta, tmp)
        except Exception:
            import shutil
            shutil.copyfile(ruta, tmp)
        os.replace(tmp, destino)
        self.fuente[i] = str(ruta)

    async def pausar(self):
        self.fundido.normal()  # en pausa no sigue la mezcla
        await self.video.pause()

    async def reanudar(self):
        self.fundido.normal()
        await self.video.play()

    async def ir_a(self, segundos):
        """Televisor espejo: salta a la parte donde va el principal."""
        seg = max(0.0, float(segundos or 0))
        if self.dur > 0:
            seg = min(seg, max(0.0, self.dur - 1))
        try:
            await self.video.seek(ft.Duration(milliseconds=int(seg * 1000)))
            self.pos = seg
            self._t_inicio = time.time() - seg
            self._ult_seg = -1
        except Exception as ex:
            print("⚠️ No se pudo adelantar al punto del principal:", ex)

    async def estado(self, texto):
        if texto:
            self.chip.value = texto
            self.page.update()

    async def mostrar(self, actual, cola, relleno, pausado, error):
        if self._girando:
            self._firma = None
            return
        firma = (
            actual.video_id if actual else None, relleno, pausado, error,
            tuple((i.fila, i.video_id) for i in cola),
        )
        if firma == self._firma:
            return
        self._firma = firma

        self.btn_pausa.icon = ft.Icons.PLAY_CIRCLE if pausado else ft.Icons.PAUSE_CIRCLE
        self.chip.value = (
            ("⏸ " if pausado else "") + actual.titulo if actual
            else (error or "Esperando canciones…")
        )

        filas = []  # parte fija de arriba (error, lo que suena, título)
        if error:
            filas.append(ft.Container(
                padding=10, border_radius=10, bgcolor="#7f1d1d",
                content=ft.Text(error if error.startswith("💾") else
                                f"⚠️ {error[:120]}\nLa música sigue sonando; los pedidos nuevos "
                                "llegan solos cuando vuelva la conexión.",
                                size=12, color="white"),
            ))
        if actual:
            filas.append(self._tarjeta(
                actual, "RELLENO · del historial" if relleno else "EN REPRODUCCIÓN",
                resaltada=True,
            ))
        if cola:
            filas.append(ft.Text(f"SIGUE ({len(cola)}) · arrastra ☰ para cambiar el orden",
                                 size=12, color="#94A3B8", weight=ft.FontWeight.BOLD))
        elif actual:
            filas.append(ft.Text("No hay más canciones en cola", size=12, color="#94A3B8"))
        self.encabezado.controls = filas
        self._cola_vista = list(cola[:40])
        self.lista.controls = [
            ft.Container(key=f"f{it.fila}", padding=ft.Padding.only(bottom=8),
                         content=self._tarjeta(it, "", quitar=True))
            for it in self._cola_vista
        ]
        self.page.update()

    # ------------------------------------------------------------- piezas
    def _tarjeta(self, item, etiqueta, resaltada=False, quitar=False):
        info = [
            ft.Text(item.titulo, size=14, weight=ft.FontWeight.BOLD, color="white",
                    max_lines=2, overflow=ft.TextOverflow.ELLIPSIS),
            ft.Text(item.canal, size=11, color="#94A3B8", max_lines=1,
                    overflow=ft.TextOverflow.ELLIPSIS),
        ]
        if etiqueta:
            info.insert(0, ft.Text(etiqueta, size=11, weight=ft.FontWeight.BOLD,
                                   color=CYAN if "REPRO" in etiqueta else VIOLETA))
        fila = [
            ft.Image(src=_miniatura(item.video_id), width=96, height=54,
                     fit=ft.BoxFit.COVER, border_radius=8),
            ft.Column(info, spacing=2, expand=True),
        ]
        if quitar:
            async def _quitar(e, fila_hoja=item.fila):
                if self.motor:
                    await asyncio.to_thread(self.motor.backend.marcar, fila_hoja, "Eliminado")

            fila.append(ft.IconButton(icon=ft.Icons.DELETE_OUTLINE, icon_color="#94A3B8",
                                      icon_size=20, on_click=_quitar, tooltip="Quitar de la cola"))
        return ft.Container(
            padding=8, border_radius=12,
            bgcolor="#12203a" if resaltada else PANEL,
            border=ft.Border.all(1, CYAN) if resaltada else None,
            content=ft.Row(fila, vertical_alignment=ft.CrossAxisAlignment.CENTER),
        )

    # ------------------------------------------------ ventana "Ver tabla"
    async def ver_tabla(self, dias=1):
        """Muestra los pedidos del bar (lo que antes se veía en la hoja de Google)."""
        if not self.motor:
            return
        api = self.motor.backend.api
        filtros = [("Hoy", 1), ("7 días", 7), ("30 días", 30), ("Todo", 0)]
        info = ft.Text("Cargando…", color="#94A3B8", size=13)
        tabla = ft.DataTable(
            columns=[ft.DataColumn(label=ft.Text(t, weight=ft.FontWeight.BOLD, color="white"))
                     for t in ("Fecha y hora", "Usuario", "Canción", "Estado", "Estado2", "Orden")],
            rows=[], heading_row_color="#0b1220", data_row_min_height=34, data_row_max_height=48,
            column_spacing=18, horizontal_lines=ft.BorderSide(1, "#1e293b"),
        )
        datos = {"filas": [], "dias": dias}
        botones = ft.Row(spacing=6)

        def pintar_botones():
            botones.controls = [
                ft.Container(
                    padding=ft.Padding.symmetric(horizontal=14, vertical=6), border_radius=14,
                    bgcolor=CYAN if d == datos["dias"] else "#1e293b",
                    content=ft.Text(t, color="#020617" if d == datos["dias"] else "white", size=13),
                    on_click=lambda e, d=d: self.page.run_task(cargar, d),
                ) for t, d in filtros
            ]

        async def cargar(d):
            datos["dias"] = d
            pintar_botones()
            info.value = "Cargando…"
            self.page.update()
            try:
                r = await asyncio.to_thread(api.tabla, d, 2000)
            except Exception as ex:
                info.value = f"No se pudo cargar: {ex}"
                self.page.update()
                return
            from services.exportar import fecha_local
            datos["filas"] = r.get("filas", [])
            tabla.rows = [
                ft.DataRow(cells=[
                    ft.DataCell(content=ft.Text(fecha_local(f.get("ts")), size=12, color="#cbd5e1")),
                    ft.DataCell(content=ft.Text(f.get("usuario", ""), size=12, color="#cbd5e1")),
                    ft.DataCell(content=ft.Text(f.get("titulo", ""), size=12, color="white",
                                                max_lines=1, overflow=ft.TextOverflow.ELLIPSIS,
                                                width=420)),
                    ft.DataCell(content=ft.Text(f.get("estado", ""), size=12, color="#94A3B8")),
                    ft.DataCell(content=ft.Text(f.get("estado2", ""), size=12,
                                                color=CYAN if f.get("estado2") == "En reproduccion"
                                                else "#94A3B8")),
                    ft.DataCell(content=ft.Text("" if f.get("orden") is None else
                                                str(int(f["orden"])), size=12, color="#64748b")),
                ]) for f in datos["filas"]
            ]
            info.value = (f"{len(datos['filas'])} pedidos en este filtro · "
                          f"{r.get('total', 0)} en total")
            self.page.update()

        async def exportar_excel(e):
            from services import exportar
            try:
                carpeta = Path.home() / "Documents" / "PlayBarGo"
                carpeta.mkdir(parents=True, exist_ok=True)
                nombre = carpeta / f"pedidos_{self.motor.backend.cliente}_{time.strftime('%Y%m%d_%H%M')}.xlsx"
                filas = datos["filas"]
                if datos["dias"] != 0:  # el Excel lleva todo el filtro elegido completo
                    filas = (await asyncio.to_thread(api.tabla, datos["dias"], 5000)).get("filas", [])
                nombre.write_bytes(await asyncio.to_thread(exportar.excel_bytes, filas))
                info.value = f"Excel guardado en {nombre}"
                self.page.update()
                try:
                    os.startfile(str(nombre))  # lo abre con Excel (Windows)
                except Exception:
                    pass
            except Exception as ex:
                info.value = f"No se pudo crear el Excel: {ex}"
                self.page.update()

        def cerrar(e):
            dlg.open = False
            self.page.update()

        pintar_botones()
        dlg = ft.AlertDialog(
            modal=False, bgcolor="#0f172a",
            title=ft.Row([ft.Text("📋 Pedidos del bar", color="white", weight=ft.FontWeight.BOLD),
                          ft.Container(expand=True), botones]),
            content=ft.Container(
                width=1100, height=560,
                content=ft.Column([info, ft.Column([tabla], scroll=ft.ScrollMode.AUTO, expand=True)],
                                  expand=True),
            ),
            actions=[ft.OutlinedButton("Exportar a Excel", icon=ft.Icons.DOWNLOAD,
                                       on_click=exportar_excel),
                     ft.FilledButton("Cerrar", on_click=cerrar)],
        )
        self.page.overlay.append(dlg)
        dlg.open = True
        self.page.update()
        await cargar(dias)

    def _crear_cabecera(self, **kw):
        self.cabecera = ft.Container(**kw)
        return self.cabecera

    def construir(self):
        async def _ant(e):
            await self.motor.ejecutar("anterior")

        async def _sig(e):
            await self.motor.ejecutar("siguiente")

        async def _full(e):
            self.pantalla_completa()

        controles = ft.Row(
            [
                ft.IconButton(icon=ft.Icons.SKIP_PREVIOUS, icon_size=36, icon_color="white",
                              on_click=_ant, tooltip="Anterior"),
                self.btn_pausa,
                ft.IconButton(icon=ft.Icons.SKIP_NEXT, icon_size=36, icon_color="white",
                              on_click=_sig, tooltip="Siguiente"),
                ft.IconButton(icon=ft.Icons.FULLSCREEN, icon_size=28, icon_color="#94A3B8",
                              on_click=_full, tooltip="Pantalla completa (F)"),
                ft.IconButton(icon=ft.Icons.TABLE_CHART, icon_size=26, icon_color="#94A3B8",
                              on_click=lambda e: self.page.run_task(self.ver_tabla),
                              tooltip="Ver tabla de pedidos (T)"),
            ],
            alignment=ft.MainAxisAlignment.CENTER,
        )
        # Un solo reproductor por bar: si se abre en otro equipo, este se detiene.
        self.t_otro = ft.Text("", size=18, color="#cbd5e1", text_align=ft.TextAlign.CENTER,
                              width=640)
        self.capa_otro = ft.Container(
            visible=False, left=0, right=0, top=0, bottom=0, bgcolor="#020617F2",
            alignment=ft.Alignment.CENTER,
            content=ft.Column([
                ft.Image(src="/logo.png", height=90, fit=ft.BoxFit.CONTAIN),
                ft.Text("PlayBar GO se está usando en otro equipo", size=30, color="white",
                        weight=ft.FontWeight.BOLD, text_align=ft.TextAlign.CENTER),
                self.t_otro,
                ft.Container(
                    width=340, height=60, border_radius=18,
                    gradient=ft.LinearGradient(colors=[CYAN, VIOLETA]),
                    content=ft.TextButton(
                        content=ft.Text("▶ Usar aquí", color="white", size=20,
                                        weight=ft.FontWeight.BOLD),
                        on_click=self._usar_aqui),
                ),
                ft.Text("Si tocas «Usar aquí», la música pasa a este equipo y el otro se detiene.",
                        color="#64748b", size=14),
            ], horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=18, tight=True),
        )
        # Prueba gratis terminada / plan vencido: capa encima del video con el botón de pago.
        self._url_pago = ""
        self.t_plan_titulo = ft.Text("", size=34, color="white", weight=ft.FontWeight.BOLD,
                                     text_align=ft.TextAlign.CENTER)
        self.t_plan_msg = ft.Text("", size=18, color="#cbd5e1", text_align=ft.TextAlign.CENTER,
                                  width=640)
        self.capa_plan = ft.Container(
            visible=False, left=0, right=0, top=0, bottom=0, bgcolor="#020617EE",
            alignment=ft.Alignment.CENTER,
            content=ft.Column([
                ft.Image(src="/logo.png", height=90, fit=ft.BoxFit.CONTAIN),
                self.t_plan_titulo, self.t_plan_msg,
                ft.Container(
                    width=340, height=60, border_radius=18,
                    gradient=ft.LinearGradient(colors=[CYAN, VIOLETA]),
                    content=ft.TextButton(
                        content=ft.Text("💳 Adquirir plan", color="white", size=20,
                                        weight=ft.FontWeight.BOLD),
                        on_click=self._abrir_pago),
                ),
                ft.Text("Apenas se apruebe el pago, la música vuelve sola.", color="#64748b",
                        size=14),
            ], horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=18, tight=True),
        )
        self.t_aviso_plan = ft.Text("", color="white", size=13)
        self.aviso_plan = ft.Container(
            visible=False, padding=10, margin=ft.Margin.symmetric(horizontal=12, vertical=0),
            border_radius=12, bgcolor="#713f12", on_click=self._abrir_pago,
            content=self.t_aviso_plan,
        )
        # Barra de tiempo ENCIMA del video: aparece al mover el mouse y se oculta sola.
        self.tiempo = ft.Container(
            left=0, right=0, bottom=0,
            padding=ft.Padding.symmetric(horizontal=16, vertical=10), bgcolor="#000000B3",
            opacity=1, animate_opacity=300,
            content=ft.Row([self.t_pos, self.barra, self.t_dur], spacing=12,
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
        )
        video = ft.Stack(
            expand=True,
            controls=[
                ft.Container(content=self.video_mezcla, bgcolor="#000000",
                             left=0, right=0, top=0, bottom=0),
                ft.GestureDetector(
                    expand=True, on_double_tap=lambda e: self.pantalla_completa(),
                    content=ft.Container(content=self.video, expand=True, bgcolor="#000000"),
                ),
                self.tiempo,
                self.capa_plan,
                self.capa_otro,
                self._crear_cabecera(
                    left=0, right=0, top=0, padding=ft.Padding.symmetric(horizontal=16, vertical=10),
                    bgcolor="#000000B3",
                    content=ft.Row(
                        [ft.Image(src="/logo.png", height=40, fit=ft.BoxFit.CONTAIN),
                         ft.Container(content=self.chip, expand=True)],
                        spacing=16, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                ),
            ],
        )
        zona_video = ft.GestureDetector(
            expand=True, content=video, hover_interval=250,
            on_hover=self._mouse_movido, on_enter=self._mouse_movido,
            on_exit=self._mouse_fuera,
        )
        izquierda = ft.Column([zona_video], expand=True, spacing=0)
        self.logo_lista = ft.Container(
            padding=16,
            content=self.tema.logo(ft.Image(src="/logo.png", height=48, fit=ft.BoxFit.CONTAIN)),
        )
        self.zona_controles = ft.Container(padding=8, content=controles, bgcolor=PANEL)
        derecha = ft.Container(
            width=390, bgcolor=FONDO,
            border=ft.Border.only(left=ft.BorderSide(1, "#1e293b")),
            content=self.tema.envolver(ft.Column(
                spacing=0,
                controls=[self.logo_lista, self.tema.mensaje, self.aviso_plan, self.lista,
                          self.zona_controles],
            )),
        )
        self.tema.panel = derecha
        return ft.Row([izquierda, derecha], expand=True, spacing=0)


async def _pantalla_config(page: ft.Page, mensaje=""):
    """Primera vez: código del lugar + llave del bar (las da el super administrador)."""
    page.controls.clear()
    previo = _leer_config()
    campo = ft.TextField(label="Código del lugar (ej. 8523)", width=380, autofocus=True,
                         border_color=CYAN, color="white", value=previo.get("cliente", ""))
    llave = ft.TextField(label="Llave del bar (ej. K7M4-X9P2)", width=380, border_color=CYAN,
                         color="white", password=True, can_reveal_password=True,
                         value=previo.get("llave", ""))
    # Dirección interna del servidor (la API): ya viene puesta y casi nunca se cambia, por
    # eso queda escondida en "Opciones avanzadas".
    servidor = ft.TextField(label="Servidor de PlayBar GO", width=380, border_color="#334155",
                            color="#cbd5e1", value=previo.get("api") or API_POR_DEFECTO,
                            visible=False)

    def avanzadas(e):
        servidor.visible = not servidor.visible
        page.update()

    texto = ft.Text(mensaje, color="#fca5a5", width=380, text_align=ft.TextAlign.CENTER)
    hecho = asyncio.Event()

    async def guardar(e):
        cod, ll, url = campo.value.strip(), llave.value.strip(), servidor.value.strip()
        if not (cod and ll and url):
            texto.value = "Escribe el código, la llave y el servidor."
            page.update()
            return
        texto.value = "Comprobando la llave…"
        texto.color = "#94A3B8"
        page.update()
        try:
            datos = await asyncio.to_thread(ApiCliente(url, ll).config)
        except Exception as ex:
            texto.value = f"No funcionó: {ex}"
            texto.color = "#fca5a5"
            page.update()
            return
        if str(datos.get("codigo")) != cod:
            texto.value = (f"Esa llave es del lugar {datos.get('codigo')} "
                           f"({datos.get('nombre')}), no del {cod}.")
            texto.color = "#fca5a5"
            page.update()
            return
        _guardar_config({**previo, "cliente": cod, "llave": ll, "api": url})
        hecho.set()

    campo.on_submit = lambda e: llave.focus()
    llave.on_submit = guardar
    page.add(ft.Column(
        [ft.Image(src="/logo.png", width=240), ft.Text("Configurar reproductor", size=24,
                                                      color="white", weight=ft.FontWeight.BOLD),
         ft.Text("Pide el código y la llave de tu bar al administrador de PlayBar GO.",
                 color="#94A3B8", size=13),
         campo, llave, ft.FilledButton("Guardar y empezar", on_click=guardar), texto,
         ft.TextButton("Opciones avanzadas", on_click=avanzadas,
                       style=ft.ButtonStyle(color="#64748b")), servidor],
        horizontal_alignment=ft.CrossAxisAlignment.CENTER, alignment=ft.MainAxisAlignment.CENTER,
        expand=True,
    ))
    page.update()
    await hecho.wait()


def _info_equipo(descargas):
    """Modelo/sistema/RAM/espacio del PC: se ve en /super para saber en qué equipo suena el bar."""
    import platform
    d = {"tipo": "pc", "app": VERSION, "modelo": platform.node(),
         "sistema": f"{platform.system()} {platform.release()}"}
    try:
        import ctypes

        class _Mem(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = _Mem()
        m.dwLength = ctypes.sizeof(_Mem)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        d["ram_gb"] = round(m.ullTotalPhys / 1024 ** 3, 1)
    except Exception:
        pass
    try:
        d["libre_gb"] = round(descargas.espacio_libre() / 1024 ** 3, 1)
    except Exception:
        pass
    return d


async def main(page: ft.Page):
    page.title = f"PlayBar GO — Reproductor v{VERSION}"
    page.bgcolor = FONDO
    page.padding = 0
    page.spacing = 0
    page.theme_mode = ft.ThemeMode.DARK

    cfg = _leer_config()
    while not (cfg.get("cliente") and cfg.get("llave") and cfg.get("api")):
        await _pantalla_config(page, "" if not cfg.get("cliente") else
                               "Esta versión ya no usa Google: falta la llave del bar.")
        cfg = _leer_config()
    api = ApiCliente(cfg["api"], cfg["llave"])

    page.controls.clear()
    page.add(ft.Container(expand=True, alignment=ft.Alignment.CENTER,
                          content=ft.Image(src="/logo.png", width=300)))
    page.update()

    # Verificaciones previas (internet, ffmpeg, servidor y llave del bar).
    problemas = await asyncio.to_thread(diagnostico.revisar, api, cfg["cliente"])
    if problemas:
        page.controls.clear()
        page.add(ft.Container(expand=True, alignment=ft.Alignment.CENTER, padding=30,
                              content=ft.Column([
                                  ft.Text("No se pudo iniciar el reproductor", size=24,
                                          color="white", weight=ft.FontWeight.BOLD),
                                  *[ft.Column([ft.Text("• " + m, color="#fca5a5", selectable=True),
                                               ft.Text("  " + sol, color="#94A3B8")], spacing=2)
                                    for m, sol in problemas],
                                  ft.Row([
                                      ft.OutlinedButton("Cambiar código o llave",
                                                        on_click=lambda e: _cambiar_codigo(page)),
                                      ft.FilledButton("Reintentar", on_click=lambda e: _reiniciar(page)),
                                  ], alignment=ft.MainAxisAlignment.CENTER),
                                  ft.Text(f"Versión {VERSION}", color="#64748b", size=11),
                              ], horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=12)))
        page.update()
        return

    pantalla = Pantalla(page)
    descargas = Descargador(
        CARPETA / "cache",
        cookies=os.environ.get("YTDLP_COOKIES", str(CARPETA / "cookies.txt")),
        max_gb=float(cfg.get("cache_gb", 5)),
    )
    from reproductor.nube_cliente import Nube
    descargas.nube = Nube(api.nube)  # canciones en la nube (si la API la tiene activa)
    motor = Motor(BackendApi(api, cfg["cliente"]), descargas, pantalla)
    motor.info = _info_equipo(descargas)
    pantalla.motor = motor
    _aviso["pantalla"] = pantalla

    page.controls.clear()
    page.add(pantalla.construir())
    page.update()

    async def teclas(e: ft.KeyboardEvent):
        k = e.key.lower()
        if k == " ":
            await motor.ejecutar("reanudar" if motor.pausado else "pausar")
        elif k == "arrow right":
            await motor.ejecutar("siguiente")
        elif k == "arrow left":
            await motor.ejecutar("anterior")
        elif k == "c" and e.ctrl and e.shift:  # Ctrl+Shift+C: cambiar código del lugar
            _cambiar_codigo(page)
        elif k == "f" or k == "f11":
            pantalla.pantalla_completa()
        elif k == "t" and not e.ctrl:
            page.run_task(pantalla.ver_tabla)
        elif k == "escape" and pantalla.completa:
            pantalla.pantalla_completa(False)

    page.on_keyboard_event = teclas

    page.run_task(_vigilar_actualizaciones, page)
    page.run_task(pantalla.vigilar_final)
    page.run_task(pantalla.vigilar_barra)
    page.run_task(pantalla.tema.vigilar, api, page)
    print(f"🎬 Reproductor PlayBar GO para el cliente {cfg['cliente']}")
    await motor.correr()


def _cambiar_codigo(page):
    """Olvida la llave y reinicia: vuelve a pedir código y llave del lugar."""
    cfg = _leer_config()
    cfg.pop("llave", None)
    try:
        _guardar_config(cfg)
    except Exception:
        pass
    _reiniciar(page)


async def _cerrar_todo(page):
    """Cierra la ventana y el programa sin dejar la ventana colgada en "Working...".
    La ventana de Flet (flet.exe) es otro proceso, hijo de este: se cierra ella primero.
    No se toca al instalador (también es hijo de este proceso)."""
    try:
        await asyncio.wait_for(page.window.destroy(), 3)
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            import subprocess
            ps = (f"Get-CimInstance Win32_Process -Filter 'ParentProcessId={os.getpid()}' | "
                  "Where-Object { $_.Name -like 'flet*' } | "
                  "ForEach-Object { taskkill /F /T /PID $_.ProcessId | Out-Null }")
            subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                           creationflags=0x08000000, timeout=10,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    os._exit(0)


def _reiniciar(page):
    """Vuelve a abrir el programa (sirve después de corregir el problema)."""
    try:
        os.execv(sys.executable, [sys.executable] + ([] if getattr(sys, "frozen", False) else sys.argv))
    except Exception:
        os._exit(0)


_aviso = {"abierta": None, "pospuesta": {}}  # versión en pantalla / versión -> hora de "Más tarde"
VOLVER_A_AVISAR_SEG = 2 * 3600   # tocaron "Más tarde"
SIN_RESPUESTA_SEG = 120          # nadie tocó el aviso: se esconde solo (la música sigue)...
REAVISAR_SIN_RESPUESTA_SEG = 30 * 60  # ...y vuelve a salir a la media hora
ESPERA_OBLIGATORIA_SEG = 60


async def _vigilar_actualizaciones(page):
    """Revisa al abrir y luego cada REVISAR_CADA_HORAS (el bar lo deja prendido toda la noche)."""
    await asyncio.sleep(8)  # primero que arranque la música
    await asyncio.to_thread(actualizador.limpiar_viejos)
    while True:
        try:
            info = await asyncio.to_thread(actualizador.hay_actualizacion)
            if info:
                v = info["version"]
                pospuesta = _aviso["pospuesta"].get(v, 0)
                if _aviso["abierta"] != v and time.time() - pospuesta > VOLVER_A_AVISAR_SEG:
                    _ventana_actualizacion(page, info)
        except Exception as ex:
            print("ℹ️ Revisión de actualizaciones:", ex)
        await asyncio.sleep(max(0.25, REVISAR_CADA_HORAS) * 3600)


async def _esperar_fin_cancion(page, texto, estado_ui, max_seg=15 * 60):
    """Espera a que termine la canción que suena (o a que toquen "Instalar ahora")."""
    pant = _aviso.get("pantalla")
    motor = getattr(pant, "motor", None)
    if pant is None or motor is None:
        return
    token0 = motor.token
    inicio = time.time()
    while not estado_ui.get("ya") and time.time() - inicio < max_seg:
        if motor.actual is None or motor.pausado or motor.token != token0:
            return  # no suena nada (o ya cambió): se puede instalar sin cortar música
        falta = pant.dur - pant.pos if pant.dur > 0 else 0
        if pant.dur > 0 and falta <= 1.0:
            return
        texto.value = (f"Lista. Se instalará sola al terminar esta canción "
                       f"(faltan {_mmss(max(0, falta))}).")
        page.update()
        await asyncio.sleep(1)


def _mb(n):
    return f"{n / 1048576:.1f} MB"


def _ventana_actualizacion(page, info):
    obligatoria = bool(info.get("obligatoria"))
    version = info.get("version", "")
    _aviso["abierta"] = version
    estado_ui = {"trabajando": False}

    barra = ft.ProgressBar(value=0, color=CYAN, bgcolor="#1e293b", bar_height=8, visible=False)
    texto = ft.Text("", color="#94A3B8", size=12)
    explicacion = ft.Text(
        "Se descarga, se instala sola y el reproductor se vuelve a abrir con el mismo "
        "código y llave. La música se detiene unos segundos.", color="#94A3B8", size=12)
    if obligatoria:
        explicacion.value = (f"Esta actualización es necesaria. Empieza sola en "
                             f"{ESPERA_OBLIGATORIA_SEG} segundos.")

    def luego(e):
        if estado_ui["trabajando"]:
            return
        _aviso["pospuesta"][version] = time.time()
        _aviso["abierta"] = None
        dlg.open = False
        page.update()

    async def actualizar(e=None):
        if estado_ui["trabajando"]:
            return
        estado_ui["trabajando"] = True
        explicacion.value = ("Se descarga mientras sigue la música. Luego se instala sola "
                             "y el reproductor se vuelve a abrir.")
        b_actualizar.disabled = True
        if b_luego:
            b_luego.disabled = True
        if not actualizador.puede_instalar_solo():
            import webbrowser
            webbrowser.open(info.get("pagina") or info["url"])
            texto.value = "Modo desarrollo: se abrió el navegador con la descarga."
            estado_ui["trabajando"] = False
            b_actualizar.disabled = False
            if b_luego:
                b_luego.disabled = False
            page.update()
            return

        barra.visible = True
        barra.value = None  # animada hasta saber el tamaño
        texto.value = "Descargando..."
        texto.color = "#94A3B8"
        page.update()
        avance = {"bajado": 0, "total": int(info.get("tamano") or 0)}

        def progreso(bajado, total):
            avance["bajado"], avance["total"] = bajado, total or avance["total"]

        tarea = asyncio.ensure_future(asyncio.to_thread(actualizador.descargar, info, progreso))
        while not tarea.done():
            if avance["total"]:
                barra.value = min(1.0, avance["bajado"] / avance["total"])
                texto.value = (f"Descargando... {_mb(avance['bajado'])} de {_mb(avance['total'])}"
                               f"  ({int(barra.value * 100)}%)")
            elif avance["bajado"]:
                texto.value = f"Descargando... {_mb(avance['bajado'])}"
            page.update()
            await asyncio.sleep(0.4)
        try:
            ruta = tarea.result()
        except Exception as ex:
            print("❌ Descarga de la actualización:", ex)
            barra.visible = False
            texto.value = f"No se pudo descargar: {ex}. Revisa internet y vuelve a intentar."
            texto.color = "#f87171"
            b_actualizar.content = "Reintentar"
            b_actualizar.disabled = False
            if b_luego:
                b_luego.disabled = False
            estado_ui["trabajando"] = False
            page.update()
            return

        barra.value = 1
        # No se corta la canción que está sonando: se instala cuando termine.
        estado_ui["ya"] = False
        b_ya.visible = True
        b_actualizar.visible = False
        texto.color = "#22d3ee"
        await _esperar_fin_cancion(page, texto, estado_ui)
        b_ya.disabled = True
        texto.value = "Instalando... el reproductor se cerrará y se abrirá solo en unos segundos."
        page.update()
        try:
            await asyncio.to_thread(actualizador.instalar, ruta)
        except Exception as ex:
            print("❌ No se pudo abrir el instalador:", ex)
            texto.value = f"No se pudo abrir el instalador: {ex}"
            texto.color = "#f87171"
            b_actualizar.disabled = False
            estado_ui["trabajando"] = False
            page.update()
            return
        await asyncio.sleep(1.5)
        await _cerrar_todo(page)  # cierra ventana y programa: el instalador lo vuelve a abrir

    async def cuenta_regresiva():
        for faltan in range(ESPERA_OBLIGATORIA_SEG, 0, -1):
            if estado_ui["trabajando"] or not dlg.open:
                return
            explicacion.value = f"Esta actualización es necesaria. Empieza sola en {faltan} s."
            page.update()
            await asyncio.sleep(1)
        await actualizar()

    def instalar_ya(e):
        estado_ui["ya"] = True

    b_actualizar = ft.FilledButton("Actualizar", icon=ft.Icons.SYSTEM_UPDATE_ALT, on_click=actualizar)
    b_ya = ft.FilledButton("Instalar ahora", icon=ft.Icons.SYSTEM_UPDATE_ALT, on_click=instalar_ya,
                           visible=False)
    b_luego = None if obligatoria else ft.TextButton("Más tarde", on_click=luego)
    acciones = [b for b in (b_luego, b_actualizar, b_ya) if b]
    notas = str(info.get("notas", "") or "").strip()
    dlg = ft.AlertDialog(
        modal=True, bgcolor="#111827",
        title=ft.Text("Hay una nueva actualización", color="#22d3ee", weight=ft.FontWeight.BOLD),
        content=ft.Column([
            ft.Text(f"Versión nueva {version} (esta es la {VERSION}).", color="white"),
            ft.Text(notas, color="#cbd5e1", size=13, visible=bool(notas)),
            explicacion, barra, texto,
        ], tight=True, width=420, spacing=10),
        actions=acciones,
    )
    async def esconder_si_nadie_toca():
        await asyncio.sleep(SIN_RESPUESTA_SEG)
        if dlg.open and not estado_ui["trabajando"]:
            # vuelve a salir en REAVISAR_SIN_RESPUESTA_SEG (la revisión es cada 15 min)
            _aviso["pospuesta"][version] = time.time() - VOLVER_A_AVISAR_SEG + REAVISAR_SIN_RESPUESTA_SEG
            _aviso["abierta"] = None
            dlg.open = False
            page.update()

    page.overlay.append(dlg)
    dlg.open = True
    page.update()
    if obligatoria:
        page.run_task(cuenta_regresiva)
    else:
        page.run_task(esconder_si_nadie_toca)


def _cerrar_ventanas_viejas():
    """Si quedó abierta una ventana vieja del reproductor (por ejemplo, después de una
    actualización con una versión anterior), se cierra antes de abrir la nueva. Así nunca
    quedan dos reproductores ni una ventana congelada."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    import subprocess
    yo = os.getpid()
    ps = (
        "Get-Process -Name flet -ErrorAction SilentlyContinue | "
        "Where-Object { $_.MainWindowTitle -like 'PlayBar GO*' } | Stop-Process -Force; "
        f"Get-Process -Name '{Path(sys.executable).stem}' -ErrorAction SilentlyContinue | "
        f"Where-Object {{ $_.Id -ne {yo} }} | Stop-Process -Force"
    )
    try:
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                       creationflags=0x08000000, timeout=15,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as ex:
        print("ℹ️ No se pudieron revisar ventanas viejas:", ex)


class _Registro:
    """Copia todo lo que el programa escribe a PlayBarGo\\registro.txt (con hora), para
    poder revisar qué pasó en un bar. Se renueva solo al pasar de 3 MB."""

    def __init__(self, ruta, original=None):
        self.original = original
        self.f = open(ruta, "a", encoding="utf-8", buffering=1)
        self._nueva = True

    def write(self, texto):
        try:
            if self.original:
                self.original.write(texto)
        except Exception:
            pass
        try:
            for parte in texto.splitlines(True):
                if self._nueva:
                    self.f.write(time.strftime("%Y-%m-%d %H:%M:%S  "))
                self.f.write(parte)
                self._nueva = parte.endswith("\n")
        except Exception:
            pass
        return len(texto)

    def flush(self):
        try:
            self.f.flush()
        except Exception:
            pass


def _activar_registro():
    ruta = CARPETA / "registro.txt"
    try:
        if ruta.exists() and ruta.stat().st_size > 3 * 1024 * 1024:
            os.replace(ruta, CARPETA / "registro_anterior.txt")
        sys.stdout = _Registro(ruta, sys.stdout)
        sys.stderr = _Registro(ruta, sys.stderr)
        print(f"===== PlayBar GO Reproductor v{VERSION} =====")
    except Exception:
        pass


def ejecutar():
    os.chdir(RAIZ)  # para encontrar credenciales.json junto al programa
    CARPETA.mkdir(parents=True, exist_ok=True)
    _activar_registro()
    # yt-dlp al día: usa el más nuevo ya bajado y busca otro en segundo plano
    from reproductor import descargas as _d
    _d.activar_ytdlp_actualizado(CARPETA)
    import threading
    threading.Thread(target=_d.actualizar_ytdlp, args=(CARPETA,), daemon=True).start()
    _cerrar_ventanas_viejas()
    ft.run(main, assets_dir=str(ASSETS))
