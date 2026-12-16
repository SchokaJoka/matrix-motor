"""
remote_control.py - Drive the motor with the keyboard, via a web page.

Controls (browser):
  Hold arrow left / right   -> motor moves, release -> stop
  Arrow up / down           -> faster / slower (also while moving)
  Keys 1 ... 9              -> pick a speed level directly (higher ones only via arrow up)
  On a phone: the two big buttons and the speed slider

The LED matrix shows direction, speed level and both limit switches.

Start:     ./start.sh remote_control.py          (port 8080)
           ./start.sh remote_control.py 80       (other port)
Then open in the browser: http://PiMen5.local:8080
Quit:      Ctrl+C

How smooth driving works:
  While a key is held, the Pi sends short move chunks (SEQ) and keeps about
  LEAD_S seconds of movement queued on the ESP32. The ESP32 plays the chunks
  back to back without gaps. On release or direction change the Pi sends
  STOP, which discards the queue immediately. If nothing arrives from the
  web page anymore (tab closed, Wi-Fi lost), the queue runs out and the motor
  stops after at most INPUT_VALID_S + LEAD_S.
"""

import json
import logging
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from esp32_motor import MotorAuthError, MotorError, MotorLimitError
from matrix_motor import Color, create_matrix, create_motor, graphics, load_font

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("remote_control")

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# --- Motor settings
# Speed levels as half period in us (smaller = faster).
# The web page only sends the level and reads the number of levels from the Pi.
# Level 9 = 150 rpm, level 12 = 250 rpm (full step, 200 steps/rev).
LEVELS_US = [20000, 10000, 6000, 4000, 3000, 2200, 1700, 1300, 1000, 850, 700, 600]
START_LEVEL = 5           # 1 ... len(LEVELS_US)
STEPS_PER_REV = 200

# Ramp-up: from standstill the motor starts at most at RAMP_START_US and gets
# faster by RAMP_FACTOR per chunk until the target speed is reached. Without
# this it loses steps at high speed and only hums.
RAMP_START_US = 1000
RAMP_FACTOR = 0.85
CHUNK_S = 0.08            # duration of one queued move chunk
LEAD_S = 0.25             # at most this much movement is queued on the ESP32
INPUT_VALID_S = 0.4       # web page repeats every 0.15 s; after this a key counts as released
POLL_S = 0.5              # how often the limit switches are polled

# --- Matrix
WIDTH, HEIGHT = 128, 64
FPS = 30

WHITE = Color(255, 255, 255)
GRAY = Color(70, 70, 70)
CYAN = Color(0, 200, 255)
ORANGE = Color(255, 140, 0)
RED = Color(255, 30, 30)
GREEN = Color(0, 220, 80)


# ---------------------------------------------------------------- Control

