"""
matrix_motor.py - Gemeinsame Grundlage fuer Skripte, die die LED-Matrix
UND den ESP32-Schrittmotor steuern.

Stellt bereit:
    create_matrix()   -> RGBMatrix mit unseren Panel-Einstellungen (2x 64x64 = 128x64)
    create_motor()    -> Esp32Motor (noch nicht verbunden), Passwort aus MOTOR_PASSWORD
    load_font(name)   -> BDF-Schrift aus dem Ordner fonts/
    Color             -> Farbe fuer Text und Linien (graphics.Color)
    graphics          -> DrawText, DrawLine, DrawCircle

Beispiel:
    from matrix_motor import create_matrix, create_motor, load_font, Color, graphics

    matrix = create_matrix()
    canvas = matrix.CreateFrameCanvas()
    font = load_font("6x10.bdf")

    with create_motor() as motor:
        graphics.DrawText(canvas, font, 2, 12, Color(255, 255, 0), "Los!")
        canvas = matrix.SwapOnVSync(canvas)
        motor.rotate_degrees(90)

Wichtig: Skripte mit ./start.sh starten (Matrix braucht root, Motor braucht
das Passwort aus der Umgebung). Siehe README.md.
"""

import os
import sys

from esp32_motor import Esp32Motor

try:
    from rgbmatrix import RGBMatrix, RGBMatrixOptions, graphics
except ImportError:
    print("Python-Modul 'rgbmatrix' nicht gefunden.")
    print("Es muss einmalig installiert werden, siehe README.md (Abschnitt 'Einrichten').")
    sys.exit(1)

Color = graphics.Color

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(HERE, "fonts")

# Bluetooth-Adresse des ESP32 (siehe MAIN-context.md, Kapitel 5)
ESP32_MAC = "E4:65:B8:82:F7:CE"


# ---------------------------------------------------------------- Matrix

def create_matrix(brightness: int = 60, **overrides) -> RGBMatrix:
    """
    Erstellt die Matrix mit denselben Einstellungen wie plaza-info:
    2 Panels 64x64 hintereinander = 128 x 64 Pixel.

    Einzelne Einstellungen ueberschreiben, z.B.:
        create_matrix(brightness=100, gpio_slowdown=5)
    """
    if os.geteuid() != 0:
        print("Die LED-Matrix braucht root-Rechte.")
        print("Skript bitte so starten:  ./start.sh <skript.py>")
        sys.exit(1)

    options = RGBMatrixOptions()
    options.rows = 64
    options.cols = 64
    options.chain_length = 2
    options.parallel = 1
    options.hardware_mapping = "regular"
    options.gpio_slowdown = 4
    options.disable_hardware_pulsing = True
    options.brightness = brightness
    # Nicht auf den Benutzer 'daemon' wechseln: sonst kann die Bluetooth-
    # Verbindung nach einem Abbruch eventuell nicht neu aufgebaut werden.
    options.drop_privileges = False

    for name, value in overrides.items():
        setattr(options, name, value)

    return RGBMatrix(options=options)


def load_font(name: str = "6x10.bdf") -> graphics.Font:
    """Laedt eine Schrift aus fonts/ (oder einen vollstaendigen Pfad)."""
    path = name if os.path.isabs(name) else os.path.join(FONT_DIR, name)
    if not os.path.exists(path):
        raise FileNotFoundError(f"Schrift nicht gefunden: {path}")
    font = graphics.Font()
    font.LoadFont(path)
    return font


# ---------------------------------------------------------------- Motor

def create_motor(**kwargs) -> Esp32Motor:
    """
    Erstellt das Motor-Objekt (verbindet noch nicht).
    Am besten mit 'with create_motor() as motor:' verwenden,
    dann wird automatisch verbunden, angemeldet und am Ende getrennt.
    """
    password = os.environ.get("MOTOR_PASSWORD")
    if not password:
        print("Kein Passwort gefunden (Umgebungsvariable MOTOR_PASSWORD).")
        print("Skript bitte mit ./start.sh starten, nicht direkt mit 'sudo python3'.")
        sys.exit(1)
    return Esp32Motor(ESP32_MAC, password=password, **kwargs)
