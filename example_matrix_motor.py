"""
example_matrix_motor.py - Matrix and motor together.

The motor runs a small program. Meanwhile the LED matrix (128 x 64) shows:
  left panel:  name of the move, angle, speed and a progress bar
  right panel: a pointer that turns along with the motor shaft

The progress comes from the ESP32 (STATUS -> 'BUSY <remaining steps>'),
between two polls the movement is estimated for a smooth display.

Limit switches: If the switch in the direction of travel is pressed or the
ESP32 stops the move there, the matrix shows "Limit switch left/right" and
the program ends.

Start:     ./start.sh example_matrix_motor.py
Abort:     Ctrl+C (motor is stopped, matrix cleared)
"""

import logging
import math
import sys
import time

from esp32_motor import MotorAuthError, MotorError, MotorLimitError, MotorTimeoutError
from matrix_motor import Color, create_matrix, create_motor, graphics, load_font

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s",
                    datefmt="%H:%M:%S")

# Sequence: (angle in degrees, speed in rpm, color, name)
# Positive angle = right (clockwise). Speed: 7.5 to 250 rpm.
PROGRAM = [
    (90,   60, Color(255, 200, 0),   "Right"),
    (-90,  60, Color(0, 200, 255),   "Left"),
    (360,  75, Color(0, 255, 80),    "1 turn"),
    (-180, 30, Color(255, 60, 200),  "Slow"),
]

STATUS_INTERVAL = 0.25   # seconds between two STATUS polls
FPS = 30

WHITE = Color(255, 255, 255)
GRAY = Color(60, 60, 60)
RED = Color(255, 0, 0)
ORANGE = Color(255, 120, 0)


# ---------------------------------------------------------------- Display

class Display:
    """Wraps the matrix, the drawing canvas and the fonts."""

    def __init__(self):
        self.matrix = create_matrix(brightness=60)
        self.canvas = self.matrix.CreateFrameCanvas()
        self.font_large = load_font("7x13B.bdf")
        self.font = load_font("6x10.bdf")
        self.font_small = load_font("4x6.bdf")

    def show(self):
        # Show the finished image. SwapOnVSync returns the next free canvas.
        self.canvas = self.matrix.SwapOnVSync(self.canvas)

    def message(self, line1, line2="", color=WHITE):
        self.canvas.Clear()
        graphics.DrawText(self.canvas, self.font_large, 4, 28, color, line1)
        graphics.DrawText(self.canvas, self.font, 4, 44, WHITE, line2)
        self.show()

    def move(self, name, color, angle, rpm, progress, shaft_angle):
        """Draws one frame during a move."""
        c = self.canvas
        c.Clear()

        # --- left panel (x 0..63): text and progress bar
        graphics.DrawText(c, self.font_large, 2, 13, color, name)
        graphics.DrawText(c, self.font, 2, 28, WHITE, f"{angle:+d}°")
        graphics.DrawText(c, self.font, 2, 40, WHITE, f"{rpm} rpm")

        x0, x1, y0, y1 = 2, 61, 50, 58
        graphics.DrawLine(c, x0, y0, x1, y0, GRAY)
        graphics.DrawLine(c, x0, y1, x1, y1, GRAY)
        graphics.DrawLine(c, x0, y0, x0, y1, GRAY)
        graphics.DrawLine(c, x1, y0, x1, y1, GRAY)
        width = round((x1 - x0 - 2) * progress)
        for y in range(y0 + 1, y1):
            if width > 0:
                graphics.DrawLine(c, x0 + 1, y, x0 + width, y, color)

        # --- right panel (x 64..127): pointer like the motor shaft
        self._pointer(shaft_angle, color)
        self.show()

    def _pointer(self, shaft_angle, color):
        c = self.canvas
        mx, my, r = 96, 32, 28
        graphics.DrawCircle(c, mx, my, r + 1, GRAY)
        for deg in (0, 90, 180, 270):           # tick marks
            a = math.radians(deg)
            graphics.DrawLine(c,
                              round(mx + (r - 3) * math.sin(a)), round(my - (r - 3) * math.cos(a)),
                              round(mx + r * math.sin(a)), round(my - r * math.cos(a)), WHITE)
        # 0 degrees = up, positive = clockwise (like 'right' on the motor)
        a = math.radians(shaft_angle)
        graphics.DrawLine(c, mx, my,
                          round(mx + (r - 4) * math.sin(a)), round(my - (r - 4) * math.cos(a)),
                          color)
        graphics.DrawCircle(c, mx, my, 2, color)

    def clear(self):
        self.matrix.Clear()


