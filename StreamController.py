"""Controlador de juegos mediante chat en directo para Twitch y TikTok.

Este módulo conecta los chats en tiempo real de Twitch (vía WebSocket IRC) y
TikTok Live con la ventana de un juego o aplicación en Windows, traduciendo los
mensajes de los espectadores en pulsaciones de teclado, clics de ratón y
movimientos suaves de cámara.

Arquitectura principal:
    - Hilo de interfaz gráfica (CustomTkinter): gestiona la configuración en
      caliente, la captura de teclas/botones y la consola de eventos.
    - Hilo de motor asíncrono (asyncio): ejecuta en paralelo los clientes de
      chat, el monitor de actividad física del streamer y los canales de
      ejecución independientes por comando.
    - Capa nativa Win32 (ctypes + pydirectinput): protege el foco de la propia
      aplicación, distingue entre entradas humanas y sintéticas y envía eventos
      de bajo nivel incluso para botones laterales del ratón (X1/X2).
"""

import asyncio
from collections import deque
import ctypes
from dataclasses import asdict, dataclass, field
import json
import os
import queue
import re
import sys
import threading
import time
from typing import Callable
import urllib.parse
import urllib.request

import customtkinter as ctk
import pydirectinput
from TikTokLive import TikTokLiveClient
from TikTokLive.events import CommentEvent
import websockets

try:
    from TikTokLive.events import FollowEvent
except ImportError:
    FollowEvent = None

# ---------------------------------------------------------------------------
# Constantes de temporización, límites y comportamiento
# ---------------------------------------------------------------------------

OWN_PID = os.getpid()
USER_COOLDOWN_SECONDS = 1.5
MAX_CHANNEL_SECONDS = 4.0
CHANNEL_SATURATION_COOLDOWN = 1.0
TEST_DELAY_SECONDS = 2.0
MAX_LOG_LINES = 300
STREAMER_MAX_REPEATS = 50

DEFAULT_KEY_HOLD_DURATION = 0.35
DEFAULT_CLICK_HOLD_DURATION = 0.06
DEFAULT_CLICK_GAP_DURATION = 0.06
DEFAULT_MOVE_BASE_DURATION = 0.15
NO_WINDOW_LABEL = "Selecciona una ventana..."

# Teclas de desplazamiento que se mantienen pulsadas de forma continua cuando
# llegan varias repeticiones seguidas (ej. "w3") en lugar de soltar y pulsar.
CONTINUOUS_HOLD_KEYS = {"w", "a", "s", "d", "up", "down", "left", "right"}

# ---------------------------------------------------------------------------
# Paleta de colores de la interfaz (tema oscuro)
# ---------------------------------------------------------------------------

BG_ROOT = "#0F1117"
BG_SURFACE = "#161B22"
BG_SURFACE_ALT = "#1E2430"
BG_INPUT = "#12161F"
BG_HOVER = "#283142"
BORDER_SUBTLE = "#262E3D"
BORDER_ACCENT = "#364154"

TEXT_PRIMARY = "#F1F5F9"
TEXT_SECONDARY = "#94A3B8"
TEXT_MUTED = "#64748B"

TWITCH_ACCENT = "#9146FF"
TWITCH_HOVER = "#772CE8"
TWITCH_BADGE_BG = "#25183E"
TWITCH_BADGE_FG = "#C4A7FF"

TIKTOK_ACCENT = "#FE2C55"
TIKTOK_HOVER = "#D91E43"
TIKTOK_BADGE_BG = "#381622"
TIKTOK_BADGE_FG = "#FF859D"

WINDOW_ACCENT = "#3B82F6"
WINDOW_HOVER = "#2563EB"
WINDOW_BADGE_BG = "#162544"
WINDOW_BADGE_FG = "#93C5FD"

SUCCESS_COLOR = "#10B981"
SUCCESS_HOVER = "#059669"
SUCCESS_PILL_BG = "#0B2E26"
SUCCESS_PILL_FG = "#6EE7B7"

WARNING_COLOR = "#D97706"
WARNING_HOVER = "#B45309"
WARNING_PILL_BG = "#33220B"
WARNING_PILL_FG = "#FCD34D"

DANGER_COLOR = "#EF4444"
DANGER_HOVER = "#DC2626"
DANGER_PILL_BG = "#351418"
DANGER_PILL_FG = "#FCA5A5"

NEUTRAL_PILL_BG = "#1E2430"
NEUTRAL_PILL_FG = "#94A3B8"

# Si se ejecuta empaquetado con PyInstaller (sys.frozen), guarda la config
# junto al ejecutable
APP_DIR = os.path.dirname(
    os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)
)
CONFIG_FILE_PATH = os.path.join(APP_DIR, "stream_controller_config.json")

PERMISSION_OPTIONS = [
    "Todo el mundo",
    "Seguidores",
    "Suscriptores",
    "Seguidores (+X min)",
]

LIMIT_MODE_RANK = "Límite por rango"
LIMIT_MODE_FIXED = "Valor fijo"
LIMIT_MODE_OPTIONS = [LIMIT_MODE_RANK, LIMIT_MODE_FIXED]

ACTION_TYPE_KEY = "Tecla"
ACTION_TYPE_MOVE = "Mover Ratón"
ACTION_TYPE_CLICK = "Clic Ratón"
ACTION_TYPE_OPTIONS = [ACTION_TYPE_KEY, ACTION_TYPE_CLICK, ACTION_TYPE_MOVE]

CAPTURE_MODE_BUTTON = "Tecla / Clic Ratón"
CAPTURE_MODE_MOVE = "Mover Ratón"
CAPTURE_MODE_OPTIONS = [CAPTURE_MODE_BUTTON, CAPTURE_MODE_MOVE]

MOVE_DIRECTIONS: dict[str, tuple[int, int]] = {
    "izq": (-1, 0),
    "der": (1, 0),
    "up": (0, -1),
    "down": (0, 1),
}

CLICK_BUTTONS = ["left", "right", "middle", "x1", "x2"]

MOUSE_BUTTON_LABELS: dict[str, str] = {
    "left": "LEFT",
    "right": "RIGHT",
    "middle": "MIDDLE",
    "x1": "X1 (LATERAL 1)",
    "x2": "X2 (LATERAL 2)",
}

# Equivalencias entre los nombres de tecla de Tkinter (keysym) y los códigos
# que espera pydirectinput para enviar pulsaciones DirectInput.
TK_KEYSYM_TO_PYDIRECTINPUT: dict[str, str] = {
    "return": "enter",
    "kp_enter": "enter",
    "escape": "esc",
    "backspace": "backspace",
    "tab": "tab",
    "space": "space",
    "shift_l": "shift",
    "shift_r": "shift",
    "control_l": "ctrl",
    "control_r": "ctrl",
    "alt_l": "alt",
    "alt_r": "alt",
    "caps_lock": "capslock",
    "num_lock": "numlock",
    "scroll_lock": "scrolllock",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "insert": "insert",
    "delete": "delete",
    "home": "home",
    "end": "end",
    "prior": "pageup",
    "next": "pagedown",
    "comma": ",",
    "period": ".",
    "minus": "-",
    "equal": "=",
    "semicolon": ";",
    "apostrophe": "'",
    "bracketleft": "[",
    "bracketright": "]",
    "backslash": "\\",
    "slash": "/",
    "grave": "`",
}

# Eliminamos el retardo artificial interno de pydirectinput para controlar
# nosotros los tiempos con precisión asíncrona.
pydirectinput.PAUSE = 0

_kernel32 = ctypes.windll.kernel32
_kernel32.GetTickCount.restype = ctypes.c_uint
_last_synthetic_tick: int = 0


# ---------------------------------------------------------------------------
# Estructuras nativas Win32 (ctypes)
# ---------------------------------------------------------------------------


class LASTINPUTINFO(ctypes.Structure):
    """Estructura Win32 para consultar la marca de tiempo del último evento."""

    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("dwTime", ctypes.c_uint),
    ]


class MOUSEINPUT(ctypes.Structure):
    """Representa un evento de ratón para la API SendInput de Windows."""

    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    """Representa un evento de teclado para la API SendInput de Windows."""

    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    """Representa un evento de hardware genérico en la unión INPUT de Win32."""

    _fields_ = [
        ("uMsg", ctypes.c_ulong),
        ("wParamL", ctypes.c_ushort),
        ("wParamH", ctypes.c_ushort),
    ]


class _INPUT_UNION(ctypes.Union):
    """Unión interna requerida por la estructura INPUT de user32.SendInput."""

    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    """Estructura raíz consumida por user32.SendInput."""

    _fields_ = [
        ("type", ctypes.c_ulong),
        ("union", _INPUT_UNION),
    ]


# ---------------------------------------------------------------------------
# Utilidades de entrada física, ratón y detección de actividad humana
# ---------------------------------------------------------------------------


def format_mouse_button_label(button: str) -> str:
    """Devuelve una etiqueta legible para un identificador de botón de ratón."""
    return MOUSE_BUTTON_LABELS.get(button, button.upper())


def send_mouse_xbutton(button: str, is_down: bool) -> None:
    """Envía pulsación o liberación de botones laterales del ratón (X1/X2).

    pydirectinput solo soporta left/middle/right de forma nativa, por lo que
    usamos user32.SendInput directamente con MOUSEEVENTF_XDOWN / XUP.

    Args:
        button: Identificador del botón lateral ("x1" o "x2").
        is_down: True para presionar el botón, False para soltarlo.
    """
    x_data = 0x0001 if button == "x1" else 0x0002
    flags = 0x0080 if is_down else 0x0100
    mi = MOUSEINPUT(dx=0, dy=0, mouseData=x_data, dwFlags=flags, time=0, dwExtraInfo=0)
    inp = INPUT(type=0, union=_INPUT_UNION(mi=mi))
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def mark_synthetic_input() -> None:
    """Registra el tick actual de Windows tras inyectar una entrada del chat."""
    global _last_synthetic_tick
    _last_synthetic_tick = int(_kernel32.GetTickCount())


def get_last_input_tick() -> int:
    """Obtiene el tick (ms) del último evento de teclado/ratón en el sistema."""
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
        return int(lii.dwTime)
    return 0


def tick_diff_ms(newer_tick: int, older_tick: int) -> int:
    """Calcula la diferencia en milisegundos manejando el desbordamiento de 32 bits."""
    return (newer_tick - older_tick) & 0xFFFFFFFF


def translate_tk_key_event(event) -> str | None:
    """Convierte un evento KeyPress de Tkinter al nombre de tecla de pydirectinput.

    Args:
        event: Evento recibido por el binding ``<KeyPress>`` de Tkinter.

    Returns:
        Nombre normalizado compatible con pydirectinput, o None si la tecla no
        está soportada.
    """
    keysym = str(getattr(event, "keysym", "") or "").strip()
    if not keysym:
        return None
    lower = keysym.lower()
    if lower in TK_KEYSYM_TO_PYDIRECTINPUT:
        return TK_KEYSYM_TO_PYDIRECTINPUT[lower]
    if re.fullmatch(r"f([1-9]|1[0-2])", lower):
        return lower
    if len(lower) == 1 and lower.isalnum():
        return lower
    char = str(getattr(event, "char", "") or "")
    if len(char) == 1 and 32 < ord(char) < 127:
        return char.lower()
    return None


class PhysicalInputArbiter:
    """Árbitro con conteo de referencias para teclas y botones pulsados.

    Evita conflictos si dos comandos distintos apuntan a la misma tecla física y
    garantiza que ninguna tecla quede "pegada" al pausar, perder el foco o
    detener el motor.
    """

    def __init__(self) -> None:
        self._key_refs: dict[str, int] = {}
        self._mouse_refs: dict[str, int] = {}

    def key_down(self, key: str) -> None:
        """Presiona una tecla física solo si no estaba ya mantenida."""
        count = self._key_refs.get(key, 0) + 1
        self._key_refs[key] = count
        if count == 1:
            mark_synthetic_input()
            pydirectinput.keyDown(key)
            mark_synthetic_input()

    def key_up(self, key: str) -> None:
        """Libera una tecla física cuando su contador de referencias llega a cero."""
        count = self._key_refs.get(key, 0)
        if count <= 1:
            self._key_refs.pop(key, None)
            if count == 1:
                mark_synthetic_input()
                pydirectinput.keyUp(key)
                mark_synthetic_input()
        else:
            self._key_refs[key] = count - 1

    def mouse_down(self, button: str) -> None:
        """Presiona un botón del ratón solo si no estaba ya mantenido."""
        count = self._mouse_refs.get(button, 0) + 1
        self._mouse_refs[button] = count
        if count == 1:
            mark_synthetic_input()
            if button in ("x1", "x2"):
                send_mouse_xbutton(button, True)
            else:
                pydirectinput.mouseDown(button=button)
            mark_synthetic_input()

    def mouse_up(self, button: str) -> None:
        """Libera un botón del ratón cuando su contador de referencias llega a cero."""
        count = self._mouse_refs.get(button, 0)
        if count <= 1:
            self._mouse_refs.pop(button, None)
            if count == 1:
                mark_synthetic_input()
                if button in ("x1", "x2"):
                    send_mouse_xbutton(button, False)
                else:
                    pydirectinput.mouseUp(button=button)
                mark_synthetic_input()
        else:
            self._mouse_refs[button] = count - 1

    def release_all(self) -> None:
        """Suelta de emergencia todas las teclas y botones activos."""
        for key in list(self._key_refs.keys()):
            try:
                mark_synthetic_input()
                pydirectinput.keyUp(key)
                mark_synthetic_input()
            except Exception:
                pass
        self._key_refs.clear()

        for button in list(self._mouse_refs.keys()):
            try:
                mark_synthetic_input()
                if button in ("x1", "x2"):
                    send_mouse_xbutton(button, False)
                else:
                    pydirectinput.mouseUp(button=button)
                mark_synthetic_input()
            except Exception:
                pass
        self._mouse_refs.clear()


# ---------------------------------------------------------------------------
# Modelos de datos y colas de ejecución por canal
# ---------------------------------------------------------------------------


@dataclass
class CommandMapping:
    """Define la relación entre un comando del chat y su acción física."""

    name: str
    action_type: str
    target: str
    duration: float = DEFAULT_KEY_HOLD_DURATION
    limit_mode: str = LIMIT_MODE_RANK
    fixed_limit: int = 3


def get_default_mappings() -> list[CommandMapping]:
    """Devuelve la configuración inicial de controles estándar (WASD, cámara y clics)."""
    return [
        CommandMapping("w", ACTION_TYPE_KEY, "w", DEFAULT_KEY_HOLD_DURATION, LIMIT_MODE_RANK, 3),
        CommandMapping("a", ACTION_TYPE_KEY, "a", DEFAULT_KEY_HOLD_DURATION, LIMIT_MODE_RANK, 3),
        CommandMapping("s", ACTION_TYPE_KEY, "s", DEFAULT_KEY_HOLD_DURATION, LIMIT_MODE_RANK, 3),
        CommandMapping("d", ACTION_TYPE_KEY, "d", DEFAULT_KEY_HOLD_DURATION, LIMIT_MODE_RANK, 3),
        CommandMapping("salto", ACTION_TYPE_KEY, "space", DEFAULT_KEY_HOLD_DURATION, LIMIT_MODE_RANK, 3),
        CommandMapping("e", ACTION_TYPE_KEY, "e", DEFAULT_KEY_HOLD_DURATION, LIMIT_MODE_RANK, 3),
        CommandMapping("r", ACTION_TYPE_KEY, "r", DEFAULT_KEY_HOLD_DURATION, LIMIT_MODE_RANK, 3),
        CommandMapping("izq", ACTION_TYPE_MOVE, "izq", DEFAULT_MOVE_BASE_DURATION, LIMIT_MODE_RANK, 3),
        CommandMapping("der", ACTION_TYPE_MOVE, "der", DEFAULT_MOVE_BASE_DURATION, LIMIT_MODE_RANK, 3),
        CommandMapping("up", ACTION_TYPE_MOVE, "up", DEFAULT_MOVE_BASE_DURATION, LIMIT_MODE_RANK, 3),
        CommandMapping("down", ACTION_TYPE_MOVE, "down", DEFAULT_MOVE_BASE_DURATION, LIMIT_MODE_RANK, 3),
        CommandMapping("m1", ACTION_TYPE_CLICK, "left", DEFAULT_CLICK_HOLD_DURATION, LIMIT_MODE_RANK, 3),
        CommandMapping("m2", ACTION_TYPE_CLICK, "right", DEFAULT_CLICK_HOLD_DURATION, LIMIT_MODE_RANK, 3),
    ]


@dataclass
class CommandBatch:
    """Lote de repeticiones pendientes enviado por un usuario en una plataforma."""

    platform: str
    user: str
    remaining_units: int