class RemoteControl:
    """
    Receives the keys from the web page and drives the motor in its own
    thread. The web page and the matrix only read the state.
    """

    def __init__(self):
        self.motor = create_motor()
        self.lock = threading.Lock()
        # Input from the web page
        self.direction = 0         # -1 left, 0 stop, 1 right
        self.level = START_LEVEL   # 1 ... len(LEVELS_US)
        self.input_until = 0.0
        # State for the display
        self.moving = 0            # direction the motor is actually moving in
        self.blocked = 0           # direction in which a limit switch is in the way
        self.limits = {"left": None, "right": None}
        self.connected = False
        self.error = ""

    # --- called by the web page

    def set_input(self, direction: int, level: int = None) -> None:
        with self.lock:
            self.direction = max(-1, min(1, int(direction)))
            if level is not None:
                self.level = max(1, min(len(LEVELS_US), int(level)))
            self.input_until = time.monotonic() + INPUT_VALID_S if self.direction else 0.0

    def to_dict(self) -> dict:
        with self.lock:
            speed_us = LEVELS_US[self.level - 1]
            steps_per_s = 1_000_000 / (2 * speed_us)
            return {
                "moving": self.moving,
                "level": self.level,
                "levels": len(LEVELS_US),
                "speed_us": speed_us,
                "steps_per_s": round(steps_per_s),
                "rpm": round(steps_per_s * 60 / STEPS_PER_REV, 1),
                "blocked": self.blocked,
                "limits": self.limits,
                "motor_connected": self.connected,
                "motor_error": self.error,
            }

    # --- Motor thread

    def _requested(self):
        with self.lock:
            speed_us = LEVELS_US[self.level - 1]
            if time.monotonic() > self.input_until:
                return 0, speed_us
            return self.direction, speed_us

    def _connect(self, stop_event: threading.Event) -> bool:
        try:
            self.motor.connect()
            with self.lock:
                self.connected, self.error = True, ""
            return True
        except MotorAuthError as e:
            # Do not retry, otherwise the ESP32 locks the login
            with self.lock:
                self.connected, self.error = False, f"Login failed: {e}"
            log.error(self.error)
            stop_event.set()
            return False
        except MotorError as e:
            with self.lock:
                self.connected, self.error = False, str(e)
            stop_event.wait(3)
            return False

    def loop(self, stop_event: threading.Event) -> None:
        active = 0               # direction chunks are currently sent in
        queued_until = 0.0       # roughly when the sent chunks run out
        current_us = RAMP_START_US  # speed of the last sent chunk (for the ramp)
        blocked = 0
        next_poll = 0.0

        while not stop_event.is_set():
            if not self.motor.is_connected:
                active, blocked = 0, 0
                if not self._connect(stop_event):
                    continue

            try:
                direction, speed = self._requested()
                now = time.monotonic()

                # Only drive towards a limit switch again after the key was
                # released once or the direction changed.
                if direction == blocked:
                    direction = 0
                elif direction != 0:
                    blocked = 0

                # Release or direction change: stop immediately, discard the queue
                if direction != active:
                    if active != 0:
                        self.motor.stop()
                    active = direction
                    queued_until = now

                # Top up the queue on the ESP32. A new speed applies from the
                # next chunk on, so after at most LEAD_S.
                if active != 0 and queued_until - now < LEAD_S:
                    if queued_until <= now:
                        # Motor stands (start or queue ran empty): start slowly
                        current_us = max(speed, RAMP_START_US)
                    elif speed < current_us:
                        # getting faster: step by step (ramp)
                        current_us = max(speed, round(current_us * RAMP_FACTOR))
                    else:
                        current_us = speed      # getting slower: immediately
                    steps = max(1, round(CHUNK_S * 1_000_000 / (2 * current_us)))
                    side = "right" if active > 0 else "left"
                    self.motor.move_sequence([(side, steps, current_us)], wait=False)
                    queued_until = max(queued_until, now) + steps * 2 * current_us / 1_000_000

                if now >= next_poll:
                    limits = self.motor.limits()
                    next_poll = now + POLL_S
                    with self.lock:
                        self.limits = limits

                with self.lock:
                    self.moving = active
                    self.blocked = blocked
                    self.connected, self.error = True, ""

            except MotorLimitError as e:
                log.info("Limit switch %s reached", e.side)
                blocked = 1 if e.side == "right" else -1
                active = 0
                with self.lock:
                    self.moving = 0
                    self.blocked = blocked
                    self.limits[e.side] = True
            except MotorError as e:
                log.warning("Motor: %s", e)
                active = 0
                with self.lock:
                    self.moving = 0
                    self.connected = self.motor.is_connected
                    self.error = str(e)

            stop_event.wait(0.02)

    def shutdown(self) -> None:
        try:
            if self.motor.is_connected:
                self.motor.stop()
        except MotorError:
            pass
        self.motor.close()


# ---------------------------------------------------------------- Matrix

