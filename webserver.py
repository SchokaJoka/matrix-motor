"""
webserver.py - Web page in the local network to control the motor and matrix.

Start:     ./start.sh webserver.py          (port 8080)
           ./start.sh webserver.py 80       (other port)
Then open in the browser (phone or laptop in the same network):
           http://PiMen5.local:8080
Quit:      Ctrl+C (motor is stopped, matrix cleared)

Structure (three parts run at the same time):
  - Web server:    answers the requests of the web page (folder web/)
  - Motor watcher: connects to the ESP32, polls STATUS 4x per second
                   and the limit switches 1x per second
  - Display:       draws text and status on the matrix 30x per second

API (for your own extensions):
  GET  /api/status                            -> current state as JSON
  POST /api/move  {"degrees": 90, "rpm": 60}  -> start a move (positive = right)
  POST /api/stop                              -> stop the motor immediately
  POST /api/text  {"text": "Hello", "color": "#ffc800"}

Note: Anyone in the same network can open the page and move the motor.
Only run it in a trusted network.
"""

import json
import logging
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from esp32_motor import (MAX_STEPS, MotorAuthError, MotorBusyError, MotorError,
                         MotorLimitError)
from matrix_motor import Color, create_matrix, create_motor, graphics, load_font

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("webserver")

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

MIN_RPM, MAX_RPM = 7.5, 150       # corresponds to speed_us 20000 to 1000

# Set in main()
MOTOR = None
STATE = None


# ---------------------------------------------------------------- State

class State:
    """Shared state. Every access with 'with self.lock'."""

    def __init__(self):
        self.lock = threading.Lock()
        self.connected = False
        self.error = ""               # last error message
        self.busy = False
        self.steps = 0                # steps of the current/last move
        self.remaining = 0
        self.limit = None             # "left"/"right": last move stopped there
        self.switches = {"left": False, "right": False}
        self.text = "Hello!"
        self.color = (255, 200, 0)

    def to_dict(self) -> dict:
        with self.lock:
            progress = 0.0
            if self.steps:
                progress = 1.0 if not self.busy else (self.steps - self.remaining) / self.steps
            return {
                "connected": self.connected,
                "error": self.error,
                "busy": self.busy,
                "progress": round(progress, 3),
                "limit": self.limit,
                "switches": dict(self.switches),
                "text": self.text,
                "color": "#%02x%02x%02x" % self.color,
            }


# ---------------------------------------------------------------- Motor watcher

def motor_watcher(stop_event: threading.Event) -> None:
    """Keeps the connection alive and polls the state regularly."""
    next_switch_poll = 0.0

    while not stop_event.is_set():
        if not MOTOR.is_connected:
            try:
                MOTOR.connect()
                with STATE.lock:
                    STATE.connected = True
                    STATE.error = ""
            except MotorAuthError as e:
                # Do not retry, otherwise the ESP32 locks after 3 failed attempts
                log.error("Login failed: %s", e)
                with STATE.lock:
                    STATE.connected = False
                    STATE.error = f"Login failed: {e}"
                return
            except MotorError as e:
                with STATE.lock:
                    STATE.connected = False
                    STATE.error = str(e)
                stop_event.wait(5)
                continue

        try:
            status = MOTOR.status()
            with STATE.lock:
                STATE.connected = True
                STATE.error = ""
                STATE.busy = status["busy"]
                STATE.remaining = status["remaining"]
                STATE.limit = status["limit"]

            if time.monotonic() >= next_switch_poll:
                next_switch_poll = time.monotonic() + 1.0
                switches = MOTOR.limits()
                with STATE.lock:
                    STATE.switches = switches
        except MotorError as e:
            log.warning("Poll failed: %s", e)
            with STATE.lock:
                STATE.connected = MOTOR.is_connected
                STATE.error = str(e)

        stop_event.wait(0.25)


# ---------------------------------------------------------------- Display

