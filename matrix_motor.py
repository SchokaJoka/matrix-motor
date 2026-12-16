"""
matrix_motor.py - Shared base for scripts that control the LED matrix
AND the ESP32 stepper motor.

Provides:
    create_matrix()   -> RGBMatrix with our panel settings (2x 64x64 = 128x64)
    create_motor()    -> Esp32Motor (not connected yet), password from MOTOR_PASSWORD
    load_font(name)   -> BDF font from the fonts/ folder
    Color             -> color for text and lines (graphics.Color)
    graphics          -> DrawText, DrawLine, DrawCircle

Example:
    from matrix_motor import create_matrix, create_motor, load_font, Color, graphics

    matrix = create_matrix()
    canvas = matrix.CreateFrameCanvas()
    font = load_font("6x10.bdf")

    with create_motor() as motor:
        graphics.DrawText(canvas, font, 2, 12, Color(255, 255, 0), "Go!")
        canvas = matrix.SwapOnVSync(canvas)
        motor.rotate_degrees(90)

Important: start scripts with ./start.sh (the matrix needs root, the motor
needs the password from the environment). See README.md.
"""

import os
import sys

from esp32_motor import Esp32Motor

try:
    from rgbmatrix import RGBMatrix, RGBMatrixOptions, graphics
except ImportError:
    print("Python module 'rgbmatrix' not found.")
    print("It has to be installed once, see README.md (section 'Setup').")
    sys.exit(1)

Color = graphics.Color

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(HERE, "fonts")

# Bluetooth address of the ESP32 (see MAIN-context.md, chapter 5)
ESP32_MAC = "E4:65:B8:82:F7:CE"


# ---------------------------------------------------------------- Matrix

def create_matrix(brightness: int = 60, **overrides) -> RGBMatrix:
    """
    Creates the matrix with the same settings as plaza-info:
    2 panels 64x64 chained = 128 x 64 pixels.

    Override single settings, e.g.:
        create_matrix(brightness=100, gpio_slowdown=5)
    """
    if os.geteuid() != 0:
        print("The LED matrix needs root privileges.")
        print("Please start the script like this:  ./start.sh <script.py>")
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
    # Do not switch to the 'daemon' user: otherwise the Bluetooth connection
    # may not be re-established after it drops.
    options.drop_privileges = False

    for name, value in overrides.items():
        setattr(options, name, value)

    return RGBMatrix(options=options)


def load_font(name: str = "6x10.bdf") -> graphics.Font:
    """Loads a font from fonts/ (or a full path)."""
    path = name if os.path.isabs(name) else os.path.join(FONT_DIR, name)
    if not os.path.exists(path):
        raise FileNotFoundError(f"Font not found: {path}")
    font = graphics.Font()
    font.LoadFont(path)
    return font


# ---------------------------------------------------------------- Motor

def create_motor(**kwargs) -> Esp32Motor:
    """
    Creates the motor object (does not connect yet).
    Best used as 'with create_motor() as motor:', which connects,
    logs in and disconnects at the end automatically.
    """
    password = os.environ.get("MOTOR_PASSWORD")
    if not password:
        print("No password found (environment variable MOTOR_PASSWORD).")
        print("Please start the script with ./start.sh, not directly with 'sudo python3'.")
        sys.exit(1)
    return Esp32Motor(ESP32_MAC, password=password, **kwargs)
