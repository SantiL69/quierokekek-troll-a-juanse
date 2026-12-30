"""
Ruleta de video — pop-ups múltiples con efecto DVD y transparencia.

El programa arranca SIN ventana. Escucha los clics del mouse en cualquier
parte de la pantalla (detección global). Cuando se cumple la condición de
config.ini, decodifica el video desde base64 y abre VARIOS pop-ups a la vez
(cantidad configurable con `popups`), cada uno en una parte distinta de la
pantalla, como ventanas flotantes SIN barra de título que rebotan por los
bordes estilo salvapantallas de DVD. El resto de la pantalla queda visible.
Los pop-ups SIEMPRE quedan en primer plano, sobre cualquier programa o
ventana (fullscreen o borderless), y opcionalmente son semi-transparentes.
El audio se reproduce en un solo pop-up (para no superponer varias pistas).

Cuando los videos terminan, el programa se cierra (sin tecla ESC).
La fuente del video se define en config.ini (archivo_base64) y solo se lee.

Uso:
    py ruleta_video.py          # modo normal (escucha clics globalmente)
    py ruleta_video.py --test   # prueba decodificación y audio, sin ventana
"""

import base64
import configparser
import ctypes
import multiprocessing
import os
import random
import sys
import tempfile
import threading
import wave
from ctypes import wintypes
from pathlib import Path

import av
import cv2
import numpy as np
import pygame
from pynput import mouse

# En modo ventana (--noconsole) sys.stdout/stderr pueden ser None; los
# redirigimos a devnull para que print() no rompa. Así el .exe corre SIN
# ventana de consola y los mensajes quedan invisibles (no molestan).
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

if getattr(sys, "frozen", False):
    # Ejecutando como .exe empaquetado: buscar config/base64 junto al ejecutable,
    # para que el usuario pueda editarlos sin recompilar.
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    # Ejecutando como script: usar la carpeta del script.
    BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.ini"

DEFAULTS = {
    "cada_n_clics": "100",
    "modo": "deterministico",
    "ancho_video": "320",
    "velocidad": "6",
    "transparencia": "255",  # 255 = opaco; 0-254 = semi-transparente
    "archivo_base64": "maradona_base64.txt",
    "popups": "5",           # cuántos pop-ups salen a la vez
}


def resolve_base64_path(nombre):
    """Resuelve la ruta del archivo base64: absoluta se usa tal cual,
    relativa se busca junto al script. Solo se LEE, nunca se modifica."""
    p = Path(nombre)
    return p if p.is_absolute() else BASE_DIR / p


# ---------------------------------------------------------------------------
# Helpers de Windows (ctypes): pop-up sin bordes, siempre arriba, con alfa.
# Se degradan con elegancia si algo falla: el video se reproduce igual.
# ---------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
user32.SetWindowLongW.restype = ctypes.c_long
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_uint]
user32.SetWindowPos.restype = wintypes.BOOL
user32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, ctypes.c_uint,
                                              ctypes.c_uint, ctypes.c_uint]
user32.SetLayeredWindowAttributes.restype = wintypes.BOOL

GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
HWND_TOPMOST = -1


def _desktop_size():
    return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def _prepare_popup(hwnd, x, y, vw, vh, transparencia):
    """Sin barra de título/bordes, siempre arriba, y con alfa si se pide."""
    try:
        style = user32.GetWindowLongW(hwnd, GWL_STYLE)
        quitar = (0x000C0000 | 0x00040000 | 0x00080000 |
                  0x00020000 | 0x00010000)  # título|resize|menú|min|max
        user32.SetWindowLongW(hwnd, GWL_STYLE, style & ~quitar)
        user32.SetWindowPos(hwnd, HWND_TOPMOST, x, y, vw, vh,
                            SWP_NOACTIVATE | SWP_FRAMECHANGED)
        if transparencia < 255:
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_LAYERED)
            user32.SetLayeredWindowAttributes(hwnd, 0, transparencia, LWA_ALPHA)
    except Exception:
        pass  # si falla, el pop-up se ve con borde/título pero funciona


def _move_popup(hwnd, x, y):
    """Mueve la ventana Y reafirma que quede siempre en primer plano (TOPMOST).

    Sin SWP_NOZORDER, el insertAfter=HWND_TOPMOST reordena la ventana al frente
    en cada llamada, así aunque otro programa intente traerse al frente, el
    pop-up del video queda superpuesto. SWP_NOACTIVATE evita robar el foco.
    """
    try:
        user32.SetWindowPos(hwnd, HWND_TOPMOST, x, y, 0, 0,
                            SWP_NOSIZE | SWP_NOACTIVATE)
    except Exception:
        pass