def display_loop(matrix, stop_event: threading.Event) -> None:
    """Draws the text (scrolls if it is too long) and a status line."""
    canvas = matrix.CreateFrameCanvas()
    font = load_font("7x13B.bdf")
    small = load_font("4x6.bdf")
    gray = Color(60, 60, 60)
    last_text = None
    x = 0

    while not stop_event.is_set():
        s = STATE.to_dict()
        text = s["text"]
        color = Color(*(int(s["color"][i:i + 2], 16) for i in (1, 3, 5)))
        canvas.Clear()

        # --- Text: centered if it fits, otherwise it scrolls
        width = sum(max(font.CharacterWidth(ord(ch)), 0) for ch in text)
        if text != last_text:
            last_text = text
            x = canvas.width
        if width <= canvas.width:
            tx = (canvas.width - width) // 2
        else:
            x -= 1
            if x < -width:
                x = canvas.width
            tx = x
        graphics.DrawText(canvas, font, tx, 32, color, text)

        # --- Status line at the bottom
        if not s["connected"]:
            status, status_color = "No connection", Color(255, 0, 0)
        elif s["limit"]:
            status, status_color = f"Limit {s['limit']}", Color(255, 120, 0)
        elif s["busy"]:
            status, status_color = f"Moving {round(s['progress'] * 100)}%", Color(0, 200, 255)
            end = round((canvas.width - 1) * s["progress"])
            graphics.DrawLine(canvas, 0, 54, canvas.width - 1, 54, gray)
            if end > 0:
                graphics.DrawLine(canvas, 0, 54, end, 54, status_color)
        else:
            status, status_color = "Ready", Color(0, 160, 60)
        graphics.DrawText(canvas, small, 1, 62, status_color, status)

        # Limit switches bottom right: L and R light up orange when pressed
        for letter, side, sx in (("L", "left", 118), ("R", "right", 123)):
            graphics.DrawText(canvas, small, sx, 62,
                              Color(255, 120, 0) if s["switches"][side] else gray, letter)

        canvas = matrix.SwapOnVSync(canvas)
        time.sleep(1 / 30)


# ---------------------------------------------------------------- Web server

class Handler(BaseHTTPRequestHandler):

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._file("index.html", "text/html; charset=utf-8")
        elif self.path == "/api/status":
            self._json(200, STATE.to_dict())
        else:
            self._json(404, {"error": "Not found"})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json(400, {"error": "Invalid request"})

        if self.path == "/api/move":
            self._move(data)
        elif self.path == "/api/stop":
            self._stop()
        elif self.path == "/api/text":
            self._text(data)
        else:
            self._json(404, {"error": "Not found"})

    # --- Commands

    def _move(self, data):
        try:
            degrees = float(data.get("degrees"))
            rpm = float(data.get("rpm", 60))
        except (TypeError, ValueError):
            return self._json(400, {"error": "Angle and speed must be numbers"})
        if not MIN_RPM <= rpm <= MAX_RPM:
            return self._json(400, {"error": f"Speed must be between {MIN_RPM} and {MAX_RPM} rpm"})
        steps = round(abs(degrees) / 360 * MOTOR.steps_per_rev)
        if steps == 0:
            return self._json(400, {"error": "Angle too small (at least 1.8 degrees)"})
        if steps > MAX_STEPS:
            return self._json(400, {"error": "Angle too large"})
        if not MOTOR.is_connected:
            return self._json(503, {"error": "No connection to the ESP32"})

        try:
            MOTOR.move("right" if degrees > 0 else "left", steps,
                       MOTOR.rpm_to_speed_us(rpm), wait=False)
        except MotorBusyError:
            return self._json(409, {"error": "Motor is still moving"})
        except MotorLimitError as e:
            return self._json(409, {"error": f"Limit switch {e.side} is pressed"})
        except MotorError as e:
            return self._json(500, {"error": str(e)})

        with STATE.lock:
            STATE.busy = True
            STATE.steps = steps
            STATE.remaining = steps
            STATE.limit = None
        self._json(200, {"ok": True})

    def _stop(self):
        if not MOTOR.is_connected:
            return self._json(503, {"error": "No connection to the ESP32"})
        try:
            MOTOR.stop()
        except MotorError as e:
            return self._json(500, {"error": str(e)})
        with STATE.lock:
            STATE.busy = False
        self._json(200, {"ok": True})

    def _text(self, data):
        text = str(data.get("text", "")).strip()[:100]
        color = str(data.get("color", "#ffc800"))
        try:
            rgb = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
            if len(color) != 7 or color[0] != "#":
                raise ValueError
        except ValueError:
            return self._json(400, {"error": "Give the color as #rrggbb"})
        with STATE.lock:
            STATE.text = text
            STATE.color = rgb
        self._json(200, {"ok": True})

    # --- Helpers

    def _json(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _file(self, name, content_type):
        with open(os.path.join(WEB_DIR, name), "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        # Do not print the many status requests to the terminal
        if "/api/status" not in self.path:
            log.info("%s %s", self.address_string(), fmt % args)


def own_ip() -> str:
    """IP address of the Pi in the network (without sending anything)."""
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
    global MOTOR, STATE
    matrix = create_matrix(brightness=60)
    STATE = State()
    MOTOR = create_motor()
    stop_event = threading.Event()

    display = threading.Thread(target=display_loop, args=(matrix, stop_event), daemon=True)
    watcher = threading.Thread(target=motor_watcher, args=(stop_event,), daemon=True)
    display.start()
    watcher.start()

    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    print()
    print("Web page is running. Open in the browser:")
    name = socket.gethostname()
    if not name.endswith(".local"):
        name += ".local"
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
        display.join(timeout=1)
        try:
            if MOTOR.is_connected:
                MOTOR.stop()
        except MotorError:
            pass
        MOTOR.close()
        matrix.Clear()


if __name__ == "__main__":
    main()
