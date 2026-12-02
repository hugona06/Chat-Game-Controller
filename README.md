# 🎮 Chat Game Controller (Twitch & TikTok Live)

Aplicación de escritorio para Windows desarrollada en Python que permite a los espectadores de **Twitch** y **TikTok Live** controlar cualquier juego o ventana mediante comandos en el chat en tiempo real.

---

## ✨ Características principales

- **Soporte dual simultáneo:** Escucha el chat de Twitch (conexión IRC anónima sin necesidad de configurar bots) y directos de TikTok Live de forma independiente o combinada, pudiendo activar/silenciar cada plataforma en vivo.
- **Protección total para el streamer:**
  - **Boton del pánico (`F12`):** Pausa o reanuda la ejecución al instante y suelta todas las teclas/botones activos.
  - **Modo por Turnos y Modo Caos:** Si esta activado el modo por turnos, detecta automáticamente cuándo mueves el ratón o pulsas una tecla física para cederte el control durante unos segundos mientras lo manejas (es configurable), si esta desactivado, permite jugar simultáneamente con el chat.
  - **Aislamiento de ventana:** Nunca envía entradas sobre la propia aplicación ni sobre ventanas de ajustes, evitando que el chat modifique tu configuración.
- **Sistema anti-spam por canales:** Cada comando dispone de su propia cola asíncrona con un tope de **4 segundos** acumulados y **1 segundo** de enfriamiento tras saturación, evitando que el spam en una tecla bloquee el resto de controles.
- **Mapeo personalizado y captura directa:** Vincula cualquier palabra del chat a teclas del teclado, clics de ratón (incluidos botones laterales `X1` y `X2`) o movimientos suaves de cámara (`izq`, `der`, `up`, `down`).
- **Permisos y límites por rango:** Filtra quién puede enviar comandos (_Todo el mundo_, _Seguidores_, _Seguidores con +X minutos_, _Suscriptores_, _Moderadores_ o _Usuario exclusivo_) y define cuántas repeticiones seguidas (ej. `w3`, `salto 5`) permite cada rango o cada tecla individualmente.

---

## 📋 Requisitos

- **Sistema operativo:** Windows 10 / Windows 11 (utiliza la API nativa Win32 y DirectInput).
- **Python:** 3.10 o superior (si se ejecuta desde código fuente).

---

## 🚀 Instalación y ejecución desde código fuente

1. **Clona el repositorio:**

   ```bash
   git clone https://github.com/hugona06/chat-game-controller.git
   cd chat-game-controller
   ```

2. **Crea un entorno virtual e instala las dependencias:**

   ```bash
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```

3. **Ejecuta la aplicación:**
   ```bash
   python StreamController.py
   ```

---

## 🎯 Guía rápida de uso

1. **Configura tus canales:** Introduce tu nombre de canal de Twitch y/o tu `@usuario` de TikTok Live en las tarjetas superiores.
2. **Selecciona la ventana objetivo:** Abre tu juego, pulsa el botón de refresco (`↻`) junto a _Ventana Objetivo_ y selecciónalo en el desplegable.
3. **Pulsa `Iniciar`:** La tag de estado cambiará a `● ACTIVO`, asegúrate de que el juego esté en primer plano (o activa la casilla de auto-reenfoque), si no la entrada del chat no funcionara.
4. **Prueba rápida:** Usa los botones `W`, `W3`, `SALTO`, `M1`, etc. para simular comandos localmente (tienen un retardo de 2 segundos para darte tiempo a volver al juego).

> **Nota sobre juegos ejecutados como Administrador:** Por seguridad de Windows (UIPI), si un juego se ejecuta con privilegios elevados, deberás abrir **Chat Game Controller** también con _Clic derecho → Ejecutar como administrador_ para que reciba las pulsaciones.

---

## 📦 Generar ejecutable independiente (`.exe`)

Para compilar la aplicación en un único archivo ejecutable sin requerir Python instalado:

```bash
pip install pyinstaller
pyinstaller --noconfirm --onefile --windowed --name "ChatGameController" --collect-all customtkinter --collect-all TikTokLive --hidden-import pydirectinput --hidden-import websockets StreamController.py
```

El ejecutable final se generará en `dist/ChatGameController.exe`. Al abrirlo y pulsar **Guardar**, creará automáticamente su propio archivo `stream_controller_config.json` en la misma carpeta.

---

## 📁 Estructura del proyecto

```text
chat-game-controller/
├── StreamController.py      # Código fuente completo (interfaz, motor asyncio y capa Win32)
├── requirements.txt         # Dependencias de Python necesarias
└── README.md                # Documentación del proyecto
```

---

## ⚠️ Aviso

La integración con **TikTok Live** depende de protocolos no oficiales (`TikTokLive`) y puede verse afectada por cambios internos de la plataforma.