def load_config():
    """Lee config.ini; usa valores por defecto para lo que falte."""
    cfg = configparser.ConfigParser()
    cfg.read_dict({"ruleta": DEFAULTS})
    if CONFIG_FILE.exists():
        cfg.read(CONFIG_FILE, encoding="utf-8")
    return (
        cfg.getint("ruleta", "cada_n_clics"),
        cfg.get("ruleta", "modo").strip().lower(),
        cfg.getint("ruleta", "ancho_video"),
        cfg.getint("ruleta", "velocidad"),
        cfg.getint("ruleta", "transparencia"),
        cfg.get("ruleta", "archivo_base64").strip(),
        cfg.getint("ruleta", "popups"),
    )


def decode_base64_to_temp(base64_path):
    """Decodifica el archivo base64 (solo lectura) a un MP4 temporal."""
    data = Path(base64_path).read_bytes()  # solo se lee, nunca se modifica
    video = base64.b64decode(data)
    if video[4:8] != b"ftyp":  # firma de contenedor MP4
        raise ValueError("El base64 no corresponde a un archivo MP4 válido")
    fd, path = tempfile.mkstemp(suffix=".mp4", prefix="ruleta_")
    with os.fdopen(fd, "wb") as f:
        f.write(video)
    return path


def extract_audio_to_wav(mp4_path):
    """Extrae la pista de audio del MP4 a un WAV temporal (None si no hay)."""
    fd, wav_path = tempfile.mkstemp(suffix=".wav", prefix="ruleta_")
    os.close(fd)
    container = av.open(mp4_path)
    streams = [s for s in container.streams if s.type == "audio"]
    if not streams:
        container.close()
        os.remove(wav_path)
        return None
    resampler = av.AudioResampler(format="s16", layout="stereo", rate=44100)
    with wave.open(wav_path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        for frame in container.decode(streams[0]):
            for resampled in resampler.resample(frame):
                arr = resampled.to_ndarray()
                # (canales, muestras) -> interleado; o ya interleado -> aplanar
                pcm = arr.T.reshape(-1) if arr.ndim == 2 and arr.shape[0] == 2 else arr.reshape(-1)
                w.writeframes(np.ascontiguousarray(pcm, dtype=np.int16).tobytes())
    container.close()
    return wav_path


def play_video(mp4_path, wav_path, ancho, velocidad, transparencia,
               indice=0, total=1, con_audio=True):
    """Reproduce el video como pop-up flotante que rebota por el escritorio.

    indice/total dispersan el pop-up inicial en una parte distinta de la
    pantalla (todos arranca a la vez, en zonas diferentes). con_audio controla
    si este pop-up reproduce el audio (solo uno debe hacerlo).
    """
    cap = cv2.VideoCapture(mp4_path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
    src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    cap.release()

    escala = ancho / src_w
    vw, vh = max(1, int(src_w * escala)), max(1, int(src_h * escala))

    desk_w, desk_h = _desktop_size()
    vw, vh = min(vw, desk_w - 1), min(vh, desk_h - 1)

    pygame.init()
    screen = pygame.display.set_mode((vw, vh))  # ventana pequeña, NO fullscreen
    hwnd = pygame.display.get_wm_info().get("window")

    # Posición inicial: dispersa por índice para que cada pop-up arranque en
    # una zona distinta (todos salen al mismo tiempo, en partes diferentes).
    max_x = max(0, desk_w - vw)
    max_y = max(0, desk_h - vh)
    if total > 1:
        fx = (indice + 0.5) / total                      # reparte horizontalmente
        fy = (indice * 0.6180339887) % 1.0               # dispersión vertical áurea
        x = int(max_x * fx)
        y = int(max_y * fy)
    else:
        x = random.randint(0, max_x)
        y = random.randint(0, max_y)
    x = max(0, min(x, max_x))
    y = max(0, min(y, max_y))
    vx = random.choice([velocidad, -velocidad])
    vy = random.choice([velocidad, -velocidad])

    if hwnd:
        _prepare_popup(hwnd, x, y, vw, vh, transparencia)

    # Audio solo en el pop-up designado (evita varias pistas superpuestas)
    audio_ok = False
    if con_audio and wav_path and os.path.getsize(wav_path) > 44:
        try:
            pygame.mixer.init()
            pygame.mixer.music.load(wav_path)
            pygame.mixer.music.play()
            audio_ok = True
        except pygame.error:
            audio_ok = False

    clock = pygame.time.Clock()
    cap = cv2.VideoCapture(mp4_path)
    salir = False
    try:
        while not salir:
            for event in pygame.event.get():
                # Solo se cierra si la ventana se cierra por el sistema operativo.
                # (Sin tecla ESC: el video corre hasta el final.)
                if event.type == pygame.QUIT:
                    salir = True
                    break
            if salir:
                break

            ok, frame = cap.read()
            if not ok:
                break  # video terminado -> se cierra este pop-up

            # Rebote contra los bordes del escritorio
            x += vx
            y += vy
            if x <= 0 or x + vw >= desk_w:
                vx = -vx
            if y <= 0 or y + vh >= desk_h:
                vy = -vy
            x = max(0, min(x, desk_w - vw))
            y = max(0, min(y, desk_h - vh))

            if hwnd:
                _move_popup(hwnd, x, y)

            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            surf = pygame.image.frombuffer(rgb.tobytes(), (src_w, src_h), "RGB").copy()
            if (vw, vh) != (src_w, src_h):
                surf = pygame.transform.scale(surf, (vw, vh))

            screen.fill((0, 0, 0))
            screen.blit(surf, (0, 0))
            pygame.display.flip()
            clock.tick(fps)
    finally:
        cap.release()
        if audio_ok:
            pygame.mixer.music.stop()
        pygame.quit()


def run_test():
    """Modo --test: verifica decodificación de video y audio sin abrir nada."""
    _, _, _, _, _, archivo, popups = load_config()
    base64_path = resolve_base64_path(archivo)
    if not base64_path.exists():
        sys.exit(f"No existe el archivo base64: {base64_path}")
    mp4 = decode_base64_to_temp(base64_path)
    cap = cv2.VideoCapture(mp4)
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    fps = cap.get(cv2.CAP_PROP_FPS)
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    ok, _ = cap.read()
    cap.release()
    print(f"VIDEO: {w}x{h} @ {fps:.2f} fps, {n} frames (~{n / fps:.1f}s), decode: {'OK' if ok else 'FALLO'}")
    print(f"POPUPS configurados: {popups}")
    wav = extract_audio_to_wav(mp4)
    if wav and os.path.getsize(wav) > 44:
        dur = (os.path.getsize(wav) - 44) / 4 / 44100
        print(f"AUDIO: WAV válido, ~{dur:.1f}s")
    else:
        print("AUDIO: no se pudo extraer (los pop-ups se reproducirían sin sonido)")
    os.remove(mp4)
    if wav:
        os.remove(wav)
    print("PRUEBA OK")


def main():
    n_clics, modo, ancho, velocidad, transparencia, archivo, popups = load_config()
    base64_path = resolve_base64_path(archivo)
    if not base64_path.exists():
        sys.exit(f"No existe el archivo base64 '{archivo}' (buscado en {base64_path})")
    if n_clics < 1:
        sys.exit("cada_n_clics debe ser al menos 1")
    if popups < 1:
        sys.exit("popups debe ser al menos 1")

    print("=" * 60)
    print("RULETA DE VIDEO — escuchando clics (sin ventana)")
    if modo == "aleatorio":
        print(f"  Cada clic tiene probabilidad 1/{n_clics} de disparar el video.")
    else:
        print(f"  El video aparece en el clic número {n_clics} (y múltiplos).")
    print(f"  Se abrirán {popups} pop-ups de {ancho}px simultáneamente,")
    print(f"  en distintas partes de la pantalla. Rebote {velocidad}px/frame, "
         f"transparencia {transparencia}/255.")
    print(f"  Fuente base64: {archivo}  (solo lectura)")
    print("  Los videos se reproducen hasta el final y luego el programa se cierra.")
    print("=" * 60)

    trigger = threading.Event()
    estado = {"clics": 0}

    def on_click(x, y, button, pressed):
        if not pressed or button != mouse.Button.left:
            return  # solo clic izquierdo (press), evita menús de derecha
        estado["clics"] += 1
        c = estado["clics"]
        if modo == "aleatorio":
            disparar = random.random() < 1.0 / n_clics
        else:
            disparar = (c % n_clics == 0)
        if c % 25 == 0:
            print(f"  ... {c} clics acumulados")
        if disparar:
            print(f">>> ¡DISPARO en el clic {c}! Abriendo {popups} pop-ups...")
            trigger.set()

    listener = mouse.Listener(on_click=on_click)
    listener.start()
    trigger.wait()  # el programa queda "sin interfaz" hasta el disparo
    listener.stop()

    mp4 = decode_base64_to_temp(base64_path)
    wav = extract_audio_to_wav(mp4)

    # Un proceso por pop-up: cada ventana de pygame necesita su propio proceso.
    # Todos arrancan a la vez; solo el primero (indice 0) reproduce el audio.
    procs = []
    for i in range(popups):
        p = multiprocessing.Process(
            target=play_video,
            args=(mp4, wav, ancho, velocidad, transparencia, i, popups, i == 0),
        )
        p.start()
        procs.append(p)
    for p in procs:
        p.join()

    # Limpieza de los archivos temporales (solo después de que cierren todos)
    try:
        os.remove(mp4)
        if wav:
            os.remove(wav)
    except OSError:
        pass
    print(f"{popups} videos terminados. Cerrando el programa.")


if __name__ == "__main__":
    # Multiprocessing en Windows usa "spawn": cada proceso hijo re-importa este
    # módulo. La guarda evita que los hijos ejecuten main() (solo el padre).
    if "--test" in sys.argv:
        run_test()
    else:
        multiprocessing.freeze_support()
        main()