def _centered(canvas, font, char_width, y, color, text):
    graphics.DrawText(canvas, font, (WIDTH - len(text) * char_width) // 2, y, color, text)


def _arrow(canvas, direction, color):
    """Big arrow in the middle: shaft and head made of lines."""
    center_y = 30
    if direction > 0:
        tip, tail = 88, 40
    else:
        tip, tail = 40, 88
    for dy in range(-3, 4):
        graphics.DrawLine(canvas, tail, center_y + dy, tip, center_y + dy, color)
    for i in range(14):
        x = tip - direction * i
        graphics.DrawLine(canvas, x, center_y - (13 - i), x, center_y + (13 - i), color)


def _switch(canvas, font, x, text, state, in_the_way):
    """Limit switch box at the bottom: red = triggered, green = free, gray = unknown."""
    color = GRAY if state is None else (RED if state else GREEN)
    for dy in range(12):
        graphics.DrawLine(canvas, x, 51 + dy, x + 20, 51 + dy, color)
    graphics.DrawText(canvas, font, x + 7, 61, Color(0, 0, 0), text)
    if in_the_way:
        graphics.DrawLine(canvas, x - 1, 50, x + 21, 50, WHITE)


def display_loop(control: RemoteControl, matrix, stop_event: threading.Event) -> None:
    canvas = matrix.CreateFrameCanvas()
    small = load_font("6x10.bdf")
    while not stop_event.is_set():
        start = time.monotonic()
        s = control.to_dict()
        canvas.Clear()

        graphics.DrawText(canvas, small, 2, 9, GRAY, "Remote")
        # Speed level top right (right-aligned), plus a bar with one dash per level
        label = f"Speed {s['level']}"
        graphics.DrawText(canvas, small, WIDTH - len(label) * 6 - 2, 9, ORANGE, label)
        for i in range(s["levels"]):
            color = ORANGE if i < s["level"] else GRAY
            x = WIDTH - 2 - (s["levels"] - i) * 4
            graphics.DrawLine(canvas, x, 12, x + 2, 12, color)

        if not s["motor_connected"]:
            _centered(canvas, small, 6, 32, RED, "Motor not")
            _centered(canvas, small, 6, 43, RED, "connected")
        elif s["moving"]:
            _arrow(canvas, s["moving"], CYAN)
        else:
            _centered(canvas, small, 6, 34, WHITE, "STOP")

        _switch(canvas, small, 2, "L", s["limits"]["left"], s["blocked"] == -1)
        _switch(canvas, small, WIDTH - 23, "R", s["limits"]["right"], s["blocked"] == 1)

        canvas = matrix.SwapOnVSync(canvas)
        time.sleep(max(0.0, 1 / FPS - (time.monotonic() - start)))


# ---------------------------------------------------------------- Web server

CONTROL = None   # set in main()


class Handler(BaseHTTPRequestHandler):

    def do_GET(self):
        if self.path in ("/", "/remote_control.html"):
            with open(os.path.join(WEB_DIR, "remote_control.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif self.path == "/api/status":
            self._json(200, CONTROL.to_dict())
        else:
            self._json(404, {"error": "Not found"})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json(400, {"error": "Invalid request"})

        if self.path == "/api/input":
            try:
                direction = int(data.get("direction", 0))
                level = data.get("level")
                level = int(level) if level is not None else None
            except (TypeError, ValueError):
                return self._json(400, {"error": f"direction -1/0/1, level 1-{len(LEVELS_US)}"})
            CONTROL.set_input(direction, level)
            self._json(200, {"ok": True})
        else:
            self._json(404, {"error": "Not found"})

    def _json(self, code, data):
        self._send(code, json.dumps(data).encode(), "application/json")

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass   # do not print key presses and status requests to the terminal


def own_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# ---------------------------------------------------------------- Start

def main():
    global CONTROL
    matrix = create_matrix(brightness=60)
    CONTROL = RemoteControl()
    stop_event = threading.Event()

    threads = [
        threading.Thread(target=display_loop, args=(CONTROL, matrix, stop_event), daemon=True),
        threading.Thread(target=CONTROL.loop, args=(stop_event,), daemon=True),
    ]
    for t in threads:
        t.start()

    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    name = socket.gethostname()
    if not name.endswith(".local"):
        name += ".local"
    print()
    print("Remote control is running. Open in the browser:")
    print(f"  http://{name}:{PORT}")
    print(f"  http://{own_ip()}:{PORT}")
    print("Quit with Ctrl+C.")
    print()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down ...")
    finally:
        stop_event.set()
        server.server_close()
        for t in threads:
            t.join(timeout=1)
        CONTROL.shutdown()
        matrix.Clear()


if __name__ == "__main__":
    main()