class CommandChannel:
    """Cola asíncrona independiente para un comando concreto.

    Aísla cada acción para que el spam en una tecla (por ejemplo, muchos ``w``)
    no bloquee otras acciones simultáneas como saltar o disparar, aplicando un
    tope de tiempo acumulado (``MAX_CHANNEL_SECONDS``) y una pausa de enfriamiento
    si el canal se satura.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self.items: deque[CommandBatch] = deque()
        self.active_remaining_seconds: float = 0.0
        self.locked_until: float = 0.0
        self.event = asyncio.Event()
        self.task: asyncio.Task | None = None

    def clear(self) -> None:
        """Vacía las acciones pendientes y restablece el estado del canal."""
        self.items.clear()
        self.active_remaining_seconds = 0.0
        self.locked_until = 0.0
        self.event.clear()

    def buffered_seconds(self, unit_duration: float) -> float:
        """Calcula los segundos totales de ejecución actualmente en cola."""
        queued_units = sum(item.remaining_units for item in self.items)
        return self.active_remaining_seconds + (queued_units * unit_duration)

    def enqueue(
        self,
        platform: str,
        user: str,
        requested_count: int,
        unit_duration: float,
    ) -> tuple[int, bool, float]:
        """Intenta encolar repeticiones respetando el límite de tiempo del canal.

        Args:
            platform: Plataforma de origen ("twitch", "tiktok" o "prueba").
            user: Nombre del usuario que envió el comando.
            requested_count: Número de repeticiones solicitadas.
            unit_duration: Duración en segundos de una sola repetición.

        Returns:
            Tupla ``(aceptadas, canal_saturado, segundos_bloqueo)``.
        """
        now = time.monotonic()
        if now < self.locked_until:
            return 0, True, max(0.0, self.locked_until - now)

        safe_unit = max(0.02, unit_duration)
        current_buf = self.buffered_seconds(safe_unit)
        available_seconds = max(0.0, MAX_CHANNEL_SECONDS - current_buf)
        max_addable = int((available_seconds + 1e-6) // safe_unit)

        if max_addable <= 0:
            self.locked_until = now + CHANNEL_SATURATION_COOLDOWN
            return 0, True, CHANNEL_SATURATION_COOLDOWN

        accepted = min(requested_count, max_addable)
        if accepted > 0:
            self.items.append(CommandBatch(platform=platform, user=user, remaining_units=accepted))
            self.event.set()

        new_buf = current_buf + (accepted * safe_unit)
        remaining_after = MAX_CHANNEL_SECONDS - new_buf
        saturated = (accepted < requested_count) or (remaining_after < (safe_unit - 1e-6))

        if saturated:
            self.locked_until = now + CHANNEL_SATURATION_COOLDOWN
            return accepted, True, CHANNEL_SATURATION_COOLDOWN

        return accepted, False, 0.0


@dataclass
class RuntimeSettings:
    """Estado de configuración compartida entre la interfaz y el motor."""

    twitch_channel: str = ""
    twitch_enabled: bool = True
    tiktok_user: str = ""
    tiktok_enabled: bool = True
    allow_background: bool = False
    yield_to_streamer: bool = False
    yield_seconds: float = 4.0
    mouse_distance: int = 80
    mouse_speed: float = 1.0
    twitch_permission: str = "Todo el mundo"
    twitch_min_minutes: float = 10.0
    twitch_oauth_token: str = ""
    twitch_allow_mods: bool = True
    twitch_exclusive_user: str = ""
    twitch_limit_everyone: int = 3
    twitch_limit_followers: int = 5
    twitch_limit_subs: int = 10
    twitch_limit_mods: int = 15
    tiktok_permission: str = "Todo el mundo"
    tiktok_min_minutes: float = 10.0
    tiktok_allow_mods: bool = True
    tiktok_exclusive_user: str = ""
    tiktok_limit_everyone: int = 3
    tiktok_limit_followers: int = 5
    tiktok_limit_subs: int = 10
    tiktok_limit_mods: int = 15
    mappings: dict[str, CommandMapping] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.mappings:
            self.mappings = {m.name: m for m in get_default_mappings()}


def load_saved_settings() -> RuntimeSettings:
    """Carga la configuración desde disco o devuelve los valores por defecto."""
    settings = RuntimeSettings()
    if not os.path.exists(CONFIG_FILE_PATH):
        return settings
    try:
        with open(CONFIG_FILE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return settings

        bool_fields = [
            "twitch_enabled",
            "tiktok_enabled",
            "allow_background",
            "yield_to_streamer",
            "twitch_allow_mods",
            "tiktok_allow_mods",
        ]
        for key in bool_fields:
            if key in data:
                setattr(settings, key, bool(data[key]))

        str_fields = [
            "twitch_channel",
            "tiktok_user",
            "twitch_permission",
            "twitch_oauth_token",
            "twitch_exclusive_user",
            "tiktok_permission",
            "tiktok_exclusive_user",
        ]
        for key in str_fields:
            if key in data and isinstance(data[key], str):
                setattr(settings, key, data[key])

        float_fields = [
            "yield_seconds",
            "mouse_speed",
            "twitch_min_minutes",
            "tiktok_min_minutes",
        ]
        for key in float_fields:
            if key in data:
                try:
                    setattr(settings, key, float(data[key]))
                except (TypeError, ValueError):
                    pass

        int_fields = [
            "mouse_distance",
            "twitch_limit_everyone",
            "twitch_limit_followers",
            "twitch_limit_subs",
            "twitch_limit_mods",
            "tiktok_limit_everyone",
            "tiktok_limit_followers",
            "tiktok_limit_subs",
            "tiktok_limit_mods",
        ]
        for key in int_fields:
            if key in data:
                try:
                    setattr(settings, key, max(1, int(data[key])))
                except (TypeError, ValueError):
                    pass

        raw_mappings = data.get("mappings")
        if isinstance(raw_mappings, list) and raw_mappings:
            loaded_map: dict[str, CommandMapping] = {}
            for item in raw_mappings:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name", "")).strip().lower()
                action_type = str(item.get("action_type", ACTION_TYPE_KEY))
                target = str(item.get("target", "")).strip().lower()
                if not name or not target or action_type not in ACTION_TYPE_OPTIONS:
                    continue
                if action_type == ACTION_TYPE_KEY:
                    duration = DEFAULT_KEY_HOLD_DURATION
                elif action_type == ACTION_TYPE_MOVE:
                    duration = DEFAULT_MOVE_BASE_DURATION
                else:
                    duration = DEFAULT_CLICK_HOLD_DURATION
                limit_mode = str(item.get("limit_mode", LIMIT_MODE_RANK))
                if limit_mode not in LIMIT_MODE_OPTIONS:
                    limit_mode = LIMIT_MODE_RANK
                try:
                    fixed_limit = max(1, min(100, int(item.get("fixed_limit", 3))))
                except (TypeError, ValueError):
                    fixed_limit = 3
                loaded_map[name] = CommandMapping(
                    name=name,
                    action_type=action_type,
                    target=target,
                    duration=duration,
                    limit_mode=limit_mode,
                    fixed_limit=fixed_limit,
                )
            if loaded_map:
                settings.mappings = loaded_map
    except Exception:
        pass
    return settings


def save_settings_to_disk(settings: RuntimeSettings) -> tuple[bool, str]:
    """Serializa la configuración actual en ``stream_controller_config.json``."""
    payload = {
        "twitch_channel": settings.twitch_channel,
        "twitch_enabled": settings.twitch_enabled,
        "tiktok_user": settings.tiktok_user,
        "tiktok_enabled": settings.tiktok_enabled,
        "allow_background": settings.allow_background,
        "yield_to_streamer": settings.yield_to_streamer,
        "yield_seconds": settings.yield_seconds,
        "mouse_distance": settings.mouse_distance,
        "mouse_speed": settings.mouse_speed,
        "twitch_permission": settings.twitch_permission,
        "twitch_min_minutes": settings.twitch_min_minutes,
        "twitch_oauth_token": settings.twitch_oauth_token,
        "twitch_allow_mods": settings.twitch_allow_mods,
        "twitch_exclusive_user": settings.twitch_exclusive_user,
        "twitch_limit_everyone": settings.twitch_limit_everyone,
        "twitch_limit_followers": settings.twitch_limit_followers,
        "twitch_limit_subs": settings.twitch_limit_subs,
        "twitch_limit_mods": settings.twitch_limit_mods,
        "tiktok_permission": settings.tiktok_permission,
        "tiktok_min_minutes": settings.tiktok_min_minutes,
        "tiktok_allow_mods": settings.tiktok_allow_mods,
        "tiktok_exclusive_user": settings.tiktok_exclusive_user,
        "tiktok_limit_everyone": settings.tiktok_limit_everyone,
        "tiktok_limit_followers": settings.tiktok_limit_followers,
        "tiktok_limit_subs": settings.tiktok_limit_subs,
        "tiktok_limit_mods": settings.tiktok_limit_mods,
        "mappings": [asdict(m) for m in settings.mappings.values()],
    }
    try:
        with open(CONFIG_FILE_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        return True, CONFIG_FILE_PATH
    except Exception as exc:
        return False, str(exc)


# ---------------------------------------------------------------------------
# Gestión y protección de ventanas en Windows (Win32 API)
# ---------------------------------------------------------------------------


def is_own_process_window(hwnd: int) -> bool:
    """Comprueba si un handle de ventana pertenece a este mismo proceso."""
    if not hwnd:
        return False
    pid = ctypes.c_ulong(0)
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value) == OWN_PID


def get_open_windows(exclude_hwnds: set[int] | None = None) -> dict[str, int]:
    """Enumera las ventanas visibles del escritorio excluyendo las de esta app."""
    user32 = ctypes.windll.user32
    excluded = exclude_hwnds or set()
    windows: dict[str, int] = {}
    ignored = {
        "program manager",
        "settings",
        "configuración",
        "microsoft text input application",
        "windows input experience",
    }
    enum_windows_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def callback(hwnd, _lparam):
        hwnd_int = int(hwnd)
        if hwnd_int in excluded or is_own_process_window(hwnd_int):
            return True
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip()
                if title and title.lower() not in ignored:
                    label = title
                    if label in windows:
                        label = f"{title} ({hwnd_int})"
                    windows[label] = hwnd_int
        return True

    user32.EnumWindows(enum_windows_proc(callback), 0)
    return dict(sorted(windows.items(), key=lambda item: item[0].lower()))


def find_hwnd_by_title(title: str, exclude_hwnds: set[int] | None = None) -> int:
    """Busca el HWND actual de una ventana a partir de su título guardado."""
    clean_target = re.sub(r"\s+\(\d+\)$", "", title).strip().lower()
    if not clean_target:
        return 0
    windows = get_open_windows(exclude_hwnds=exclude_hwnds)
    for label, hwnd in windows.items():
        clean_label = re.sub(r"\s+\(\d+\)$", "", label).strip().lower()
        if clean_label == clean_target:
            return hwnd
    for label, hwnd in windows.items():
        if clean_target in label.lower():
            return hwnd
    return 0


def get_foreground_root_hwnd() -> int:
    """Devuelve el HWND raíz (GA_ROOT = 2) de la ventana actualmente activa."""
    user32 = ctypes.windll.user32
    fg_hwnd = user32.GetForegroundWindow()
    if not fg_hwnd:
        return 0
    return int(user32.GetAncestor(fg_hwnd, 2) or fg_hwnd)


def is_hwnd_focused(target_hwnd: int) -> bool:
    """Verifica si la ventana objetivo (o una hija suya) tiene el foco activo."""
    if not target_hwnd or is_own_process_window(target_hwnd):
        return False
    user32 = ctypes.windll.user32
    fg_hwnd = user32.GetForegroundWindow()
    if not fg_hwnd or is_own_process_window(int(fg_hwnd)):
        return False
    if int(fg_hwnd) == target_hwnd:
        return True
    root_hwnd = int(user32.GetAncestor(fg_hwnd, 2) or 0)
    if is_own_process_window(root_hwnd):
        return False
    return root_hwnd == target_hwnd


def is_target_uipi_blocked(target_hwnd: int) -> bool:
    """Detecta si el proceso objetivo corre elevado (Administrador) frente a esta app.

    Windows bloquea mediante UIPI el envío de teclas desde procesos estándar
    hacia ventanas con privilegios de Administrador (error 5: Access Denied).
    """
    user32 = ctypes.windll.user32
    pid = ctypes.c_ulong(0)
    user32.GetWindowThreadProcessId(target_hwnd, ctypes.byref(pid))
    if not pid.value:
        return False
    handle = _kernel32.OpenProcess(0x0400, False, pid.value)
    if handle:
        _kernel32.CloseHandle(handle)
        return False
    return _kernel32.GetLastError() == 5


def bring_hwnd_to_foreground(target_hwnd: int) -> bool:
    """Trae una ventana externa al frente adjuntando temporalmente los hilos de entrada."""
    user32 = ctypes.windll.user32
    if not user32.IsWindow(target_hwnd) or is_own_process_window(target_hwnd):
        return False
    if user32.IsIconic(target_hwnd):
        user32.ShowWindow(target_hwnd, 9)  # SW_RESTORE
    if is_hwnd_focused(target_hwnd):
        return True

    curr_thread = _kernel32.GetCurrentThreadId()
    fg_hwnd = user32.GetForegroundWindow()
    fg_thread = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
    target_thread = user32.GetWindowThreadProcessId(target_hwnd, None)

    attached_fg = False
    attached_target = False
    if fg_thread and fg_thread != curr_thread:
        attached_fg = bool(user32.AttachThreadInput(curr_thread, fg_thread, True))
    if target_thread and target_thread != curr_thread:
        attached_target = bool(user32.AttachThreadInput(curr_thread, target_thread, True))

    try:
        mark_synthetic_input()
        user32.keybd_event(0, 0, 0, 0)
        mark_synthetic_input()
        user32.BringWindowToTop(target_hwnd)
        user32.SetForegroundWindow(target_hwnd)
        user32.SetFocus(target_hwnd)
    finally:
        if attached_target:
            user32.AttachThreadInput(curr_thread, target_thread, False)
        if attached_fg:
            user32.AttachThreadInput(curr_thread, fg_thread, False)

    return is_hwnd_focused(target_hwnd)


# ---------------------------------------------------------------------------
# Ejecución asíncrona de acciones y parser de comandos
# ---------------------------------------------------------------------------


async def sleep_interruptible(
    total_duration: float,
    should_abort: Callable[[], bool],
    on_tick: Callable[[float], None] | None = None,
) -> bool:
    """Espera ``total_duration`` segundos comprobando cada 20 ms si debe abortarse."""
    end_time = time.monotonic() + total_duration
    while True:
        remaining = end_time - time.monotonic()
        if remaining <= 0:
            if on_tick:
                on_tick(0.0)
            return True
        if on_tick:
            on_tick(remaining)
        if should_abort():
            return False
        await asyncio.sleep(min(0.02, remaining))


async def move_mouse_smooth(
    dx: int,
    dy: int,
    speed: float = 1.0,
    should_abort: Callable[[], bool] | None = None,
    on_tick: Callable[[float], None] | None = None,
) -> bool:
    """Desplaza el ratón de forma relativa interpolando en varios pasos suaves.

    Esto evita giros bruscos de cámara en juegos 3D en primera/tercera persona
    donde los motores ignoran saltos instantáneos demasiado grandes.
    """
    safe_speed = max(0.1, min(5.0, speed))
    duration = DEFAULT_MOVE_BASE_DURATION / safe_speed
    steps = max(4, min(20, int(duration / 0.012)))
    delay = duration / steps
    prev_x = 0
    prev_y = 0
    for i in range(1, steps + 1):
        if should_abort and should_abort():
            return False
        if on_tick:
            on_tick(max(0.0, duration * (steps - i + 1) / steps))
        curr_x = round(dx * i / steps)
        curr_y = round(dy * i / steps)
        step_x = curr_x - prev_x
        step_y = curr_y - prev_y
        prev_x = curr_x
        prev_y = curr_y
        if step_x != 0 or step_y != 0:
            mark_synthetic_input()
            pydirectinput.moveRel(step_x, step_y, relative=True)
            mark_synthetic_input()
        await asyncio.sleep(delay)
    if on_tick:
        on_tick(0.0)
    return True


def parse_command(raw_text: str, mappings: dict[str, CommandMapping]) -> tuple[str, int] | None:
    """Interpreta un mensaje de chat buscando un comando mapeado y un multiplicador opcional.

    Ejemplos válidos: ``"w"`` -> ``("w", 1)``, ``"salto 3"`` o ``"w5"`` -> ``("w", 5)``.
    Se ordenan las claves de mayor a menor longitud para evitar colisiones entre
    prefijos (por ejemplo, distinguir ``"up"`` de ``"u"``).
    """
    clean = raw_text.strip().lower()
    if not clean:
        return None
    if clean in mappings:
        return clean, 1
    for cmd_name in sorted(mappings.keys(), key=len, reverse=True):
        if clean.startswith(cmd_name):
            suffix = clean[len(cmd_name):].strip()
            if suffix.isdigit():
                count = int(suffix)
                if count >= 1:
                    return cmd_name, count
    return None


# ---------------------------------------------------------------------------
# Clientes y evaluación de permisos: Twitch y TikTok Live
# ---------------------------------------------------------------------------


class TwitchFollowerResolver:
    """Consulta y cachea el estado y antigüedad de seguimiento en Twitch.

    Utiliza la API oficial Helix cuando el streamer proporciona un token OAuth
    y recurre automáticamente al endpoint público de DecAPI como respaldo.
    """

    def __init__(self, channel: str):
        self.channel = channel.strip().lower().lstrip("#")
        self.cache: dict[str, tuple[bool, float, float]] = {}
        self._helix_client_id: str | None = None
        self._broadcaster_id: str | None = None
        self._last_token: str = ""

    def _parse_decapi_minutes(self, text: str) -> tuple[bool, float]:
        """Convierte la respuesta textual de DecAPI en minutos totales siguiendo."""
        lower = text.lower().strip()
        if not lower or "not following" in lower or "error" in lower or "no user" in lower:
            return False, 0.0

        unit_weights = {
            "year": 525600.0,
            "month": 43200.0,
            "week": 10080.0,
            "day": 1440.0,
            "hour": 60.0,
            "minute": 1.0,
            "second": 1.0 / 60.0,
        }
        total_minutes = 0.0
        matches = re.findall(r"(\d+)\s*(year|month|week|day|hour|minute|second)s?", lower)
        for amount_str, unit in matches:
            total_minutes += int(amount_str) * unit_weights[unit]
        return True, total_minutes

    def _query_sync(self, username: str, user_id: str, oauth_token: str) -> tuple[bool, float]:
        """Realiza la petición HTTP síncrona (ejecutada en hilo secundario)."""
        clean_token = oauth_token.strip().removeprefix("oauth:").removeprefix("Bearer ")
        if clean_token and user_id:
            try:
                if clean_token != self._last_token:
                    self._last_token = clean_token
                    self._helix_client_id = None
                    self._broadcaster_id = None

                if not self._helix_client_id:
                    req_val = urllib.request.Request(
                        "https://id.twitch.tv/oauth2/validate",
                        headers={"Authorization": f"OAuth {clean_token}"},
                    )
                    with urllib.request.urlopen(req_val, timeout=4) as resp:
                        val_data = json.loads(resp.read().decode("utf-8"))
                        self._helix_client_id = val_data.get("client_id")

                if self._helix_client_id and not self._broadcaster_id:
                    url_user = f"https://api.twitch.tv/helix/users?login={urllib.parse.quote(self.channel)}"
                    req_user = urllib.request.Request(
                        url_user,
                        headers={
                            "Authorization": f"Bearer {clean_token}",
                            "Client-Id": self._helix_client_id,
                        },
                    )
                    with urllib.request.urlopen(req_user, timeout=4) as resp:
                        user_data = json.loads(resp.read().decode("utf-8"))
                        items = user_data.get("data", [])
                        if items:
                            self._broadcaster_id = items[0].get("id")

                if self._helix_client_id and self._broadcaster_id:
                    url_fol = (
                        f"https://api.twitch.tv/helix/channels/followers"
                        f"?broadcaster_id={self._broadcaster_id}&user_id={urllib.parse.quote(user_id)}"
                    )
                    req_fol = urllib.request.Request(
                        url_fol,
                        headers={
                            "Authorization": f"Bearer {clean_token}",
                            "Client-Id": self._helix_client_id,
                        },
                    )
                    with urllib.request.urlopen(req_fol, timeout=4) as resp:
                        fol_data = json.loads(resp.read().decode("utf-8"))
                        items = fol_data.get("data", [])
                        if not items:
                            return False, 0.0
                        followed_at = items[0].get("followed_at", "")
                        if followed_at:
                            ts = time.strptime(followed_at[:19], "%Y-%m-%dT%H:%M:%S")
                            followed_epoch = time.mktime(ts) - time.timezone
                            minutes = max(0.0, (time.time() - followed_epoch) / 60.0)
                            return True, minutes
                        return True, 0.0
            except Exception:
                pass

        try:
            url = (
                f"https://decapi.me/twitch/followage/"
                f"{urllib.parse.quote(self.channel)}/{urllib.parse.quote(username)}?precision=7"
            )
            req = urllib.request.Request(url, headers={"User-Agent": "StreamController/1.0"})
            with urllib.request.urlopen(req, timeout=4) as resp:
                body = resp.read().decode("utf-8", errors="ignore")
                return self._parse_decapi_minutes(body)
        except Exception:
            return False, 0.0

    async def get_follow_status(self, username: str, user_id: str, oauth_token: str) -> tuple[bool, float]:
        """Devuelve ``(es_seguidor, minutos_siguiendo)`` usando caché de 5 minutos."""
        key = user_id or username.lower()
        now = time.monotonic()
        cached = self.cache.get(key)
        if cached and (now - cached[2]) < 300.0:
            return cached[0], cached[1]

        is_follower, minutes = await asyncio.to_thread(self._query_sync, username, user_id, oauth_token)
        self.cache[key] = (is_follower, minutes, now)
        return is_follower, minutes


class InputController:
    """Núcleo de control que valida ventanas, cede turnos al streamer y ejecuta colas."""

    def __init__(
        self,
        target_hwnd: int,
        target_title: str,
        protected_hwnds: set[int],
        cooldown: float,
        ui_queue: queue.Queue,
        settings: RuntimeSettings,
    ):
        self.target_hwnd = 0 if is_own_process_window(target_hwnd) else target_hwnd
        self.target_title = target_title.strip()
        self.protected_hwnds = protected_hwnds
        self.cooldown = cooldown
        self.channels: dict[str, CommandChannel] = {}
        self.input_arbiter = PhysicalInputArbiter()
        self.user_timestamps: dict[str, float] = {}
        self.paused = False
        self._f12_was_pressed = False
        self._warned_uipi = False
        self._last_observed_input_tick = get_last_input_tick()
        self._last_human_input_mono = 0.0
        self._human_yield_until = 0.0
        self._yield_notified = False
        self._focus_lock = asyncio.Lock()
        self._focus_cache_mono = 0.0
        self._focus_cache_hwnd = 0
        self._focus_cache_ok = False
        self._last_wait_reason = ""
        self._last_wait_log_mono = 0.0
        self.ui_queue = ui_queue
        self.settings = settings

    def set_target_window(self, hwnd: int, title: str) -> None:
        """Actualiza el handle y título de la ventana objetivo."""
        if is_own_process_window(hwnd):
            self.target_hwnd = 0
            return
        self.target_hwnd = hwnd
        self.target_title = title.strip()
        self._warned_uipi = False
        self._focus_cache_mono = 0.0

    def log(self, message: str) -> None:
        """Envía una línea de registro hacia la cola segura de la interfaz."""
        self.ui_queue.put(("log", message))

    def notify_status(self) -> None:
        """Notifica a la interfaz gráfica el estado actual (ACTIVO / PAUSADO)."""
        status = "PAUSADO" if self.paused else "ACTIVO"
        self.ui_queue.put(("status", status))

    def get_unit_duration(self, mapping: CommandMapping) -> float:
        """Calcula el tiempo base que consume una unidad de ejecución del comando."""
        if mapping.action_type == ACTION_TYPE_KEY:
            return DEFAULT_KEY_HOLD_DURATION
        if mapping.action_type == ACTION_TYPE_CLICK:
            return DEFAULT_CLICK_HOLD_DURATION + DEFAULT_CLICK_GAP_DURATION
        safe_speed = max(0.1, min(5.0, self.settings.mouse_speed))
        return DEFAULT_MOVE_BASE_DURATION / safe_speed

    def sync_channels(self) -> None:
        """Crea o elimina trabajadores de canal según los comandos mapeados activos."""
        active_names = set(self.settings.mappings.keys())
        for removed_name in list(self.channels.keys()):
            if removed_name not in active_names:
                ch = self.channels.pop(removed_name)
                ch.clear()
                if ch.task and not ch.task.done():
                    ch.task.cancel()

        for name in self.settings.mappings:
            ch = self.channels.get(name)
            if ch is None:
                ch = CommandChannel(name)
                self.channels[name] = ch
            if ch.task is None or ch.task.done():
                ch.task = asyncio.create_task(self._channel_worker(ch))

    async def shutdown_channels(self) -> None:
        """Cancela todos los canales activos y libera cualquier tecla retenida."""
        tasks = []
        for ch in self.channels.values():
            ch.clear()
            if ch.task and not ch.task.done():
                ch.task.cancel()
                tasks.append(ch.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.channels.clear()
        self.input_arbiter.release_all()

    def _poll_physical_human_input(self) -> None:
        """Detecta movimiento físico del streamer diferenciándolo de entradas del chat."""
        current_tick = get_last_input_tick()
        if current_tick != self._last_observed_input_tick:
            self._last_observed_input_tick = current_tick
            # Si pasaron más de 150 ms desde nuestra última inyección sintética,
            # el evento proviene del teclado/ratón físico del usuario.
            if tick_diff_ms(current_tick, _last_synthetic_tick) > 150:
                now = time.monotonic()
                self._last_human_input_mono = now
                if self.settings.yield_to_streamer and self.settings.yield_seconds > 0:
                    self._human_yield_until = now + self.settings.yield_seconds
                    if not self._yield_notified:
                        self._yield_notified = True
                        self.log(f"[TURNO] Streamer activo: chat en espera ({self.settings.yield_seconds:.1f}s)")

        if self._yield_notified and time.monotonic() >= self._human_yield_until:
            self._yield_notified = False
            self.log("[TURNO] Control devuelto al chat.")

    def _resolve_valid_hwnd(self) -> int:
        """Valida el HWND actual o intenta recuperarlo por título si el juego reinició."""
        user32 = ctypes.windll.user32
        if self.target_hwnd and not is_own_process_window(self.target_hwnd) and user32.IsWindow(self.target_hwnd):
            return self.target_hwnd
        if self.target_title and self.target_title != NO_WINDOW_LABEL:
            recovered = find_hwnd_by_title(self.target_title, exclude_hwnds=self.protected_hwnds)
            if recovered and not is_own_process_window(recovered):
                self.target_hwnd = recovered
                return recovered
        return 0

    def _is_app_focused(self) -> bool:
        """Indica si alguna ventana de esta propia aplicación tiene el foco."""
        fg_hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        if not fg_hwnd:
            return False
        if is_own_process_window(fg_hwnd):
            return True
        fg_root = get_foreground_root_hwnd()
        return fg_root in self.protected_hwnds or is_own_process_window(fg_root)

    def _is_target_ready_fast(self, hwnd: int) -> bool:
        """Comprobación rápida de foco con micro-caché de 10 ms para los bucles."""
        now = time.monotonic()
        if hwnd == self._focus_cache_hwnd and (now - self._focus_cache_mono) < 0.01:
            return self._focus_cache_ok
        ok = (not self._is_app_focused()) and is_hwnd_focused(hwnd)
        self._focus_cache_hwnd = hwnd
        self._focus_cache_mono = now
        self._focus_cache_ok = ok
        return ok

    def _should_abort_execution(self, hwnd: int) -> bool:
        """Evalúa si una acción en curso debe cortarse inmediatamente."""
        if self.paused:
            return True
        self._poll_physical_human_input()
        if self.settings.yield_to_streamer and time.monotonic() < self._human_yield_until:
            return True
        return not self._is_target_ready_fast(hwnd)

    def _log_wait_throttled(self, reason: str) -> None:
        """Evita inundar la consola cuando múltiples canales esperan por el mismo motivo."""
        now = time.monotonic()
        if reason != self._last_wait_reason or (now - self._last_wait_log_mono) >= 1.5:
            self._last_wait_reason = reason
            self._last_wait_log_mono = now
            self.log(f"  -> En espera: {reason}")

    async def prepare_target_window(self) -> tuple[bool, str, int]:
        """Asegura que la ventana objetivo es válida y está lista para recibir input."""
        async with self._focus_lock:
            self._poll_physical_human_input()
            now = time.monotonic()

            if self.settings.yield_to_streamer and now < self._human_yield_until:
                return False, "Cedido al streamer (actividad física detectada)", 0

            hwnd = self._resolve_valid_hwnd()
            if not hwnd:
                return False, "No hay una ventana válida seleccionada", 0

            if is_target_uipi_blocked(hwnd) and not self._warned_uipi:
                self._warned_uipi = True
                self.log(
                    "[AVISO] La ventana objetivo corre como Administrador. "
                    "Abre esta app como Administrador o Windows bloqueará las teclas."
                )

            if self._is_app_focused():
                return False, "Protegido: la aplicación tiene el foco activo", 0

            if is_hwnd_focused(hwnd):
                self._focus_cache_hwnd = hwnd
                self._focus_cache_mono = now
                self._focus_cache_ok = True
                return True, "", hwnd

            if not self.settings.allow_background:
                return False, "La ventana seleccionada no está en primer plano", 0

            if (now - self._last_human_input_mono) < 3.0:
                return False, "Esperando a que dejes de usar otra ventana", 0

            bring_hwnd_to_foreground(hwnd)
            await asyncio.sleep(0.15)

            if self._is_app_focused():
                return False, "Protegido: la aplicación tiene el foco activo", 0

            if is_hwnd_focused(hwnd):
                self._focus_cache_hwnd = hwnd
                self._focus_cache_mono = time.monotonic()
                self._focus_cache_ok = True
                return True, "", hwnd

            return False, "Windows impidió enfocar la ventana seleccionada", 0

    async def _channel_worker(self, channel: CommandChannel) -> None:
        """Corrutina consumidora dedicada a ejecutar las acciones de un canal."""
        try:
            while True:
                await channel.event.wait()
                held_continuous_key: str | None = None
                try:
                    while channel.items:
                        if self.paused:
                            channel.clear()
                            break

                        mapping = self.settings.mappings.get(channel.name)
                        if not mapping:
                            channel.clear()
                            break

                        batch = channel.items[0]
                        if batch.platform == "twitch" and not self.settings.twitch_enabled:
                            channel.items.popleft()
                            continue
                        if batch.platform == "tiktok" and not self.settings.tiktok_enabled:
                            channel.items.popleft()
                            continue

                        ready, reason, hwnd = await self.prepare_target_window()
                        if not ready:
                            channel.clear()
                            self._log_wait_throttled(reason)
                            break

                        batch.remaining_units -= 1
                        if batch.remaining_units <= 0:
                            channel.items.popleft()

                        unit_dur = self.get_unit_duration(mapping)
                        channel.active_remaining_seconds = unit_dur
                        abort_fn = lambda h=hwnd: self._should_abort_execution(h)
                        tick_fn = lambda rem, ch=channel: setattr(ch, "active_remaining_seconds", rem)

                        try:
                            if mapping.action_type == ACTION_TYPE_KEY:
                                key = mapping.target
                                is_continuous = key in CONTINUOUS_HOLD_KEYS
                                if is_continuous:
                                    if held_continuous_key != key:
                                        if held_continuous_key is not None:
                                            self.input_arbiter.key_up(held_continuous_key)
                                        self.input_arbiter.key_down(key)
                                        held_continuous_key = key
                                    completed = await sleep_interruptible(
                                        DEFAULT_KEY_HOLD_DURATION,
                                        abort_fn,
                                        tick_fn,
                                    )
                                    if not completed or not channel.items:
                                        self.input_arbiter.key_up(key)
                                        held_continuous_key = None
                                else:
                                    if held_continuous_key is not None:
                                        self.input_arbiter.key_up(held_continuous_key)
                                        held_continuous_key = None
                                    self.input_arbiter.key_down(key)
                                    try:
                                        completed = await sleep_interruptible(
                                            DEFAULT_KEY_HOLD_DURATION,
                                            abort_fn,
                                            tick_fn,
                                        )
                                    finally:
                                        self.input_arbiter.key_up(key)
                                    if completed and channel.items and not abort_fn():
                                        await asyncio.sleep(0.04)

                            elif mapping.action_type == ACTION_TYPE_CLICK:
                                if held_continuous_key is not None:
                                    self.input_arbiter.key_up(held_continuous_key)
                                    held_continuous_key = None
                                button = mapping.target if mapping.target in CLICK_BUTTONS else "left"
                                self.input_arbiter.mouse_down(button)
                                try:
                                    completed = await sleep_interruptible(
                                        DEFAULT_CLICK_HOLD_DURATION,
                                        abort_fn,
                                        lambda rem, ch=channel: setattr(
                                            ch, "active_remaining_seconds", rem + DEFAULT_CLICK_GAP_DURATION
                                        ),
                                    )
                                finally:
                                    self.input_arbiter.mouse_up(button)
                                if completed and channel.items and not abort_fn():
                                    await sleep_interruptible(
                                        DEFAULT_CLICK_GAP_DURATION,
                                        abort_fn,
                                        tick_fn,
                                    )

                            elif mapping.action_type == ACTION_TYPE_MOVE:
                                if held_continuous_key is not None:
                                    self.input_arbiter.key_up(held_continuous_key)
                                    held_continuous_key = None
                                dir_x, dir_y = MOVE_DIRECTIONS.get(mapping.target, (0, 0))
                                if dir_x != 0 or dir_y != 0:
                                    base_dist = max(1, self.settings.mouse_distance)
                                    dist_x = dir_x * base_dist
                                    dist_y = dir_y * max(1, round(base_dist * 0.75))
                                    await move_mouse_smooth(
                                        dist_x,
                                        dist_y,
                                        speed=self.settings.mouse_speed,
                                        should_abort=abort_fn,
                                        on_tick=tick_fn,
                                    )
                        finally:
                            channel.active_remaining_seconds = 0.0
                finally:
                    if held_continuous_key is not None:
                        self.input_arbiter.key_up(held_continuous_key)
                        held_continuous_key = None

                if not channel.items:
                    channel.event.clear()
        except asyncio.CancelledError:
            pass

    def toggle_pause(self) -> None:
        """Alterna la pausa global del sistema y limpia todas las colas al pausar."""
        self.paused = not self.paused
        if self.paused:
            self.drain_queue()
            self.log("[SISTEMA] Control PAUSADO y colas vaciadas (F12)")
        else:
            self.log("[SISTEMA] Control REANUDADO (F12)")
        self.notify_status()

    def enqueue_message(
        self,
        platform: str,
        user: str,
        raw_text: str,
        parsed: tuple[str, int] | None = None,
        allowed: bool = True,
        deny_reason: str = "",
    ) -> None:
        """Filtra por cooldown/permisos y encola un mensaje recibido del chat."""
        if platform == "twitch" and not self.settings.twitch_enabled:
            return
        if platform == "tiktok" and not self.settings.tiktok_enabled:
            return

        clean_text = raw_text.strip()
        if not clean_text:
            return

        if parsed is None:
            parsed = parse_command(clean_text, self.settings.mappings)

        if parsed is None:
            self.log(f"[{platform.upper()}] {user}: {clean_text}")
            return

        action, requested_count = parsed
        if not allowed:
            self.log(f"[{platform.upper()}] {user}: {clean_text} [OMITIDO: {deny_reason}]")
            return

        if self.paused:
            self.log(f"[{platform.upper()}] {user}: {clean_text} [OMITIDO: Pausado]")
            return

        now = time.monotonic()
        user_action_key = f"{platform}:{user.lower()}:{action}"
        if now - self.user_timestamps.get(user_action_key, 0.0) < self.cooldown:
            self.log(f"[{platform.upper()}] {user}: {clean_text} [OMITIDO: Cooldown]")
            return

        mapping = self.settings.mappings.get(action)
        if not mapping:
            return

        self.sync_channels()
        channel = self.channels.get(action)
        if not channel:
            return

        unit_dur = self.get_unit_duration(mapping)
        accepted, is_locked, lock_rem = channel.enqueue(platform, user, requested_count, unit_dur)

        if accepted <= 0:
            self.log(
                f"[{platform.upper()}] {user}: {clean_text} "
                f"[OMITIDO: '{action}' saturado ({lock_rem:.1f}s)]"
            )
            return

        self.user_timestamps[user_action_key] = now

        if accepted < requested_count:
            tag = f" [COMANDO x{accepted}/{requested_count} - TOPE 4s, PAUSA 1s]"
        elif is_locked:
            tag = f" [COMANDO x{accepted} - TOPE 4s, PAUSA 1s]" if accepted > 1 else " [COMANDO - TOPE 4s, PAUSA 1s]"
        else:
            tag = f" [COMANDO x{accepted}]" if accepted > 1 else " [COMANDO]"

        self.log(f"[{platform.upper()}] {user}: {clean_text}{tag}")

    def drain_queue(self) -> None:
        """Vacía todos los canales y suelta cualquier entrada física activa."""
        for channel in self.channels.values():
            channel.clear()
        self.input_arbiter.release_all()

    async def monitor_system(self) -> None:
        """Vigila en segundo plano la actividad del streamer y la tecla global F12."""
        try:
            while True:
                self._poll_physical_human_input()
                state = ctypes.windll.user32.GetAsyncKeyState(0x7B)  # VK_F12
                is_pressed = bool(state & 0x8000)
                if is_pressed and not self._f12_was_pressed:
                    self.toggle_pause()
                self._f12_was_pressed = is_pressed
                await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            pass


def parse_irc_tags(raw_tags: str) -> dict[str, str]:
    """Extrae los metadatos IRCv3 (badges, user-id, display-name) de un mensaje Twitch."""
    tags: dict[str, str] = {}
    for item in raw_tags.split(";"):
        if "=" in item:
            k, v = item.split("=", 1)
            tags[k] = v
    return tags


async def evaluate_twitch_command(
    user: str,
    display_name: str,
    channel: str,
    action: str,
    count: int,
    tags: dict[str, str],
    resolver: TwitchFollowerResolver,
    settings: RuntimeSettings,
) -> tuple[bool, str]:
    """Evalúa si un usuario de Twitch cumple los permisos y límites de repetición."""
    mapping = settings.mappings.get(action)
    if not mapping:
        return False, "Comando no mapeado"

    badges_raw = tags.get("badges", "")
    badge_names = {b.split("/", 1)[0] for b in badges_raw.split(",") if b}

    is_broadcaster = ("broadcaster" in badge_names) or (user.lower() == channel.lower())
    if is_broadcaster:
        if count > STREAMER_MAX_REPEATS:
            return False, f"Máx {STREAMER_MAX_REPEATS} pulsaciones"
        return True, ""

    is_mod = ("moderator" in badge_names) and settings.twitch_allow_mods
    exclusive = settings.twitch_exclusive_user.strip().lstrip("@").lower()
    is_exclusive = bool(exclusive) and (user.lower() == exclusive or display_name.lower() == exclusive)

    if exclusive:
        if not (is_exclusive or is_mod):
            return False, f"Solo @{exclusive}"
        if mapping.limit_mode == LIMIT_MODE_FIXED:
            if count > mapping.fixed_limit:
                return False, f"Límite fijo máx {mapping.fixed_limit} en '{action}'"
            return True, ""
        max_exclusive = max(
            settings.twitch_limit_everyone,
            settings.twitch_limit_followers,
            settings.twitch_limit_subs,
            settings.twitch_limit_mods,
        )
        if count > max_exclusive:
            return False, f"Límite máx {max_exclusive} pulsaciones"
        return True, ""

    is_sub = bool(badge_names & {"subscriber", "founder"})
    mode = settings.twitch_permission
    user_id = tags.get("user-id", "")

    checked_follow = False
    is_follower = False
    follow_minutes = 0.0

    if not is_mod:
        if mode == "Suscriptores" and not is_sub:
            return False, "Solo suscriptores"
        elif mode in ("Seguidores", "Seguidores (+X min)"):
            checked_follow = True
            is_follower, follow_minutes = await resolver.get_follow_status(
                user, user_id, settings.twitch_oauth_token
            )
            if is_sub and not is_follower:
                is_follower = True
            if not is_follower:
                return False, "Solo seguidores"
            if mode == "Seguidores (+X min)":
                req_mins = max(0.0, settings.twitch_min_minutes)
                if follow_minutes < req_mins:
                    return False, f"Requiere {int(req_mins)}m siguiendo (tiene {int(follow_minutes)}m)"

    if mapping.limit_mode == LIMIT_MODE_FIXED:
        if count > mapping.fixed_limit:
            return False, f"Límite fijo máx {mapping.fixed_limit} en '{action}'"
        return True, ""

    if is_mod:
        max_allowed = settings.twitch_limit_mods
    elif is_sub:
        max_allowed = settings.twitch_limit_subs
    else:
        max_allowed = settings.twitch_limit_everyone
        if count > max_allowed and settings.twitch_limit_followers > max_allowed:
            if not checked_follow:
                is_follower, _ = await resolver.get_follow_status(
                    user, user_id, settings.twitch_oauth_token
                )
            if is_follower:
                max_allowed = settings.twitch_limit_followers

    if count > max_allowed:
        return False, f"Límite máx {max_allowed} para tu rango"

    return True, ""


async def listen_twitch(channel: str, controller: InputController) -> None:
    """Conecta de forma anónima al IRC de Twitch y procesa los mensajes entrantes."""
    uri = "wss://irc-ws.chat.twitch.tv:443"
    clean_channel = channel.strip().lower().lstrip("#")
    resolver = TwitchFollowerResolver(clean_channel)

    try:
        while True:
            try:
                async with websockets.connect(uri) as ws:
                    await ws.send("CAP REQ :twitch.tv/tags")
                    await ws.send("PASS SCHMOOPIIE")
                    await ws.send("NICK justinfan84729")
                    await ws.send(f"JOIN #{clean_channel}")
                    controller.log(f"[TWITCH] Conectado al chat de #{clean_channel}")

                    async for raw_data in ws:
                        for line in raw_data.split("\r\n"):
                            if not line:
                                continue
                            if line.startswith("PING"):
                                await ws.send("PONG :tmi.twitch.tv")
                                continue

                            tags: dict[str, str] = {}
                            rest = line
                            if line.startswith("@"):
                                raw_tags, rest = line[1:].split(" ", 1)
                                tags = parse_irc_tags(raw_tags)

                            if " PRIVMSG " in rest:
                                user = rest.split("!", 1)[0][1:]
                                display_name = tags.get("display-name") or user
                                message = rest.split(" :", 1)[1]
                                parsed = parse_command(message, controller.settings.mappings)
                                if parsed is not None:
                                    allowed, reason = await evaluate_twitch_command(
                                        user,
                                        display_name,
                                        clean_channel,
                                        parsed[0],
                                        parsed[1],
                                        tags,
                                        resolver,
                                        controller.settings,
                                    )
                                    controller.enqueue_message(
                                        "twitch", display_name, message, parsed, allowed, reason
                                    )
                                else:
                                    controller.enqueue_message("twitch", display_name, message, None, True, "")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                controller.log(f"[TWITCH] Desconectado ({exc}). Reintentando en 5s...")
                await asyncio.sleep(5)
    except asyncio.CancelledError:
        controller.log("[TWITCH] Conexión cerrada.")


def detect_tiktok_mod(user_obj) -> bool:
    """Inspecciona atributos e insignias de TikTokLive para identificar moderadores."""
    if getattr(user_obj, "is_moderator", False):
        return True
    user_attr = getattr(user_obj, "user_attr", None)
    if user_attr and getattr(user_attr, "is_admin", False):
        return True
    badges = getattr(user_obj, "badges", None) or []
    for badge in badges:
        name = str(getattr(badge, "name", badge)).lower()
        if "moderator" in name or "admin" in name:
            return True
    return False


def evaluate_tiktok_command(
    user_id: str,
    target_streamer: str,
    action: str,
    count: int,
    raw_is_mod: bool,
    is_follower: bool,
    is_subscriber: bool,
    session_start: float,
    session_follow_times: dict[str, float],
    settings: RuntimeSettings,
) -> tuple[bool, str]:
    """Evalúa los permisos y límites de repetición para un espectador de TikTok."""
    mapping = settings.mappings.get(action)
    if not mapping:
        return False, "Comando no mapeado"

    if user_id.lower() == target_streamer.lower():
        if count > STREAMER_MAX_REPEATS:
            return False, f"Máx {STREAMER_MAX_REPEATS} pulsaciones"
        return True, ""

    is_mod = raw_is_mod and settings.tiktok_allow_mods
    exclusive = settings.tiktok_exclusive_user.strip().lstrip("@").lower()
    is_exclusive = bool(exclusive) and (user_id.lower() == exclusive)

    if exclusive:
        if not (is_exclusive or is_mod):
            return False, f"Solo @{exclusive}"
        if mapping.limit_mode == LIMIT_MODE_FIXED:
            if count > mapping.fixed_limit:
                return False, f"Límite fijo máx {mapping.fixed_limit} en '{action}'"
            return True, ""
        max_exclusive = max(
            settings.tiktok_limit_everyone,
            settings.tiktok_limit_followers,
            settings.tiktok_limit_subs,
            settings.tiktok_limit_mods,
        )
        if count > max_exclusive:
            return False, f"Límite máx {max_exclusive} pulsaciones"
        return True, ""

    mode = settings.tiktok_permission
    if not is_mod:
        if mode == "Suscriptores" and not is_subscriber:
            return False, "Solo suscriptores"
        elif mode == "Seguidores" and not (is_follower or is_subscriber):
            return False, "Solo seguidores"
        elif mode == "Seguidores (+X min)":
            req_mins = max(0.0, settings.tiktok_min_minutes)
            if not (is_follower or is_subscriber):
                return False, "No es seguidor"
            now = time.monotonic()
            if user_id in session_follow_times:
                elapsed_mins = (now - session_follow_times[user_id]) / 60.0
            else:
                elapsed_mins = (now - session_start) / 60.0
            if elapsed_mins < req_mins:
                return False, f"Requiere {int(req_mins)}m siguiendo (tiene {int(elapsed_mins)}m)"

    if mapping.limit_mode == LIMIT_MODE_FIXED:
        if count > mapping.fixed_limit:
            return False, f"Límite fijo máx {mapping.fixed_limit} en '{action}'"
        return True, ""

    if is_mod:
        max_allowed = settings.tiktok_limit_mods
    elif is_subscriber:
        max_allowed = settings.tiktok_limit_subs
    elif is_follower:
        max_allowed = settings.tiktok_limit_followers
    else:
        max_allowed = settings.tiktok_limit_everyone

    if count > max_allowed:
        return False, f"Límite máx {max_allowed} para tu rango"

    return True, ""


async def listen_tiktok(username: str, controller: InputController) -> None:
    """Conecta al directo de TikTok mediante TikTokLiveClient y escucha comentarios."""
    clean_user = username.strip()
    if not clean_user.startswith("@"):
        clean_user = f"@{clean_user}"
    streamer_uid = clean_user.lstrip("@").lower()

    session_start = time.monotonic()
    session_follow_times: dict[str, float] = {}

    try:
        while True:
            client = TikTokLiveClient(unique_id=clean_user)

            if FollowEvent is not None:

                @client.on(FollowEvent)
                async def on_follow(event) -> None:
                    uid = getattr(event.user, "unique_id", "")
                    if uid and uid not in session_follow_times:
                        session_follow_times[uid] = time.monotonic()

            @client.on(CommentEvent)
            async def on_comment(event: CommentEvent) -> None:
                uid = getattr(event.user, "unique_id", "usuario")
                parsed = parse_command(event.comment, controller.settings.mappings)
                if parsed is None:
                    controller.enqueue_message("tiktok", uid, event.comment, None, True, "")
                    return

                raw_is_mod = detect_tiktok_mod(event.user)
                follow_info = getattr(event.user, "follow_info", None)
                follow_status = getattr(follow_info, "follow_status", 0) if follow_info else 0
                is_follower = (follow_status in (1, 2)) or (uid in session_follow_times)

                sub_info = getattr(event.user, "subscribe_info", None)
                is_subscriber = bool(
                    getattr(event.user, "is_subscriber", False)
                    or getattr(sub_info, "is_subscribed", False)
                )

                allowed, reason = evaluate_tiktok_command(
                    uid,
                    streamer_uid,
                    parsed[0],
                    parsed[1],
                    raw_is_mod,
                    is_follower,
                    is_subscriber,
                    session_start,
                    session_follow_times,
                    controller.settings,
                )
                controller.enqueue_message("tiktok", uid, event.comment, parsed, allowed, reason)

            try:
                controller.log(f"[TIKTOK] Intentando conectar a {clean_user}...")
                await client.start()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                controller.log(f"[TIKTOK] Offline o error ({exc}). Reintentando en 10s...")
                await asyncio.sleep(10)
    except asyncio.CancelledError:
        controller.log("[TIKTOK] Conexión cerrada.")


class AsyncEngine:
    """Puente seguro entre el hilo principal de Tkinter y el bucle asyncio."""

    def __init__(self, ui_queue: queue.Queue, settings: RuntimeSettings, protected_hwnds: set[int]):
        self.ui_queue = ui_queue
        self.settings = settings
        self.protected_hwnds = protected_hwnds
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread: threading.Thread | None = None
        self.stop_event: asyncio.Event | None = None
        self.controller: InputController | None = None
        self.running = False

    def start(self, target_hwnd: int, target_title: str) -> None:
        """Lanza el hilo demonio que aloja el event loop asíncrono."""
        if self.running:
            return
        self.running = True
        self.thread = threading.Thread(
            target=self._thread_entry,
            args=(target_hwnd, target_title),
            daemon=True,
        )
        self.thread.start()

    def _thread_entry(self, target_hwnd: int, target_title: str) -> None:
        """Inicializa y limpia el bucle asyncio dentro del hilo secundario."""
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._main(target_hwnd, target_title))
        finally:
            self.loop.close()
            self.loop = None
            self.controller = None
            self.running = False
            self.ui_queue.put(("status", "DETENIDO"))

    async def _main(self, target_hwnd: int, target_title: str) -> None:
        """Supervisa las conexiones activas a Twitch/TikTok y reacciona a cambios en vivo."""
        self.stop_event = asyncio.Event()
        self.controller = InputController(
            target_hwnd=target_hwnd,
            target_title=target_title,
            protected_hwnds=self.protected_hwnds,
            cooldown=USER_COOLDOWN_SECONDS,
            ui_queue=self.ui_queue,
            settings=self.settings,
        )
        self.controller.sync_channels()
        self.controller.notify_status()
        self.controller.log(f"[VENTANA] Objetivo fijado en: '{target_title}'")

        monitor_task = asyncio.create_task(self.controller.monitor_system())

        twitch_task: asyncio.Task | None = None
        twitch_active_channel = ""
        tiktok_task: asyncio.Task | None = None
        tiktok_active_user = ""

        if not self.settings.twitch_enabled:
            self.controller.log("[TWITCH] Deshabilitado.")
        elif not self.settings.twitch_channel.strip():
            self.controller.log("[TWITCH] Omitido (campo vacío).")

        if not self.settings.tiktok_enabled:
            self.controller.log("[TIKTOK] Deshabilitado.")
        elif not self.settings.tiktok_user.strip():
            self.controller.log("[TIKTOK] Omitido (campo vacío).")

        while not self.stop_event.is_set():
            self.controller.sync_channels()

            want_twitch = self.settings.twitch_enabled and bool(self.settings.twitch_channel.strip())
            current_tw_ch = self.settings.twitch_channel.strip()
            if want_twitch and (twitch_task is None or twitch_task.done() or twitch_active_channel != current_tw_ch):
                if twitch_task is not None and not twitch_task.done():
                    twitch_task.cancel()
                    await asyncio.gather(twitch_task, return_exceptions=True)
                twitch_active_channel = current_tw_ch
                twitch_task = asyncio.create_task(listen_twitch(twitch_active_channel, self.controller))
            elif not want_twitch and twitch_task is not None:
                if not twitch_task.done():
                    twitch_task.cancel()
                    await asyncio.gather(twitch_task, return_exceptions=True)
                twitch_task = None
                twitch_active_channel = ""

            want_tiktok = self.settings.tiktok_enabled and bool(self.settings.tiktok_user.strip())
            current_tt_usr = self.settings.tiktok_user.strip()
            if want_tiktok and (tiktok_task is None or tiktok_task.done() or tiktok_active_user != current_tt_usr):
                if tiktok_task is not None and not tiktok_task.done():
                    tiktok_task.cancel()
                    await asyncio.gather(tiktok_task, return_exceptions=True)
                tiktok_active_user = current_tt_usr
                tiktok_task = asyncio.create_task(listen_tiktok(tiktok_active_user, self.controller))
            elif not want_tiktok and tiktok_task is not None:
                if not tiktok_task.done():
                    tiktok_task.cancel()
                    await asyncio.gather(tiktok_task, return_exceptions=True)
                tiktok_task = None
                tiktok_active_user = ""

            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=0.25)
            except asyncio.TimeoutError:
                pass

        all_tasks = [monitor_task]
        if twitch_task is not None:
            all_tasks.append(twitch_task)
        if tiktok_task is not None:
            all_tasks.append(tiktok_task)

        for task in all_tasks:
            task.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)
        await self.controller.shutdown_channels()
        self.controller.log("[SISTEMA] Motor detenido correctamente.")

    def update_target_window(self, hwnd: int, title: str) -> None:
        """Comunica al controlador un cambio de ventana destino desde la UI."""
        if self.running and self.loop and self.controller:
            self.loop.call_soon_threadsafe(self.controller.set_target_window, hwnd, title)

    def refresh_channels(self) -> None:
        """Solicita sincronizar los canales cuando se añaden o borran mapeos."""
        if self.running and self.loop and self.controller:
            self.loop.call_soon_threadsafe(self.controller.sync_channels)

    def stop(self) -> None:
        """Señaliza la parada ordenada del motor asíncrono."""
        if self.running and self.loop and self.stop_event:
            self.loop.call_soon_threadsafe(self.stop_event.set)

    def toggle_pause(self) -> None:
        """Alterna la pausa del controlador de forma segura entre hilos."""
        if self.running and self.loop and self.controller:
            self.loop.call_soon_threadsafe(self.controller.toggle_pause)

    def trigger_test(self, action: str) -> None:
        """Programa una simulación local del comando tras un breve retardo."""
        if self.running and self.loop and self.controller:
            asyncio.run_coroutine_threadsafe(self._delayed_test(action), self.loop)

    async def _delayed_test(self, action: str) -> None:
        """Espera ``TEST_DELAY_SECONDS`` para dar tiempo a cambiar a la ventana del juego."""
        if not self.controller:
            return
        self.controller.log(f"[PRUEBA] Ejecutando '{action}' en {TEST_DELAY_SECONDS}s...")
        await asyncio.sleep(TEST_DELAY_SECONDS)
        if self.controller:
            parsed = parse_command(action, self.settings.mappings)
            self.controller.enqueue_message("prueba", "local", action, parsed, True, "")


# ---------------------------------------------------------------------------
# Interfaz gráfica (CustomTkinter)
# ---------------------------------------------------------------------------


class MappingsWindow(ctk.CTkToplevel):
    """Ventana modal para crear, capturar y personalizar límites por comando."""

    def __init__(self, settings_parent: "SettingsWindow", app: "StreamControllerApp"):
        super().__init__(settings_parent)
        self.settings_parent = settings_parent
        self.app = app
        self.title("Mapeo de Botones y Límites por Tecla")
        self.geometry("920x700")
        self.minsize(820, 580)
        self.configure(fg_color=BG_ROOT)

        # Registramos el HWND de esta ventana modal para impedir que el motor
        # envíe pulsaciones sobre ella por accidente.
        self.update_idletasks()
        self.win_hwnd = int(ctypes.windll.user32.GetAncestor(self.winfo_id(), 2) or self.winfo_id())
        self.app.protected_hwnds.add(self.win_hwnd)

        self.transient(settings_parent)
        self.grab_set()

        self.new_cmd_name_var = ctk.StringVar(value="")
        self.new_cmd_mode_var = ctk.StringVar(value=CAPTURE_MODE_BUTTON)
        self.new_cmd_move_var = ctk.StringVar(value="izq")
        self.new_cmd_lim_mode_var = ctk.StringVar(value=LIMIT_MODE_RANK)
        self.new_cmd_fixed_var = ctk.StringVar(value="")
        self.feedback_var = ctk.StringVar(value="")

        self.captured_action_type: str = ""
        self.captured_target: str = ""
        self._is_capturing: bool = False
        self._capture_bind_ids: list[tuple[str, str]] = []
        self._x1_was_down: bool = False
        self._x2_was_down: bool = False

        self._build_ui()
        self._rebuild_cards()
        self._center_over_parent()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _center_over_parent(self) -> None:
        """Centra la ventana respecto a su ventana padre de Ajustes."""
        self.update_idletasks()
        px = self.settings_parent.winfo_x()
        py = self.settings_parent.winfo_y()
        pw = self.settings_parent.winfo_width()
        ph = self.settings_parent.winfo_height()
        w = self.winfo_width()
        h = self.winfo_height()
        x = max(0, px + (pw - w) // 2)
        y = max(0, py + (ph - h) // 2)
        self.geometry(f"{w}x{h}+{x}+{y}")

    def _build_ui(self) -> None:
        """Construye el formulario superior de creación y la cuadrícula de tarjetas."""
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)

        top_bar = ctk.CTkFrame(self, fg_color="transparent")
        top_bar.grid(row=0, column=0, padx=20, pady=(16, 8), sticky="ew")

        title_stack = ctk.CTkFrame(top_bar, fg_color="transparent")
        title_stack.pack(side="left")

        ctk.CTkLabel(
            title_stack,
            text="⌨  Mapeo de Botones y Límites",
            font=ctk.CTkFont(size=19, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w")

        ctk.CTkLabel(
            title_stack,
            text="Vincula comandos del chat a teclas, clics del ratón o giros de cámara.",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).pack(anchor="w")

        ctk.CTkButton(
            top_bar,
            text="↺ Restaurar por defecto",
            width=168,
            height=34,
            corner_radius=8,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color=BG_SURFACE_ALT,
            hover_color=BG_HOVER,
            border_width=1,
            border_color=BORDER_ACCENT,
            text_color=TEXT_PRIMARY,
            command=self._reset_defaults,
        ).pack(side="right", pady=4)

        add_box = ctk.CTkFrame(
            self,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=12,
        )
        add_box.grid(row=1, column=0, padx=20, pady=(4, 6), sticky="ew")
        add_box.grid_columnconfigure(0, weight=2)
        add_box.grid_columnconfigure(1, weight=2)
        add_box.grid_columnconfigure(2, weight=2)
        add_box.grid_columnconfigure(3, weight=2)
        add_box.grid_columnconfigure(4, weight=1)
        add_box.grid_columnconfigure(5, weight=1)

        ctk.CTkLabel(
            add_box,
            text="COMANDO DE CHAT",
            font=ctk.CTkFont(size=10, weight="bold"),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, padx=(14, 6), pady=(12, 3), sticky="w")

        ctk.CTkLabel(
            add_box,
            text="TIPO DE ACCIÓN",
            font=ctk.CTkFont(size=10, weight="bold"),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=1, padx=6, pady=(12, 3), sticky="w")

        ctk.CTkLabel(
            add_box,
            text="BOTÓN O DIRECCIÓN",
            font=ctk.CTkFont(size=10, weight="bold"),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=2, padx=6, pady=(12, 3), sticky="w")

        ctk.CTkLabel(
            add_box,
            text="TIPO DE LÍMITE",
            font=ctk.CTkFont(size=10, weight="bold"),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=3, padx=6, pady=(12, 3), sticky="w")

        self.fixed_header_lbl = ctk.CTkLabel(
            add_box,
            text="MÁX.",
            font=ctk.CTkFont(size=10, weight="bold"),
            text_color=TEXT_SECONDARY,
        )

        ctk.CTkEntry(
            add_box,
            textvariable=self.new_cmd_name_var,
            placeholder_text="Ej: q, cura, dash",
            height=34,
            corner_radius=8,
            fg_color=BG_INPUT,
            border_color=BORDER_ACCENT,
            text_color=TEXT_PRIMARY,
        ).grid(row=1, column=0, padx=(14, 6), pady=(0, 14), sticky="ew")

        ctk.CTkOptionMenu(
            add_box,
            values=CAPTURE_MODE_OPTIONS,
            variable=self.new_cmd_mode_var,
            height=34,
            corner_radius=8,
            fg_color=BG_SURFACE_ALT,
            button_color=WINDOW_HOVER,
            button_hover_color=WINDOW_ACCENT,
            dropdown_fg_color=BG_SURFACE,
            dropdown_hover_color=BG_HOVER,
            command=lambda _: self._refresh_new_fields(),
        ).grid(row=1, column=1, padx=6, pady=(0, 14), sticky="ew")

        self.target_slot = ctk.CTkFrame(add_box, fg_color="transparent")
        self.target_slot.grid(row=1, column=2, padx=6, pady=(0, 14), sticky="ew")
        self.target_slot.grid_columnconfigure(0, weight=1)

        self.capture_btn = ctk.CTkButton(
            self.target_slot,
            text="🎯 Pulsa el botón",
            height=34,
            corner_radius=8,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color=BG_SURFACE_ALT,
            hover_color=BG_HOVER,
            border_width=1,
            border_color=BORDER_ACCENT,
            command=self._start_input_capture,
        )

        self.new_move_menu = ctk.CTkOptionMenu(
            self.target_slot,
            values=list(MOVE_DIRECTIONS.keys()),
            variable=self.new_cmd_move_var,
            height=34,
            corner_radius=8,
            fg_color=BG_SURFACE_ALT,
            button_color=WINDOW_HOVER,
            button_hover_color=WINDOW_ACCENT,
            dropdown_fg_color=BG_SURFACE,
            dropdown_hover_color=BG_HOVER,
        )

        ctk.CTkOptionMenu(
            add_box,
            values=LIMIT_MODE_OPTIONS,
            variable=self.new_cmd_lim_mode_var,
            height=34,
            corner_radius=8,
            fg_color=BG_SURFACE_ALT,
            button_color=WINDOW_HOVER,
            button_hover_color=WINDOW_ACCENT,
            dropdown_fg_color=BG_SURFACE,
            dropdown_hover_color=BG_HOVER,
            command=lambda _: self._refresh_new_fields(),
        ).grid(row=1, column=3, padx=6, pady=(0, 14), sticky="ew")

        self.new_fixed_entry = ctk.CTkEntry(
            add_box,
            textvariable=self.new_cmd_fixed_var,
            placeholder_text="3",
            width=64,
            height=34,
            corner_radius=8,
            fg_color=BG_INPUT,
            border_color=BORDER_ACCENT,
            justify="center",
        )

        ctk.CTkButton(
            add_box,
            text="+ Añadir",
            width=102,
            height=34,
            corner_radius=8,
            font=ctk.CTkFont(size=13, weight="bold"),
            fg_color=SUCCESS_COLOR,
            hover_color=SUCCESS_HOVER,
            text_color="#FFFFFF",
            command=self._add_mapping,
        ).grid(row=1, column=5, padx=(6, 14), pady=(0, 14), sticky="e")

        self.feedback_label = ctk.CTkLabel(
            self,
            textvariable=self.feedback_var,
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=SUCCESS_PILL_FG,
        )
        self.feedback_label.grid(row=2, column=0, padx=22, pady=(0, 4), sticky="w")

        self.cards_scroll = ctk.CTkScrollableFrame(
            self,
            fg_color=BG_ROOT,
            scrollbar_button_color=BG_SURFACE_ALT,
            scrollbar_button_hover_color=BG_HOVER,
        )
        self.cards_scroll.grid(row=3, column=0, padx=16, pady=2, sticky="nsew")
        self.cards_scroll.grid_columnconfigure((0, 1), weight=1)

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=4, column=0, padx=20, pady=(8, 14), sticky="ew")

        ctk.CTkLabel(
            footer,
            text="Pulsa 'Aplicar' en cada tarjeta para guardar sus límites individuales.",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_MUTED,
        ).pack(side="left")

        ctk.CTkButton(
            footer,
            text="Volver a Ajustes",
            width=150,
            height=34,
            corner_radius=8,
            font=ctk.CTkFont(size=13, weight="bold"),
            fg_color=WINDOW_HOVER,
            hover_color=WINDOW_ACCENT,
            command=self._on_close,
        ).pack(side="right")

        self._refresh_new_fields()

    def _refresh_new_fields(self) -> None:
        """Alterna los controles visibles del formulario según el tipo de acción/límite."""
        self._cancel_input_capture()
        self.capture_btn.grid_forget()
        self.new_move_menu.grid_forget()

        if self.new_cmd_mode_var.get() == CAPTURE_MODE_BUTTON:
            self.capture_btn.grid(row=0, column=0, sticky="ew")
        else:
            self.new_move_menu.grid(row=0, column=0, sticky="ew")

        if self.new_cmd_lim_mode_var.get() == LIMIT_MODE_FIXED:
            self.fixed_header_lbl.grid(row=0, column=4, padx=6, pady=(12, 3), sticky="w")
            self.new_fixed_entry.grid(row=1, column=4, padx=6, pady=(0, 14), sticky="ew")
        else:
            self.fixed_header_lbl.grid_remove()
            self.new_fixed_entry.grid_remove()

    def _start_input_capture(self) -> None:
        """Activa el modo escucha para capturar la siguiente tecla o clic del usuario."""
        if self._is_capturing:
            self._cancel_input_capture()
            return
        self._is_capturing = True
        self.focus_set()
        self.capture_btn.configure(
            text="⏺ Esperando tecla o clic...",
            fg_color=WARNING_COLOR,
            hover_color=WARNING_HOVER,
            border_color="#FBBF24",
        )
        self.feedback_label.configure(text_color=WARNING_PILL_FG)
        self.feedback_var.set("Pulsa ahora cualquier tecla del teclado o botón del ratón...")
        # Pequeño retardo de 30 ms para no capturar el propio clic sobre el botón.
        self.after(30, self._bind_capture_listeners)

    def _bind_capture_listeners(self) -> None:
        """Enlaza eventos Tkinter e inicia el sondeo Win32 para botones laterales X1/X2."""
        if not self._is_capturing or not self.winfo_exists():
            return
        events = [
            ("<KeyPress>", self._on_captured_key),
            ("<ButtonPress-1>", lambda e: self._on_captured_mouse("left")),
            ("<ButtonPress-2>", lambda e: self._on_captured_mouse("middle")),
            ("<ButtonPress-3>", lambda e: self._on_captured_mouse("right")),
            ("<ButtonPress-4>", lambda e: self._on_captured_mouse("x1")),
            ("<ButtonPress-5>", lambda e: self._on_captured_mouse("x2")),
        ]
        self._capture_bind_ids.clear()
        for seq, handler in events:
            bind_id = self.bind(seq, handler)
            self._capture_bind_ids.append((seq, bind_id))

        # Tkinter en Windows no siempre dispara ButtonPress-4/5 para botones
        # laterales, así que los sondeamos con GetAsyncKeyState (VK_XBUTTON1/2).
        user32 = ctypes.windll.user32
        self._x1_was_down = bool(user32.GetAsyncKeyState(0x05) & 0x8000)
        self._x2_was_down = bool(user32.GetAsyncKeyState(0x06) & 0x8000)
        self.after(20, self._poll_side_buttons)

    def _poll_side_buttons(self) -> None:
        """Sondea el estado físico de los botones laterales X1 y X2 durante la captura."""
        if not self._is_capturing or not self.winfo_exists():
            return
        user32 = ctypes.windll.user32
        x1_down = bool(user32.GetAsyncKeyState(0x05) & 0x8000)
        x2_down = bool(user32.GetAsyncKeyState(0x06) & 0x8000)
        if x1_down and not self._x1_was_down:
            self._on_captured_mouse("x1")
            return
        if x2_down and not self._x2_was_down:
            self._on_captured_mouse("x2")
            return
        self._x1_was_down = x1_down
        self._x2_was_down = x2_down
        self.after(20, self._poll_side_buttons)

    def _unbind_capture_listeners(self) -> None:
        """Limpia los listeners temporales de captura."""
        for seq, bind_id in self._capture_bind_ids:
            try:
                self.unbind(seq, bind_id)
            except Exception:
                pass
        self._capture_bind_ids.clear()
        self._is_capturing = False

    def _cancel_input_capture(self) -> None:
        """Cancela una captura en curso y restaura la apariencia del botón."""
        if not self._is_capturing:
            return
        self._unbind_capture_listeners()
        self._update_capture_button_label()

    def _update_capture_button_label(self) -> None:
        """Actualiza el texto y color del botón según la tecla/clic capturado."""
        if self.captured_action_type == ACTION_TYPE_KEY and self.captured_target:
            self.capture_btn.configure(
                text=f"✓ Tecla: {self.captured_target.upper()}",
                fg_color=WINDOW_HOVER,
                hover_color=WINDOW_ACCENT,
                border_color="#60A5FA",
            )
        elif self.captured_action_type == ACTION_TYPE_CLICK and self.captured_target:
            self.capture_btn.configure(
                text=f"✓ Ratón: {format_mouse_button_label(self.captured_target)}",
                fg_color=WINDOW_HOVER,
                hover_color=WINDOW_ACCENT,
                border_color="#60A5FA",
            )
        else:
            self.capture_btn.configure(
                text="🎯 Pulsa el botón",
                fg_color=BG_SURFACE_ALT,
                hover_color=BG_HOVER,
                border_color=BORDER_ACCENT,
            )

    def _on_captured_key(self, event) -> str:
        """Procesa una tecla pulsada durante el modo captura."""
        if not self._is_capturing:
            return "break"
        key_name = translate_tk_key_event(event)
        if not key_name:
            self.feedback_label.configure(text_color=WARNING_PILL_FG)
            self.feedback_var.set("Tecla no soportada, prueba con otra tecla.")
            return "break"
        self.captured_action_type = ACTION_TYPE_KEY
        self.captured_target = key_name
        self._unbind_capture_listeners()
        self._update_capture_button_label()
        self.feedback_label.configure(text_color=SUCCESS_PILL_FG)
        self.feedback_var.set(f"Tecla '{key_name.upper()}' capturada.")
        return "break"

    def _on_captured_mouse(self, button_name: str) -> str:
        """Procesa un botón de ratón pulsado durante el modo captura."""
        if not self._is_capturing:
            return "break"
        self.captured_action_type = ACTION_TYPE_CLICK
        self.captured_target = button_name
        self._unbind_capture_listeners()
        self._update_capture_button_label()
        self.feedback_label.configure(text_color=SUCCESS_PILL_FG)
        self.feedback_var.set(f"Clic de ratón '{format_mouse_button_label(button_name)}' capturado.")
        return "break"

    def _get_action_badge_style(self, m: CommandMapping) -> tuple[str, str, str]:
        """Devuelve ``(texto, color_fondo, color_texto)`` de la insignia de acción."""
        if m.action_type == ACTION_TYPE_KEY:
            return f"⌨ Tecla: {m.target.upper()}", WINDOW_BADGE_BG, WINDOW_BADGE_FG
        if m.action_type == ACTION_TYPE_CLICK:
            return f"🖱 Clic: {format_mouse_button_label(m.target)}", TWITCH_BADGE_BG, TWITCH_BADGE_FG
        return f"🎥 Cámara: {m.target.upper()}", "#113232", "#5EEAD4"

    def _rebuild_cards(self) -> None:
        """Regenera las tarjetas visuales de todos los comandos configurados."""
        for child in self.cards_scroll.winfo_children():
            child.destroy()

        items = list(self.app.settings.mappings.items())
        for idx, (cmd_name, mapping) in enumerate(items):
            r = idx // 2
            c = idx % 2

            card = ctk.CTkFrame(
                self.cards_scroll,
                fg_color=BG_SURFACE,
                border_width=1,
                border_color=BORDER_SUBTLE,
                corner_radius=12,
            )
            card.grid(row=r, column=c, padx=7, pady=7, sticky="nsew")
            card.grid_columnconfigure(0, weight=1)
            card.grid_columnconfigure(1, weight=1)

            left_col = ctk.CTkFrame(card, fg_color="transparent")
            left_col.grid(row=0, column=0, padx=(14, 8), pady=14, sticky="nsew")

            keycap = ctk.CTkFrame(
                left_col,
                fg_color=BG_ROOT,
                border_width=1,
                border_color=BORDER_ACCENT,
                corner_radius=8,
            )
            keycap.pack(anchor="w", pady=(0, 6))

            ctk.CTkLabel(
                keycap,
                text=cmd_name.upper(),
                font=ctk.CTkFont(family="Consolas", size=17, weight="bold"),
                text_color=TEXT_PRIMARY,
                padx=12,
                pady=3,
            ).pack()

            desc_text, badge_bg, badge_fg = self._get_action_badge_style(mapping)
            ctk.CTkLabel(
                left_col,
                text=desc_text,
                font=ctk.CTkFont(size=11, weight="bold"),
                fg_color=badge_bg,
                text_color=badge_fg,
                corner_radius=6,
                padx=8,
                pady=2,
            ).pack(anchor="w", pady=(0, 12))

            btn_row = ctk.CTkFrame(left_col, fg_color="transparent")
            btn_row.pack(anchor="w")

            apply_btn = ctk.CTkButton(
                btn_row,
                text="✓ Aplicar",
                width=86,
                height=30,
                corner_radius=7,
                font=ctk.CTkFont(size=12, weight="bold"),
                fg_color=SUCCESS_COLOR,
                hover_color=SUCCESS_HOVER,
                text_color="#FFFFFF",
            )
            apply_btn.pack(side="left", padx=(0, 6))

            delete_btn = ctk.CTkButton(
                btn_row,
                text="Borrar",
                width=68,
                height=30,
                corner_radius=7,
                font=ctk.CTkFont(size=12),
                fg_color=BG_SURFACE_ALT,
                hover_color=DANGER_HOVER,
                border_width=1,
                border_color=BORDER_ACCENT,
                text_color=TEXT_SECONDARY,
            )
            delete_btn.pack(side="left")

            right_col = ctk.CTkFrame(
                card,
                fg_color=BG_SURFACE_ALT,
                corner_radius=9,
            )
            right_col.grid(row=0, column=1, padx=(6, 14), pady=14, sticky="nsew")

            ctk.CTkLabel(
                right_col,
                text="TIPO DE LÍMITE",
                font=ctk.CTkFont(size=10, weight="bold"),
                text_color=TEXT_SECONDARY,
                anchor="w",
            ).pack(anchor="w", padx=12, pady=(10, 5))

            mode_var = ctk.StringVar(value=mapping.limit_mode)
            fixed_var = ctk.StringVar(value=str(mapping.fixed_limit))

            fixed_entry = ctk.CTkEntry(
                right_col,
                textvariable=fixed_var,
                height=30,
                corner_radius=7,
                fg_color=BG_INPUT,
                border_color=BORDER_ACCENT,
                justify="center",
                placeholder_text="Máx pulsaciones",
            )

            def on_mode_selected(selected: str, f_ent=fixed_entry) -> None:
                if selected == LIMIT_MODE_FIXED:
                    f_ent.pack(fill="x", padx=12, pady=(6, 10))
                else:
                    f_ent.pack_forget()

            mode_menu = ctk.CTkOptionMenu(
                right_col,
                values=LIMIT_MODE_OPTIONS,
                variable=mode_var,
                height=30,
                corner_radius=7,
                fg_color=BG_SURFACE,
                button_color=WINDOW_HOVER,
                button_hover_color=WINDOW_ACCENT,
                dropdown_fg_color=BG_SURFACE,
                dropdown_hover_color=BG_HOVER,
                command=on_mode_selected,
            )
            mode_menu.pack(fill="x", padx=12, pady=(0, 8))

            if mapping.limit_mode == LIMIT_MODE_FIXED:
                fixed_entry.pack(fill="x", padx=12, pady=(0, 10))

            def make_apply(c_name=cmd_name, m_var=mode_var, f_var=fixed_var):
                def _apply() -> None:
                    m_obj = self.app.settings.mappings.get(c_name)
                    if not m_obj:
                        return
                    m_obj.limit_mode = m_var.get()
                    try:
                        val = int(f_var.get().strip())
                        m_obj.fixed_limit = max(1, min(100, val))
                    except ValueError:
                        m_obj.fixed_limit = max(1, m_obj.fixed_limit)
                    f_var.set(str(m_obj.fixed_limit))
                    self.app._save_config(notify=False)
                    self.feedback_label.configure(text_color=SUCCESS_PILL_FG)
                    self.feedback_var.set(f"Cambios aplicados y guardados para '{c_name.upper()}'.")

                return _apply

            def make_delete(c_name=cmd_name):
                def _delete() -> None:
                    if len(self.app.settings.mappings) <= 1:
                        self.feedback_label.configure(text_color=WARNING_PILL_FG)
                        self.feedback_var.set("Debe quedar al menos un botón mapeado.")
                        return
                    self.app.settings.mappings.pop(c_name, None)
                    self.app.engine.refresh_channels()
                    self.app._save_config(notify=False)
                    self.app.refresh_commands_display()
                    self.settings_parent.refresh_mapping_summary()
                    self._rebuild_cards()
                    self.feedback_label.configure(text_color=WARNING_PILL_FG)
                    self.feedback_var.set(f"Comando '{c_name.upper()}' eliminado.")

                return _delete

            apply_btn.configure(command=make_apply())
            delete_btn.configure(command=make_delete())

    def _add_mapping(self) -> None:
        """Valida los campos del formulario y añade o sobrescribe un comando."""
        self._cancel_input_capture()
        raw_name = self.new_cmd_name_var.get().strip().lower()
        if not raw_name or not re.fullmatch(r"[a-z0-9_]+", raw_name):
            self.feedback_label.configure(text_color=WARNING_PILL_FG)
            self.feedback_var.set("Escribe un comando de chat válido (letras o números sin espacios).")
            return

        if self.new_cmd_mode_var.get() == CAPTURE_MODE_BUTTON:
            if not self.captured_action_type or not self.captured_target:
                self.feedback_label.configure(text_color=WARNING_PILL_FG)
                self.feedback_var.set("Haz clic en 'Pulsa el botón' y presiona una tecla o clic antes de añadir.")
                return
            atype = self.captured_action_type
            target = self.captured_target
            duration = DEFAULT_KEY_HOLD_DURATION if atype == ACTION_TYPE_KEY else DEFAULT_CLICK_HOLD_DURATION
        else:
            atype = ACTION_TYPE_MOVE
            target = self.new_cmd_move_var.get().strip().lower()
            duration = DEFAULT_MOVE_BASE_DURATION

        lim_mode = self.new_cmd_lim_mode_var.get()
        try:
            fixed_val = max(1, min(100, int(self.new_cmd_fixed_var.get().strip())))
        except ValueError:
            fixed_val = 3

        self.app.settings.mappings[raw_name] = CommandMapping(
            name=raw_name,
            action_type=atype,
            target=target,
            duration=duration,
            limit_mode=lim_mode,
            fixed_limit=fixed_val,
        )
        self.app.engine.refresh_channels()
        self.new_cmd_name_var.set("")
        self.new_cmd_fixed_var.set("")
        self.captured_action_type = ""
        self.captured_target = ""
        self._update_capture_button_label()
        self.app._save_config(notify=False)
        self.app.refresh_commands_display()
        self.settings_parent.refresh_mapping_summary()
        self._rebuild_cards()
        self.feedback_label.configure(text_color=SUCCESS_PILL_FG)
        self.feedback_var.set(f"Comando '{raw_name.upper()}' añadido y guardada su configuración.")

    def _reset_defaults(self) -> None:
        """Restaura todos los mapeos a la configuración inicial de fábrica."""
        self._cancel_input_capture()
        self.app.settings.mappings = {m.name: m for m in get_default_mappings()}
        self.app.engine.refresh_channels()
        self.app._save_config(notify=False)
        self.app.refresh_commands_display()
        self.settings_parent.refresh_mapping_summary()
        self._rebuild_cards()
        self.feedback_label.configure(text_color=SUCCESS_PILL_FG)
        self.feedback_var.set("Mapeo restaurado a los valores por defecto.")

    def _on_close(self) -> None:
        """Libera el bloqueo modal y devuelve el foco a la ventana de Ajustes."""
        self._cancel_input_capture()
        self.app.protected_hwnds.discard(self.win_hwnd)
        self.settings_parent.mappings_window = None
        self.grab_release()
        self.destroy()
        if self.settings_parent.winfo_exists():
            self.settings_parent.grab_set()
            self.settings_parent.focus()


class SettingsWindow(ctk.CTkToplevel):
    """Ventana de configuración general: turnos, sensibilidad de ratón y permisos."""

    def __init__(self, parent: "StreamControllerApp"):
        super().__init__(parent)
        self.parent = parent
        self.title("Ajustes - Control, Ratón y Permisos")
        self.geometry("920x720")
        self.minsize(820, 600)
        self.configure(fg_color=BG_ROOT)

        self.update_idletasks()
        self.win_hwnd = int(ctypes.windll.user32.GetAncestor(self.winfo_id(), 2) or self.winfo_id())
        self.parent.protected_hwnds.add(self.win_hwnd)
        self.mappings_window: MappingsWindow | None = None

        self.transient(parent)
        self.grab_set()

        self._build_ui()
        self._refresh_visibility()
        self.refresh_mapping_summary()
        self._center_over_parent()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _center_over_parent(self) -> None:
        """Centra la ventana de Ajustes sobre la ventana principal."""
        self.update_idletasks()
        px = self.parent.winfo_x()
        py = self.parent.winfo_y()
        pw = self.parent.winfo_width()
        ph = self.parent.winfo_height()
        w = self.winfo_width()
        h = self.winfo_height()
        x = max(0, px + (pw - w) // 2)
        y = max(0, py + (ph - h) // 2)
        self.geometry(f"{w}x{h}+{x}+{y}")

    def _build_limit_grid(
        self,
        parent_frame: ctk.CTkFrame,
        row_idx: int,
        var_everyone: ctk.StringVar,
        var_followers: ctk.StringVar,
        var_subs: ctk.StringVar,
        var_mods: ctk.StringVar,
    ) -> None:
        """Construye la cuadrícula de 4 celdas con los límites de repetición por rango."""
        box = ctk.CTkFrame(
            parent_frame,
            fg_color=BG_SURFACE_ALT,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=10,
        )
        box.grid(row=row_idx, column=0, padx=14, pady=(4, 12), sticky="ew")
        box.grid_columnconfigure((0, 1, 2, 3), weight=1)

        ctk.CTkLabel(
            box,
            text="LÍMITE DE REPETICIONES POR RANGO (EJ: W3)",
            font=ctk.CTkFont(size=10, weight="bold"),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, columnspan=4, padx=12, pady=(8, 6), sticky="w")

        items = [
            ("Todos", var_everyone),
            ("Seguidores", var_followers),
            ("Subs", var_subs),
            ("Mods", var_mods),
        ]
        for col, (label_txt, var) in enumerate(items):
            cell = ctk.CTkFrame(box, fg_color=BG_ROOT, corner_radius=7)
            cell.grid(row=1, column=col, padx=5, pady=(0, 10), sticky="ew")
            ctk.CTkLabel(
                cell,
                text=label_txt,
                font=ctk.CTkFont(size=11),
                text_color=TEXT_SECONDARY,
            ).pack(pady=(5, 2))
            ctk.CTkEntry(
                cell,
                textvariable=var,
                width=52,
                height=28,
                corner_radius=6,
                fg_color=BG_INPUT,
                border_color=BORDER_ACCENT,
                justify="center",
                font=ctk.CTkFont(size=12, weight="bold"),
            ).pack(pady=(0, 6))

    def _build_ui(self) -> None:
        """Construye las tarjetas de configuración de turnos, ratón, Twitch y TikTok."""
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, padx=20, pady=(16, 6), sticky="ew")

        ctk.CTkLabel(
            header,
            text="⚙  Ajustes de Control, Ratón y Moderación",
            font=ctk.CTkFont(size=19, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w")

        ctk.CTkLabel(
            header,
            text="Personaliza la prioridad del streamer, la respuesta de cámara y los permisos del chat.",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).pack(anchor="w")

        scroll = ctk.CTkScrollableFrame(
            self,
            fg_color=BG_ROOT,
            scrollbar_button_color=BG_SURFACE_ALT,
            scrollbar_button_hover_color=BG_HOVER,
        )
        scroll.grid(row=1, column=0, padx=14, pady=4, sticky="nsew")
        scroll.grid_columnconfigure((0, 1), weight=1)

        mode_box = ctk.CTkFrame(
            scroll,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=12,
        )
        mode_box.grid(row=0, column=0, padx=6, pady=6, sticky="nsew")
        mode_box.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            mode_box,
            text="🎮  Interacción Streamer / Chat",
            font=ctk.CTkFont(size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=0, padx=14, pady=(12, 8), sticky="w")

        self.yield_cb = ctk.CTkSwitch(
            mode_box,
            text="Ceder control al streamer al mover ratón/teclado",
            variable=self.parent.yield_var,
            progress_color=WINDOW_ACCENT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._refresh_visibility,
        )
        self.yield_cb.grid(row=1, column=0, padx=14, pady=(2, 8), sticky="w")

        self.yield_banner = ctk.CTkFrame(mode_box, fg_color=BG_SURFACE_ALT, corner_radius=8)
        self.yield_banner.grid(row=2, column=0, padx=14, pady=(0, 8), sticky="ew")

        self.yield_desc_label = ctk.CTkLabel(
            self.yield_banner,
            text="",
            font=ctk.CTkFont(size=11),
            wraplength=360,
            justify="left",
        )
        self.yield_desc_label.pack(anchor="w", padx=10, pady=8)

        self.yield_secs_frame = ctk.CTkFrame(mode_box, fg_color="transparent")
        ctk.CTkLabel(
            self.yield_secs_frame,
            text="Segundos de pausa:",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkEntry(
            self.yield_secs_frame,
            textvariable=self.parent.yield_secs_var,
            width=64,
            height=30,
            corner_radius=7,
            fg_color=BG_INPUT,
            border_color=BORDER_ACCENT,
            justify="center",
        ).pack(side="left")

        mouse_box = ctk.CTkFrame(
            scroll,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=12,
        )
        mouse_box.grid(row=0, column=1, padx=6, pady=6, sticky="nsew")
        mouse_box.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            mouse_box,
            text="🖱  Ratón del Chat",
            font=ctk.CTkFont(size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=0, columnspan=3, padx=14, pady=(12, 8), sticky="w")

        ctk.CTkLabel(
            mouse_box,
            text="Distancia:",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).grid(row=1, column=0, padx=(14, 6), pady=6, sticky="w")

        self.mouse_dist_slider = ctk.CTkSlider(
            mouse_box,
            from_=10,
            to=400,
            number_of_steps=78,
            variable=self.parent.mouse_dist_var,
            progress_color=WINDOW_ACCENT,
            button_color="#60A5FA",
            button_hover_color="#93C5FD",
            command=self._on_mouse_slider_change,
        )
        self.mouse_dist_slider.grid(row=1, column=1, padx=4, pady=6, sticky="ew")

        self.mouse_dist_val_label = ctk.CTkLabel(
            mouse_box,
            text=f"{int(self.parent.mouse_dist_var.get())} px",
            width=62,
            height=26,
            fg_color=WINDOW_BADGE_BG,
            text_color=WINDOW_BADGE_FG,
            corner_radius=6,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self.mouse_dist_val_label.grid(row=1, column=2, padx=(6, 14), pady=6)

        ctk.CTkLabel(
            mouse_box,
            text="Velocidad:",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).grid(row=2, column=0, padx=(14, 6), pady=6, sticky="w")

        self.mouse_speed_slider = ctk.CTkSlider(
            mouse_box,
            from_=0.2,
            to=3.0,
            number_of_steps=28,
            variable=self.parent.mouse_speed_var,
            progress_color=WINDOW_ACCENT,
            button_color="#60A5FA",
            button_hover_color="#93C5FD",
            command=self._on_mouse_slider_change,
        )
        self.mouse_speed_slider.grid(row=2, column=1, padx=4, pady=6, sticky="ew")

        self.mouse_speed_val_label = ctk.CTkLabel(
            mouse_box,
            text=f"{self.parent.mouse_speed_var.get():.1f}x",
            width=62,
            height=26,
            fg_color=WINDOW_BADGE_BG,
            text_color=WINDOW_BADGE_FG,
            corner_radius=6,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self.mouse_speed_val_label.grid(row=2, column=2, padx=(6, 14), pady=6)

        ctk.CTkLabel(
            mouse_box,
            text="No modifica la sensibilidad física de Windows del streamer.",
            font=ctk.CTkFont(size=11),
            text_color=TEXT_MUTED,
        ).grid(row=3, column=0, columnspan=3, padx=14, pady=(4, 12), sticky="w")

        map_launcher_box = ctk.CTkFrame(
            scroll,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=WINDOW_HOVER,
            corner_radius=12,
        )
        map_launcher_box.grid(row=1, column=0, columnspan=2, padx=6, pady=6, sticky="ew")

        map_info_col = ctk.CTkFrame(map_launcher_box, fg_color="transparent")
        map_info_col.pack(side="left", padx=16, pady=12)

        ctk.CTkLabel(
            map_info_col,
            text="Mapeo de Botones y Límites Individuales",
            font=ctk.CTkFont(size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w")

        self.mapping_summary_label = ctk.CTkLabel(
            map_info_col,
            text="",
            font=ctk.CTkFont(size=12),
            text_color=WINDOW_BADGE_FG,
        )
        self.mapping_summary_label.pack(anchor="w", pady=(2, 0))

        ctk.CTkButton(
            map_launcher_box,
            text="⌨  Configurar Mapeo de Botones",
            width=240,
            height=38,
            corner_radius=8,
            font=ctk.CTkFont(size=13, weight="bold"),
            fg_color=WINDOW_HOVER,
            hover_color=WINDOW_ACCENT,
            command=self._open_mappings_window,
        ).pack(side="right", padx=16, pady=12)

        twitch_box = ctk.CTkFrame(
            scroll,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=12,
        )
        twitch_box.grid(row=2, column=0, padx=6, pady=6, sticky="nsew")
        twitch_box.grid_columnconfigure(0, weight=1)

        tw_accent = ctk.CTkFrame(twitch_box, height=3, fg_color=TWITCH_ACCENT, corner_radius=2)
        tw_accent.grid(row=0, column=0, padx=14, pady=(10, 0), sticky="ew")

        tw_title_row = ctk.CTkFrame(twitch_box, fg_color="transparent")
        tw_title_row.grid(row=1, column=0, padx=14, pady=(8, 6), sticky="ew")

        ctk.CTkLabel(
            tw_title_row,
            text="Twitch",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")

        ctk.CTkLabel(
            tw_title_row,
            text="CHAT IRC",
            font=ctk.CTkFont(size=10, weight="bold"),
            fg_color=TWITCH_BADGE_BG,
            text_color=TWITCH_BADGE_FG,
            corner_radius=5,
            padx=7,
            pady=2,
        ).pack(side="right")

        self.twitch_perm_label = ctk.CTkLabel(
            twitch_box,
            text="Quién puede controlar:",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        )
        self.twitch_perm_label.grid(row=2, column=0, padx=14, pady=(2, 3), sticky="w")

        self.twitch_perm_menu = ctk.CTkOptionMenu(
            twitch_box,
            values=PERMISSION_OPTIONS,
            variable=self.parent.twitch_perm_var,
            height=32,
            corner_radius=8,
            fg_color=BG_SURFACE_ALT,
            button_color=TWITCH_HOVER,
            button_hover_color=TWITCH_ACCENT,
            dropdown_fg_color=BG_SURFACE,
            dropdown_hover_color=BG_HOVER,
            command=lambda _: self._refresh_visibility(),
        )
        self.twitch_perm_menu.grid(row=3, column=0, padx=14, pady=(0, 10), sticky="ew")

        self.twitch_mods_cb = ctk.CTkSwitch(
            twitch_box,
            text="Permitir siempre a moderadores",
            variable=self.parent.twitch_mods_var,
            progress_color=TWITCH_ACCENT,
            font=ctk.CTkFont(size=12),
        )
        self.twitch_mods_cb.grid(row=4, column=0, padx=14, pady=(0, 10), sticky="w")

        ctk.CTkLabel(
            twitch_box,
            text="Usuario exclusivo (opcional, controla él solo):",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).grid(row=5, column=0, padx=14, pady=(2, 3), sticky="w")

        self.twitch_exclusive_entry = ctk.CTkEntry(
            twitch_box,
            textvariable=self.parent.twitch_exclusive_var,
            placeholder_text="Vacío = según permisos de arriba",
            height=32,
            corner_radius=8,
            fg_color=BG_INPUT,
            border_color=BORDER_ACCENT,
        )
        self.twitch_exclusive_entry.grid(row=6, column=0, padx=14, pady=(0, 4), sticky="ew")

        self.twitch_excl_note = ctk.CTkLabel(
            twitch_box,
            text="Modo exclusivo activo: se ignoran permisos generales.",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=WARNING_PILL_FG,
        )

        self._build_limit_grid(
            twitch_box,
            8,
            self.parent.tw_lim_everyone_var,
            self.parent.tw_lim_followers_var,
            self.parent.tw_lim_subs_var,
            self.parent.tw_lim_mods_var,
        )

        self.twitch_mins_frame = ctk.CTkFrame(twitch_box, fg_color="transparent")
        self.twitch_mins_frame.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            self.twitch_mins_frame,
            text="Minutos siguiendo:",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, padx=(0, 8), sticky="w")
        ctk.CTkEntry(
            self.twitch_mins_frame,
            textvariable=self.parent.twitch_mins_var,
            width=75,
            height=30,
            corner_radius=7,
            fg_color=BG_INPUT,
            border_color=BORDER_ACCENT,
            justify="center",
        ).grid(row=0, column=1, sticky="w")

        self.twitch_token_frame = ctk.CTkFrame(twitch_box, fg_color="transparent")
        self.twitch_token_frame.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            self.twitch_token_frame,
            text="Token OAuth Twitch (opcional):",
            font=ctk.CTkFont(size=11),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkEntry(
            self.twitch_token_frame,
            textvariable=self.parent.twitch_token_var,
            placeholder_text="oauth:... (vacío = ruta pública)",
            show="*",
            height=32,
            corner_radius=8,
            fg_color=BG_INPUT,
            border_color=BORDER_ACCENT,
        ).grid(row=1, column=0, pady=(3, 0), sticky="ew")

        tiktok_box = ctk.CTkFrame(
            scroll,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=12,
        )
        tiktok_box.grid(row=2, column=1, padx=6, pady=6, sticky="nsew")
        tiktok_box.grid_columnconfigure(0, weight=1)

        tt_accent = ctk.CTkFrame(tiktok_box, height=3, fg_color=TIKTOK_ACCENT, corner_radius=2)
        tt_accent.grid(row=0, column=0, padx=14, pady=(10, 0), sticky="ew")

        tt_header = ctk.CTkFrame(tiktok_box, fg_color="transparent")
        tt_header.grid(row=1, column=0, padx=14, pady=(8, 4), sticky="ew")
        ctk.CTkLabel(
            tt_header,
            text="TikTok",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")
        ctk.CTkLabel(
            tt_header,
            text="EXPERIMENTAL",
            font=ctk.CTkFont(size=10, weight="bold"),
            text_color=WARNING_PILL_FG,
            fg_color=WARNING_PILL_BG,
            corner_radius=5,
            padx=7,
            pady=2,
        ).pack(side="right")

        exp_banner = ctk.CTkFrame(
            tiktok_box,
            fg_color="#231914",
            border_width=1,
            border_color="#5C3A21",
            corner_radius=8,
        )
        exp_banner.grid(row=2, column=0, padx=14, pady=(2, 8), sticky="ew")

        ctk.CTkLabel(
            exp_banner,
            text="Apartado experimental: puede variar según cambios de TikTok Live.",
            font=ctk.CTkFont(size=11),
            text_color="#FDBA74",
            wraplength=350,
            justify="left",
        ).pack(anchor="w", padx=10, pady=6)

        self.tiktok_perm_label = ctk.CTkLabel(
            tiktok_box,
            text="Quién puede controlar:",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        )
        self.tiktok_perm_label.grid(row=3, column=0, padx=14, pady=(2, 3), sticky="w")

        self.tiktok_perm_menu = ctk.CTkOptionMenu(
            tiktok_box,
            values=PERMISSION_OPTIONS,
            variable=self.parent.tiktok_perm_var,
            height=32,
            corner_radius=8,
            fg_color=BG_SURFACE_ALT,
            button_color=TIKTOK_HOVER,
            button_hover_color=TIKTOK_ACCENT,
            dropdown_fg_color=BG_SURFACE,
            dropdown_hover_color=BG_HOVER,
            command=lambda _: self._refresh_visibility(),
        )
        self.tiktok_perm_menu.grid(row=4, column=0, padx=14, pady=(0, 10), sticky="ew")

        self.tiktok_mods_cb = ctk.CTkSwitch(
            tiktok_box,
            text="Permitir siempre a moderadores",
            variable=self.parent.tiktok_mods_var,
            progress_color=TIKTOK_ACCENT,
            font=ctk.CTkFont(size=12),
        )
        self.tiktok_mods_cb.grid(row=5, column=0, padx=14, pady=(0, 10), sticky="w")

        ctk.CTkLabel(
            tiktok_box,
            text="Usuario exclusivo (opcional, controla él solo):",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).grid(row=6, column=0, padx=14, pady=(2, 3), sticky="w")

        self.tiktok_exclusive_entry = ctk.CTkEntry(
            tiktok_box,
            textvariable=self.parent.tiktok_exclusive_var,
            placeholder_text="@usuario (vacío = según permisos)",
            height=32,
            corner_radius=8,
            fg_color=BG_INPUT,
            border_color=BORDER_ACCENT,
        )
        self.tiktok_exclusive_entry.grid(row=7, column=0, padx=14, pady=(0, 4), sticky="ew")

        self.tiktok_excl_note = ctk.CTkLabel(
            tiktok_box,
            text="Modo exclusivo activo: se ignoran permisos generales.",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=WARNING_PILL_FG,
        )

        self._build_limit_grid(
            tiktok_box,
            9,
            self.parent.tt_lim_everyone_var,
            self.parent.tt_lim_followers_var,
            self.parent.tt_lim_subs_var,
            self.parent.tt_lim_mods_var,
        )

        self.tiktok_mins_frame = ctk.CTkFrame(tiktok_box, fg_color="transparent")
        self.tiktok_mins_frame.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            self.tiktok_mins_frame,
            text="Minutos siguiendo:",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, padx=(0, 8), sticky="w")
        ctk.CTkEntry(
            self.tiktok_mins_frame,
            textvariable=self.parent.tiktok_mins_var,
            width=75,
            height=30,
            corner_radius=7,
            fg_color=BG_INPUT,
            border_color=BORDER_ACCENT,
            justify="center",
        ).grid(row=0, column=1, sticky="w")
        ctk.CTkLabel(
            self.tiktok_mins_frame,
            text="Se mide desde el inicio del directo.",
            font=ctk.CTkFont(size=11),
            text_color=TEXT_MUTED,
        ).grid(row=1, column=0, columnspan=2, pady=(4, 0), sticky="w")

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=2, column=0, padx=20, pady=(8, 14), sticky="ew")

        ctk.CTkLabel(
            footer,
            text="🛡  El streamer conserva control permanente. El chat nunca puede interactuar con esta ventana.",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_MUTED,
        ).pack(side="left")

        ctk.CTkButton(
            footer,
            text="✓ Guardar y Cerrar",
            width=165,
            height=36,
            corner_radius=8,
            font=ctk.CTkFont(size=13, weight="bold"),
            fg_color=SUCCESS_COLOR,
            hover_color=SUCCESS_HOVER,
            text_color="#FFFFFF",
            command=self._on_save_and_close,
        ).pack(side="right")

        self.parent.twitch_exclusive_var.trace_add("write", self._on_exclusive_changed)
        self.parent.tiktok_exclusive_var.trace_add("write", self._on_exclusive_changed)

    def refresh_mapping_summary(self) -> None:
        """Actualiza el resumen de comandos activos mostrado en la tarjeta de acceso."""
        total = len(self.parent.settings.mappings)
        preview = ", ".join(list(self.parent.settings.mappings.keys())[:8])
        if total > 8:
            preview += "..."
        self.mapping_summary_label.configure(text=f"{total} comandos activos ({preview})")

    def _open_mappings_window(self) -> None:
        """Abre o enfoca la subventana de mapeo individual de botones."""
        if self.mappings_window is not None and self.mappings_window.winfo_exists():
            self.mappings_window.lift()
            self.mappings_window.focus()
            return
        self.mappings_window = MappingsWindow(self, self.parent)

    def _on_exclusive_changed(self, *_args) -> None:
        """Reacciona cuando se escribe o borra un usuario exclusivo."""
        if self.winfo_exists():
            self._refresh_visibility()

    def _on_mouse_slider_change(self, _value: float) -> None:
        """Sincroniza en tiempo real los deslizadores de distancia y velocidad de ratón."""
        self.mouse_dist_val_label.configure(text=f"{int(round(self.parent.mouse_dist_var.get()))} px")
        self.mouse_speed_val_label.configure(text=f"{self.parent.mouse_speed_var.get():.1f}x")
        self.parent._sync_settings()

    def _refresh_visibility(self) -> None:
        """Muestra u oculta opciones dependientes (turnos, usuario exclusivo, OAuth)."""
        if self.parent.yield_var.get():
            self.yield_banner.configure(fg_color=WARNING_PILL_BG)
            self.yield_desc_label.configure(
                text="Modo por Turnos activo: el chat se pausa al detectar que mueves el ratón o pulsas teclas.",
                text_color=WARNING_PILL_FG,
            )
            self.yield_secs_frame.grid(row=3, column=0, padx=14, pady=(0, 12), sticky="w")
        else:
            self.yield_banner.configure(fg_color=SUCCESS_PILL_BG)
            self.yield_desc_label.configure(
                text="Modo Caos activo: streamer y chat juegan simultáneamente.",
                text_color=SUCCESS_PILL_FG,
            )
            self.yield_secs_frame.grid_remove()

        tw_excl = bool(self.parent.twitch_exclusive_var.get().strip())
        if tw_excl:
            self.twitch_perm_menu.configure(state="disabled")
            self.twitch_perm_label.configure(text_color=TEXT_MUTED)
            self.twitch_excl_note.grid(row=7, column=0, padx=14, pady=(0, 6), sticky="w")
            self.twitch_mins_frame.grid_remove()
            self.twitch_token_frame.grid_remove()
        else:
            self.twitch_perm_menu.configure(state="normal")
            self.twitch_perm_label.configure(text_color=TEXT_SECONDARY)
            self.twitch_excl_note.grid_remove()
            tw_val = self.parent.twitch_perm_var.get()
            if tw_val == "Seguidores (+X min)":
                self.twitch_mins_frame.grid(row=9, column=0, padx=14, pady=(0, 10), sticky="ew")
            else:
                self.twitch_mins_frame.grid_remove()
            if tw_val in ("Seguidores", "Seguidores (+X min)"):
                self.twitch_token_frame.grid(row=10, column=0, padx=14, pady=(0, 14), sticky="ew")
            else:
                self.twitch_token_frame.grid_remove()

        tt_excl = bool(self.parent.tiktok_exclusive_var.get().strip())
        if tt_excl:
            self.tiktok_perm_menu.configure(state="disabled")
            self.tiktok_perm_label.configure(text_color=TEXT_MUTED)
            self.tiktok_excl_note.grid(row=8, column=0, padx=14, pady=(0, 6), sticky="w")
            self.tiktok_mins_frame.grid_remove()
        else:
            self.tiktok_perm_menu.configure(state="normal")
            self.tiktok_perm_label.configure(text_color=TEXT_SECONDARY)
            self.tiktok_excl_note.grid_remove()
            tt_val = self.parent.tiktok_perm_var.get()
            if tt_val == "Seguidores (+X min)":
                self.tiktok_mins_frame.grid(row=10, column=0, padx=14, pady=(0, 14), sticky="ew")
            else:
                self.tiktok_mins_frame.grid_remove()

    def _on_save_and_close(self) -> None:
        """Persiste todos los ajustes en disco y cierra la ventana."""
        self.parent._save_config(notify=True)
        self._on_close()

    def _on_close(self) -> None:
        """Cierra cualquier subventana abierta y libera el foco modal."""
        if self.mappings_window is not None and self.mappings_window.winfo_exists():
            self.mappings_window._on_close()
        self.parent.protected_hwnds.discard(self.win_hwnd)
        self.parent.settings_window = None
        self.grab_release()
        self.destroy()


class StreamControllerApp(ctk.CTk):
    """Ventana principal de la aplicación y punto de coordinación de la interfaz."""

    def __init__(self):
        super().__init__()
        self.title("Chat Game Controller - Twitch & TikTok")
        self.geometry("940x740")
        self.minsize(820, 620)
        self.configure(fg_color=BG_ROOT)

        self.update_idletasks()
        self.own_hwnd = int(ctypes.windll.user32.GetAncestor(self.winfo_id(), 2) or self.winfo_id())
        self.protected_hwnds: set[int] = {self.own_hwnd}

        self.ui_queue: queue.Queue = queue.Queue()
        self.settings = load_saved_settings()
        self.engine = AsyncEngine(self.ui_queue, self.settings, self.protected_hwnds)
        self.settings_window: SettingsWindow | None = None
        self.window_map: dict[str, int] = {}

        # Variables reactivas vinculadas a los controles de la interfaz
        self.twitch_channel_var = ctk.StringVar(value=self.settings.twitch_channel)
        self.twitch_enabled_var = ctk.BooleanVar(value=self.settings.twitch_enabled)
        self.tiktok_user_var = ctk.StringVar(value=self.settings.tiktok_user)
        self.tiktok_enabled_var = ctk.BooleanVar(value=self.settings.tiktok_enabled)

        self.bg_var = ctk.BooleanVar(value=self.settings.allow_background)
        self.yield_var = ctk.BooleanVar(value=self.settings.yield_to_streamer)
        self.yield_secs_var = ctk.StringVar(value=str(self.settings.yield_seconds))
        self.mouse_dist_var = ctk.DoubleVar(value=float(self.settings.mouse_distance))
        self.mouse_speed_var = ctk.DoubleVar(value=float(self.settings.mouse_speed))

        self.twitch_perm_var = ctk.StringVar(value=self.settings.twitch_permission)
        self.twitch_mins_var = ctk.StringVar(value=str(self.settings.twitch_min_minutes))
        self.twitch_token_var = ctk.StringVar(value=self.settings.twitch_oauth_token)
        self.twitch_mods_var = ctk.BooleanVar(value=self.settings.twitch_allow_mods)
        self.twitch_exclusive_var = ctk.StringVar(value=self.settings.twitch_exclusive_user)
        self.tw_lim_everyone_var = ctk.StringVar(value=str(self.settings.twitch_limit_everyone))
        self.tw_lim_followers_var = ctk.StringVar(value=str(self.settings.twitch_limit_followers))
        self.tw_lim_subs_var = ctk.StringVar(value=str(self.settings.twitch_limit_subs))
        self.tw_lim_mods_var = ctk.StringVar(value=str(self.settings.twitch_limit_mods))

        self.tiktok_perm_var = ctk.StringVar(value=self.settings.tiktok_permission)
        self.tiktok_mins_var = ctk.StringVar(value=str(self.settings.tiktok_min_minutes))
        self.tiktok_mods_var = ctk.BooleanVar(value=self.settings.tiktok_allow_mods)
        self.tiktok_exclusive_var = ctk.StringVar(value=self.settings.tiktok_exclusive_user)
        self.tt_lim_everyone_var = ctk.StringVar(value=str(self.settings.tiktok_limit_everyone))
        self.tt_lim_followers_var = ctk.StringVar(value=str(self.settings.tiktok_limit_followers))
        self.tt_lim_subs_var = ctk.StringVar(value=str(self.settings.tiktok_limit_subs))
        self.tt_lim_mods_var = ctk.StringVar(value=str(self.settings.tiktok_limit_mods))

        self._build_ui()
        self._bind_live_settings()
        self._refresh_platform_toggle_visuals()
        self._refresh_windows()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(50, self._poll_queue)

    def _build_ui(self) -> None:
        """Ensambla el panel principal: cabecera, tarjetas de origen, controles y consola."""
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(4, weight=1)

        top_bar = ctk.CTkFrame(self, fg_color="transparent")
        top_bar.grid(row=0, column=0, padx=20, pady=(16, 8), sticky="ew")

        brand_left = ctk.CTkFrame(top_bar, fg_color="transparent")
        brand_left.pack(side="left")

        logo_badge = ctk.CTkFrame(
            brand_left,
            fg_color=WINDOW_BADGE_BG,
            border_width=1,
            border_color="#2563EB",
            corner_radius=10,
        )
        logo_badge.pack(side="left", padx=(0, 12))

        ctk.CTkLabel(
            logo_badge,
            text="🎮",
            font=ctk.CTkFont(size=20),
            padx=10,
            pady=6,
        ).pack()

        title_col = ctk.CTkFrame(brand_left, fg_color="transparent")
        title_col.pack(side="left")

        ctk.CTkLabel(
            title_col,
            text="Chat Game Controller",
            font=ctk.CTkFont(size=20, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w")

        ctk.CTkLabel(
            title_col,
            text="Control interactivo en tiempo real para Twitch & TikTok Live",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).pack(anchor="w")

        self.settings_btn = ctk.CTkButton(
            top_bar,
            text="⚙  Ajustes",
            width=116,
            height=36,
            corner_radius=9,
            font=ctk.CTkFont(size=13, weight="bold"),
            fg_color=WINDOW_BADGE_BG,
            hover_color="#1E3A8A",
            border_width=1,
            border_color=WINDOW_ACCENT,
            text_color=WINDOW_BADGE_FG,
            command=self._open_settings,
        )
        self.settings_btn.pack(side="right", pady=4)

        self.save_btn = ctk.CTkButton(
            top_bar,
            text="💾  Guardar",
            width=114,
            height=36,
            corner_radius=9,
            font=ctk.CTkFont(size=13, weight="bold"),
            fg_color=BG_SURFACE,
            hover_color=BG_HOVER,
            border_width=1,
            border_color=BORDER_ACCENT,
            text_color=TEXT_PRIMARY,
            command=lambda: self._save_config(notify=True),
        )
        self.save_btn.pack(side="right", padx=(0, 8), pady=4)

        sources_grid = ctk.CTkFrame(self, fg_color="transparent")
        sources_grid.grid(row=1, column=0, padx=20, pady=4, sticky="ew")
        sources_grid.grid_columnconfigure((0, 1, 2), weight=1)

        tw_card = ctk.CTkFrame(
            sources_grid,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=12,
        )
        tw_card.grid(row=0, column=0, padx=(0, 6), sticky="nsew")
        tw_card.grid_columnconfigure(0, weight=1)

        ctk.CTkFrame(tw_card, height=3, fg_color=TWITCH_ACCENT, corner_radius=2).grid(
            row=0, column=0, padx=12, pady=(10, 0), sticky="ew"
        )

        tw_label_row = ctk.CTkFrame(tw_card, fg_color="transparent")
        tw_label_row.grid(row=1, column=0, padx=12, pady=(8, 6), sticky="ew")
        ctk.CTkLabel(
            tw_label_row,
            text="Canal de Twitch",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")
        self.twitch_toggle_btn = ctk.CTkButton(
            tw_label_row,
            text="ACTIVO",
            width=74,
            height=22,
            corner_radius=11,
            font=ctk.CTkFont(size=10, weight="bold"),
            command=self._toggle_twitch_platform,
        )
        self.twitch_toggle_btn.pack(side="right")

        self.twitch_entry = ctk.CTkEntry(
            tw_card,
            textvariable=self.twitch_channel_var,
            placeholder_text="Ej: hugona",
            height=34,
            corner_radius=8,
            fg_color=BG_INPUT,
            border_color=BORDER_ACCENT,
        )
        self.twitch_entry.grid(row=2, column=0, padx=12, pady=(0, 12), sticky="ew")

        tt_card = ctk.CTkFrame(
            sources_grid,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=12,
        )
        tt_card.grid(row=0, column=1, padx=6, sticky="nsew")
        tt_card.grid_columnconfigure(0, weight=1)

        ctk.CTkFrame(tt_card, height=3, fg_color=TIKTOK_ACCENT, corner_radius=2).grid(
            row=0, column=0, padx=12, pady=(10, 0), sticky="ew"
        )

        tt_label_row = ctk.CTkFrame(tt_card, fg_color="transparent")
        tt_label_row.grid(row=1, column=0, padx=12, pady=(8, 6), sticky="ew")
        ctk.CTkLabel(
            tt_label_row,
            text="Usuario de TikTok",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")
        self.tiktok_toggle_btn = ctk.CTkButton(
            tt_label_row,
            text="ACTIVO",
            width=74,
            height=22,
            corner_radius=11,
            font=ctk.CTkFont(size=10, weight="bold"),
            command=self._toggle_tiktok_platform,
        )
        self.tiktok_toggle_btn.pack(side="right")

        self.tiktok_entry = ctk.CTkEntry(
            tt_card,
            textvariable=self.tiktok_user_var,
            placeholder_text="@usuario (vacío = omitir)",
            height=34,
            corner_radius=8,
            fg_color=BG_INPUT,
            border_color=BORDER_ACCENT,
        )
        self.tiktok_entry.grid(row=2, column=0, padx=12, pady=(0, 12), sticky="ew")

        win_card = ctk.CTkFrame(
            sources_grid,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=12,
        )
        win_card.grid(row=0, column=2, padx=(6, 0), sticky="nsew")
        win_card.grid_columnconfigure(0, weight=1)

        ctk.CTkFrame(win_card, height=3, fg_color=WINDOW_ACCENT, corner_radius=2).grid(
            row=0, column=0, padx=12, pady=(10, 0), sticky="ew"
        )

        win_label_row = ctk.CTkFrame(win_card, fg_color="transparent")
        win_label_row.grid(row=1, column=0, padx=12, pady=(8, 6), sticky="ew")
        ctk.CTkLabel(
            win_label_row,
            text="Ventana Objetivo",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")
        ctk.CTkLabel(
            win_label_row,
            text="APP",
            font=ctk.CTkFont(size=9, weight="bold"),
            fg_color=WINDOW_BADGE_BG,
            text_color=WINDOW_BADGE_FG,
            corner_radius=5,
            padx=6,
            pady=2,
        ).pack(side="right")

        win_select_frame = ctk.CTkFrame(win_card, fg_color="transparent")
        win_select_frame.grid(row=2, column=0, padx=12, pady=(0, 12), sticky="ew")
        win_select_frame.grid_columnconfigure(0, weight=1)

        self.window_combo = ctk.CTkComboBox(
            win_select_frame,
            values=[NO_WINDOW_LABEL],
            state="readonly",
            height=34,
            corner_radius=8,
            fg_color=BG_INPUT,
            border_color=BORDER_ACCENT,
            button_color=WINDOW_HOVER,
            button_hover_color=WINDOW_ACCENT,
            dropdown_fg_color=BG_SURFACE,
            dropdown_hover_color=BG_HOVER,
            command=self._on_window_selected,
        )
        self.window_combo.set(NO_WINDOW_LABEL)
        self.window_combo.grid(row=0, column=0, sticky="ew")

        self.refresh_win_btn = ctk.CTkButton(
            win_select_frame,
            text="↻",
            width=34,
            height=34,
            corner_radius=8,
            font=ctk.CTkFont(size=15, weight="bold"),
            fg_color=BG_SURFACE_ALT,
            hover_color=BG_HOVER,
            border_width=1,
            border_color=BORDER_ACCENT,
            command=self._refresh_windows,
        )
        self.refresh_win_btn.grid(row=0, column=1, padx=(6, 0))

        control_frame = ctk.CTkFrame(
            self,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=12,
        )
        control_frame.grid(row=2, column=0, padx=20, pady=6, sticky="ew")
        control_frame.grid_columnconfigure(0, weight=1)

        buttons_row = ctk.CTkFrame(control_frame, fg_color="transparent")
        buttons_row.grid(row=0, column=0, padx=14, pady=(12, 10), sticky="ew")

        self.start_btn = ctk.CTkButton(
            buttons_row,
            text="▶  Iniciar",
            fg_color=SUCCESS_COLOR,
            hover_color=SUCCESS_HOVER,
            text_color="#FFFFFF",
            width=128,
            height=36,
            corner_radius=8,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._on_start,
        )
        self.start_btn.pack(side="left", padx=(0, 8))

        self.stop_btn = ctk.CTkButton(
            buttons_row,
            text="■  Detener",
            fg_color=DANGER_COLOR,
            hover_color=DANGER_HOVER,
            text_color="#FFFFFF",
            width=128,
            height=36,
            corner_radius=8,
            font=ctk.CTkFont(size=13, weight="bold"),
            state="disabled",
            command=self._on_stop,
        )
        self.stop_btn.pack(side="left", padx=(0, 8))

        self.pause_btn = ctk.CTkButton(
            buttons_row,
            text="⏸  Pausar / Reanudar (F12)",
            fg_color=WARNING_COLOR,
            hover_color=WARNING_HOVER,
            text_color="#FFFFFF",
            width=205,
            height=36,
            corner_radius=8,
            font=ctk.CTkFont(size=13, weight="bold"),
            state="disabled",
            command=self.engine.toggle_pause,
        )
        self.pause_btn.pack(side="left")

        self.status_pill = ctk.CTkFrame(
            buttons_row,
            fg_color=NEUTRAL_PILL_BG,
            border_width=1,
            border_color=BORDER_ACCENT,
            corner_radius=18,
        )
        self.status_pill.pack(side="right")

        self.status_label = ctk.CTkLabel(
            self.status_pill,
            text="●  DETENIDO",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=NEUTRAL_PILL_FG,
            padx=14,
            pady=5,
        )
        self.status_label.pack()

        ctk.CTkFrame(control_frame, height=1, fg_color=BORDER_SUBTLE).grid(
            row=1, column=0, padx=14, sticky="ew"
        )

        self.bg_checkbox = ctk.CTkCheckBox(
            control_frame,
            text="Reenfocar automáticamente si la ventana está en segundo plano (nunca sobre esta app)",
            variable=self.bg_var,
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
            fg_color=WINDOW_ACCENT,
            hover_color=WINDOW_HOVER,
            border_color=BORDER_ACCENT,
            checkbox_width=18,
            checkbox_height=18,
        )
        self.bg_checkbox.grid(row=2, column=0, padx=14, pady=(9, 11), sticky="w")

        test_frame = ctk.CTkFrame(
            self,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=12,
        )
        test_frame.grid(row=3, column=0, padx=20, pady=4, sticky="ew")

        ctk.CTkLabel(
            test_frame,
            text="⚡ Prueba rápida (2s):",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_SECONDARY,
        ).pack(side="left", padx=(14, 10), pady=10)

        for cmd_name in ["w", "w3", "a", "s", "d", "salto", "izq", "der", "m1"]:
            btn = ctk.CTkButton(
                test_frame,
                text=cmd_name.upper(),
                width=52,
                height=30,
                corner_radius=7,
                font=ctk.CTkFont(family="Consolas", size=12, weight="bold"),
                fg_color=BG_SURFACE_ALT,
                hover_color=WINDOW_HOVER,
                border_width=1,
                border_color=BORDER_ACCENT,
                text_color=TEXT_PRIMARY,
                command=lambda c=cmd_name: self._on_quick_test(c),
            )
            btn.pack(side="left", padx=3, pady=10)

        log_frame = ctk.CTkFrame(
            self,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=12,
        )
        log_frame.grid(row=4, column=0, padx=20, pady=(6, 16), sticky="nsew")
        log_frame.grid_columnconfigure(0, weight=1)
        log_frame.grid_rowconfigure(1, weight=1)

        header_frame = ctk.CTkFrame(log_frame, fg_color="transparent")
        header_frame.grid(row=0, column=0, padx=14, pady=(10, 6), sticky="ew")

        self.commands_header_label = ctk.CTkLabel(
            header_frame,
            text="",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        )
        self.commands_header_label.pack(side="left")
        self.refresh_commands_display()

        ctk.CTkButton(
            header_frame,
            text="Limpiar",
            width=76,
            height=26,
            corner_radius=6,
            font=ctk.CTkFont(size=11, weight="bold"),
            fg_color=BG_SURFACE_ALT,
            hover_color=BG_HOVER,
            border_width=1,
            border_color=BORDER_ACCENT,
            text_color=TEXT_SECONDARY,
            command=self._clear_logs,
        ).pack(side="right")

        self.log_box = ctk.CTkTextbox(
            log_frame,
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#0B0E14",
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=8,
            text_color="#E2E8F0",
            state="disabled",
            wrap="word",
        )
        self.log_box.grid(row=1, column=0, padx=12, pady=(0, 12), sticky="nsew")
        self._configure_log_tags()

    def _configure_log_tags(self) -> None:
        """Define los estilos de color por categoría para la consola de eventos."""
        tb = self.log_box._textbox
        tb.tag_config("twitch", foreground="#C084FC")
        tb.tag_config("tiktok", foreground="#FB7185")
        tb.tag_config("cmd_ok", foreground="#34D399")
        tb.tag_config("cmd_skip", foreground="#FBBF24")
        tb.tag_config("sys_info", foreground="#38BDF8")
        tb.tag_config("sys_warn", foreground="#F87171")
        tb.tag_config("sys_test", foreground="#A78BFA")

    def _classify_log_line(self, line: str) -> str | None:
        """Asigna la etiqueta de color correspondiente según el prefijo del mensaje."""
        if "[AVISO]" in line or "[ERROR]" in line:
            return "sys_warn"
        if "[OMITIDO" in line or "-> En espera:" in line:
            return "cmd_skip"
        if "[COMANDO" in line:
            return "cmd_ok"
        if line.startswith("[TWITCH]"):
            return "twitch"
        if line.startswith("[TIKTOK]"):
            return "tiktok"
        if line.startswith("[PRUEBA]"):
            return "sys_test"
        if line.startswith(("[SISTEMA]", "[TURNO]", "[VENTANA]", "[CONFIG]")):
            return "sys_info"
        return None

    def refresh_commands_display(self) -> None:
        """Actualiza la lista de comandos activos sobre el panel de registro."""
        comandos_txt = ", ".join(self.settings.mappings.keys())
        self.commands_header_label.configure(text=f"Comandos activos (+N, ej: w3):  {comandos_txt}")

    def _toggle_twitch_platform(self) -> None:
        """Activa o silencia la escucha de Twitch en caliente."""
        new_state = not self.twitch_enabled_var.get()
        self.twitch_enabled_var.set(new_state)
        self._sync_settings()
        self._refresh_platform_toggle_visuals()
        if self.engine.running:
            estado = "habilitado" if new_state else "deshabilitado"
            self._append_log(f"[TWITCH] Chat {estado} en vivo.")

    def _toggle_tiktok_platform(self) -> None:
        """Activa o silencia la escucha de TikTok Live en caliente."""
        new_state = not self.tiktok_enabled_var.get()
        self.tiktok_enabled_var.set(new_state)
        self._sync_settings()
        self._refresh_platform_toggle_visuals()
        if self.engine.running:
            estado = "habilitado" if new_state else "deshabilitado"
            self._append_log(f"[TIKTOK] Chat {estado} en vivo.")

    def _refresh_platform_toggle_visuals(self) -> None:
        """Actualiza las píldoras ACTIVO / OFF de Twitch y TikTok."""
        if self.twitch_enabled_var.get():
            self.twitch_toggle_btn.configure(
                text="ACTIVO",
                fg_color=SUCCESS_COLOR,
                hover_color=SUCCESS_HOVER,
                text_color="#FFFFFF",
            )
            if not self.engine.running:
                self.twitch_entry.configure(state="normal")
        else:
            self.twitch_toggle_btn.configure(
                text="OFF",
                fg_color=BG_SURFACE_ALT,
                hover_color=BG_HOVER,
                text_color=TEXT_MUTED,
            )

        if self.tiktok_enabled_var.get():
            self.tiktok_toggle_btn.configure(
                text="ACTIVO",
                fg_color=SUCCESS_COLOR,
                hover_color=SUCCESS_HOVER,
                text_color="#FFFFFF",
            )
            if not self.engine.running:
                self.tiktok_entry.configure(state="normal")
        else:
            self.tiktok_toggle_btn.configure(
                text="OFF",
                fg_color=BG_SURFACE_ALT,
                hover_color=BG_HOVER,
                text_color=TEXT_MUTED,
            )

    def _open_settings(self) -> None:
        """Abre o enfoca la ventana de Ajustes avanzados."""
        if self.settings_window is not None and self.settings_window.winfo_exists():
            self.settings_window.lift()
            self.settings_window.focus()
            return
        self.settings_window = SettingsWindow(self)

    def _bind_live_settings(self) -> None:
        """Suscribe todas las variables Tkinter para sincronizarlas al instante."""
        vars_to_trace = [
            self.twitch_channel_var,
            self.twitch_enabled_var,
            self.tiktok_user_var,
            self.tiktok_enabled_var,
            self.bg_var,
            self.yield_var,
            self.yield_secs_var,
            self.twitch_perm_var,
            self.twitch_mins_var,
            self.twitch_token_var,
            self.twitch_mods_var,
            self.twitch_exclusive_var,
            self.tw_lim_everyone_var,
            self.tw_lim_followers_var,
            self.tw_lim_subs_var,
            self.tw_lim_mods_var,
            self.tiktok_perm_var,
            self.tiktok_mins_var,
            self.tiktok_mods_var,
            self.tiktok_exclusive_var,
            self.tt_lim_everyone_var,
            self.tt_lim_followers_var,
            self.tt_lim_subs_var,
            self.tt_lim_mods_var,
        ]
        for var in vars_to_trace:
            var.trace_add("write", lambda *_: self._sync_settings())

    def _parse_positive_int(self, var: ctk.StringVar, default: int) -> int:
        """Convierte un StringVar numérico acotándolo al rango [1, 100]."""
        try:
            val = int(var.get().strip())
            return max(1, min(100, val))
        except ValueError:
            return default

    def _sync_settings(self) -> None:
        """Vuelca el estado de las variables de interfaz al objeto ``RuntimeSettings``."""
        self.settings.twitch_channel = self.twitch_channel_var.get().strip()
        self.settings.twitch_enabled = self.twitch_enabled_var.get()
        self.settings.tiktok_user = self.tiktok_user_var.get().strip()
        self.settings.tiktok_enabled = self.tiktok_enabled_var.get()

        self.settings.allow_background = self.bg_var.get()
        self.settings.yield_to_streamer = self.yield_var.get()
        self.settings.mouse_distance = max(5, min(600, int(round(self.mouse_dist_var.get()))))
        self.settings.mouse_speed = max(0.1, min(5.0, float(self.mouse_speed_var.get())))

        self.settings.twitch_permission = self.twitch_perm_var.get()
        self.settings.twitch_oauth_token = self.twitch_token_var.get().strip()
        self.settings.twitch_allow_mods = self.twitch_mods_var.get()
        self.settings.twitch_exclusive_user = self.twitch_exclusive_var.get().strip()
        self.settings.twitch_limit_everyone = self._parse_positive_int(self.tw_lim_everyone_var, 3)
        self.settings.twitch_limit_followers = self._parse_positive_int(self.tw_lim_followers_var, 5)
        self.settings.twitch_limit_subs = self._parse_positive_int(self.tw_lim_subs_var, 10)
        self.settings.twitch_limit_mods = self._parse_positive_int(self.tw_lim_mods_var, 15)

        self.settings.tiktok_permission = self.tiktok_perm_var.get()
        self.settings.tiktok_allow_mods = self.tiktok_mods_var.get()
        self.settings.tiktok_exclusive_user = self.tiktok_exclusive_var.get().strip()
        self.settings.tiktok_limit_everyone = self._parse_positive_int(self.tt_lim_everyone_var, 3)
        self.settings.tiktok_limit_followers = self._parse_positive_int(self.tt_lim_followers_var, 5)
        self.settings.tiktok_limit_subs = self._parse_positive_int(self.tt_lim_subs_var, 10)
        self.settings.tiktok_limit_mods = self._parse_positive_int(self.tt_lim_mods_var, 15)

        try:
            self.settings.yield_seconds = max(0.5, float(self.yield_secs_var.get().replace(",", ".")))
        except ValueError:
            self.settings.yield_seconds = 4.0

        try:
            self.settings.twitch_min_minutes = max(0.0, float(self.twitch_mins_var.get().replace(",", ".")))
        except ValueError:
            self.settings.twitch_min_minutes = 0.0

        try:
            self.settings.tiktok_min_minutes = max(0.0, float(self.tiktok_mins_var.get().replace(",", ".")))
        except ValueError:
            self.settings.tiktok_min_minutes = 0.0

    def _save_config(self, notify: bool = False) -> None:
        """Sincroniza y guarda la configuración en disco."""
        self._sync_settings()
        ok, info = save_settings_to_disk(self.settings)
        if notify:
            if ok:
                self._append_log("[CONFIG] Configuración, usuarios y mapeo guardados correctamente.")
            else:
                self._append_log(f"[ERROR] No se pudo guardar la configuración: {info}")

    def _refresh_windows(self) -> None:
        """Refresca el desplegable con las ventanas abiertas del sistema."""
        current = self.window_combo.get()
        self.window_map = get_open_windows(exclude_hwnds=self.protected_hwnds)
        options = [NO_WINDOW_LABEL] + list(self.window_map.keys())
        self.window_combo.configure(values=options)
        if current in self.window_map:
            self.window_combo.set(current)
            self.engine.update_target_window(self.window_map[current], current)
        else:
            self.window_combo.set(NO_WINDOW_LABEL)

    def _on_window_selected(self, selected: str) -> None:
        """Notifica al motor la nueva ventana seleccionada en el desplegable."""
        hwnd = self.window_map.get(selected, 0)
        self.engine.update_target_window(hwnd, selected)
        if hwnd and self.engine.running:
            self._append_log(f"[VENTANA] Objetivo cambiado a: '{selected}'")

    def _on_start(self) -> None:
        """Valida la ventana objetivo y arranca el motor de escucha y control."""
        selected_title = self.window_combo.get()
        target_hwnd = self.window_map.get(selected_title, 0)
        if not target_hwnd or selected_title == NO_WINDOW_LABEL or is_own_process_window(target_hwnd):
            self._append_log("[AVISO] Selecciona una ventana externa válida antes de pulsar 'Iniciar'.")
            return

        self._sync_settings()
        self.engine.start(target_hwnd=target_hwnd, target_title=selected_title)
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.pause_btn.configure(state="normal")
        self.twitch_entry.configure(state="disabled")
        self.tiktok_entry.configure(state="disabled")

    def _on_stop(self) -> None:
        """Detiene el motor asíncrono y deshabilita los controles activos."""
        self.engine.stop()
        self.stop_btn.configure(state="disabled")
        self.pause_btn.configure(state="disabled")

    def _on_quick_test(self, action: str) -> None:
        """Dispara un comando de prueba local con retardo de 2 segundos."""
        if not self.engine.running:
            self._append_log("[AVISO] Pulsa 'Iniciar' antes de lanzar una prueba.")
            return
        self.engine.trigger_test(action)

    def _clear_logs(self) -> None:
        """Limpia todo el historial visible de la consola."""
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _append_log_lines(self, lines: list[str]) -> None:
        """Inserta un lote de líneas coloreadas en el cuadro de texto y recorta el exceso."""
        if not lines:
            return
        tb = self.log_box._textbox
        self.log_box.configure(state="normal")
        for line in lines:
            tag = self._classify_log_line(line)
            if tag:
                tb.insert("end", line + "\n", (tag,))
            else:
                tb.insert("end", line + "\n")
        line_count = int(self.log_box.index("end-1c").split(".")[0])
        if line_count > MAX_LOG_LINES:
            self.log_box.delete("1.0", f"{line_count - MAX_LOG_LINES}.0")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _append_log(self, text: str) -> None:
        """Añade una única línea al registro."""
        self._append_log_lines([text])

    def _update_status(self, status: str) -> None:
        """Actualiza la píldora de estado y restaura los botones al detenerse."""
        pill_styles = {
            "ACTIVO": (SUCCESS_PILL_BG, SUCCESS_COLOR, SUCCESS_PILL_FG),
            "PAUSADO": (WARNING_PILL_BG, WARNING_COLOR, WARNING_PILL_FG),
            "DETENIDO": (NEUTRAL_PILL_BG, BORDER_ACCENT, NEUTRAL_PILL_FG),
        }
        bg, border, fg = pill_styles.get(status, (NEUTRAL_PILL_BG, BORDER_ACCENT, TEXT_PRIMARY))
        self.status_pill.configure(fg_color=bg, border_color=border)
        self.status_label.configure(text=f"●  {status}", text_color=fg)
        if status == "DETENIDO":
            self.start_btn.configure(state="normal")
            self.stop_btn.configure(state="disabled")
            self.pause_btn.configure(state="disabled")
            self.twitch_entry.configure(state="normal")
            self.tiktok_entry.configure(state="normal")

    def _poll_queue(self) -> None:
        """Drena mensajes pendientes desde el hilo del motor cada 50 ms."""
        log_batch: list[str] = []
        latest_status: str | None = None
        for _ in range(120):
            try:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "log":
                    log_batch.append(payload)
                elif kind == "status":
                    latest_status = payload
            except queue.Empty:
                break
        if log_batch:
            self._append_log_lines(log_batch)
        if latest_status is not None:
            self._update_status(latest_status)
        self.after(50, self._poll_queue)

    def _on_close(self) -> None:
        """Guarda la configuración y detiene el motor antes de cerrar la ventana."""
        self._save_config(notify=False)
        self.engine.stop()
        self.destroy()


if __name__ == "__main__":
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    app = StreamControllerApp()
    app.mainloop()