# ---------------------------------------------------------------- Sequence

def move_with_display(motor, display, angle, rpm, color, name, shaft_angle):
    """
    Starts a move without blocking and draws the display meanwhile.
    Returns the new angle of the motor shaft.
    """
    steps = round(abs(angle) / 360 * motor.steps_per_rev)
    if steps == 0:
        return shaft_angle
    speed_us = motor.rpm_to_speed_us(rpm)
    step_duration = 2 * speed_us / 1_000_000        # seconds per step
    direction = 1 if angle > 0 else -1
    deg_per_step = 360 / motor.steps_per_rev

    motor.move("right" if angle > 0 else "left", steps, speed_us, wait=False)

    start = time.monotonic()
    timeout = start + steps * step_duration + 5
    done_real = 0               # steps according to the last STATUS answer
    poll_time = start           # time of that answer
    next_poll = start + STATUS_INTERVAL

    while True:
        now = time.monotonic()

        if now >= next_poll:
            status = motor.status()
            poll_time = time.monotonic()
            next_poll = poll_time + STATUS_INTERVAL
            if status["limit"]:
                # Stopped at a limit switch on the way: set the pointer to the
                # last known position, then pass the error on
                stopped_at = shaft_angle + direction * done_real * deg_per_step
                display.move(name, color, angle, rpm, done_real / steps, stopped_at)
                raise MotorLimitError(status["limit"],
                                      f"Move stopped at limit switch {status['limit']}")
            if not status["busy"]:
                break
            done_real = steps - status["remaining"]
            if now > timeout:
                raise MotorTimeoutError("Motor did not finish the move in time")

        # Estimate between polls so the pointer moves smoothly
        estimated = done_real + (time.monotonic() - poll_time) / step_duration
        done = min(estimated, steps)

        display.move(name, color, angle, rpm,
                     progress=done / steps,
                     shaft_angle=shaft_angle + direction * done * deg_per_step)
        time.sleep(1 / FPS)

    new_angle = shaft_angle + direction * steps * deg_per_step
    display.move(name, color, angle, rpm, 1.0, new_angle)
    return new_angle


def main():
    display = Display()
    display.message("Connecting", "Bluetooth ...", Color(0, 120, 255))

    motor = create_motor()
    try:
        motor.connect()
    except MotorAuthError as e:
        print(f"Login failed: {e}")
        display.message("Password", "wrong", RED)
        time.sleep(5)
        display.clear()
        return 1
    except MotorError as e:
        print(f"No connection: {e}")
        display.message("BT error", "ESP32 on?", RED)
        time.sleep(5)
        display.clear()
        return 1

    try:
        display.message("Connected", "", Color(0, 255, 80))
        time.sleep(1)

        shaft_angle = 0.0
        for angle, rpm, color, name in PROGRAM:
            print(f"{name}: {angle:+d} degrees at {rpm} rpm")
            shaft_angle = move_with_display(motor, display, angle, rpm,
                                            color, name, shaft_angle)
            time.sleep(0.7)

        display.message("Done!", "", Color(0, 255, 80))
        time.sleep(3)
        return 0

    except KeyboardInterrupt:
        print("\nAborted with Ctrl+C.")
        return 0
    except MotorLimitError as e:
        # Either the move was never started (switch already pressed)
        # or it stopped at the switch on the way. End the program.
        print(f"Limit switch {e.side}: {e}")
        display.message("Limit switch", e.side, ORANGE)
        time.sleep(5)
        return 1
    except MotorError as e:
        print(f"Motor error: {e}")
        display.message("Error", str(e)[:10], RED)
        time.sleep(5)
        return 1
    finally:
        # Always: stop the motor, disconnect, turn off the matrix
        try:
            if motor.is_connected:
                motor.stop()
        except MotorError:
            pass
        motor.close()
        display.clear()


if __name__ == "__main__":
    sys.exit(main())
