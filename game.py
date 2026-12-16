"""
game.py - "Star Catcher": a small game on the LED matrix,
controlled from a web page, with the motor as score counter.

Rules:
  - At the bottom of the matrix is a paddle. The buttons on the web page
    (or the arrow keys) move it left and right.
  - Catch yellow stars: +1 point, the motor turns a bit to the right.
  - Do NOT catch red bombs, and do not miss a star: otherwise -1 life.
  - 3 lives. The more points, the faster everything falls.
  - Game over: the motor turns back to the start.

Sounds: A stepper motor "sings" at its step frequency (steps per second
= 1 / (2 x speed_us)). With the right speed_us it plays notes, roughly
25 to 500 Hz are possible. Star = short beep, life lost = low "bonk",
game over = sad descending tune, new high score = fanfare.

Start:     ./start.sh game.py          (port 8080)
           ./start.sh game.py 80       (other port)
Then open in the browser: http://PiMen5.local:8080
Quit:      Ctrl+C

Structure (three parts run at the same time):
  - Web server:  serves web/game.html and receives the key presses
  - Game:        updates 30x per second and draws on the matrix
  - Motor:       works through the rotations one after another (own thread,
                 so the game never has to wait for Bluetooth)
"""

import json
import logging
import os
import random
import socket
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from esp32_motor import MotorAuthError, MotorError, MotorLimitError
from matrix_motor import Color, create_matrix, create_motor, graphics, load_font

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("game")

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# --- Game settings
WIDTH, HEIGHT = 128, 64
FPS = 30
PADDLE_WIDTH = 20
PADDLE_HEIGHT = 3
PADDLE_Y = 60                 # top row of the paddle
PADDLE_SPEED = 90             # pixels per second
START_LIVES = 3
BOMB_SHARE = 0.25             # this share of the falling objects are bombs
INPUT_VALID_S = 0.5           # seconds a key press stays valid without repetition

# --- Motor settings
STEPS_PER_POINT = 4           # 4 steps = 7.2 degrees per star
MOTOR_SPEED_US = 1500         # fast, so short rotations stay short

# --- Sounds: list of (frequency in Hz, duration in seconds), frequency 0 = pause.
#     Roughly 25 to 500 Hz are possible (speed_us 20000 to 1000).
SOUND_STAR = [(330, 0.05), (440, 0.08)]
SOUND_LIFE_LOST = [(140, 0.10), (100, 0.20)]
SOUND_GAME_OVER = [(247, 0.25), (233, 0.25), (220, 0.25), (196, 0.60)]
SOUND_HIGHSCORE = [(262, 0.12), (330, 0.12), (392, 0.12), (0, 0.06),
                   (330, 0.10), (392, 0.10), (494, 0.40)]

# --- Shapes (5x5 pixels, center = position of the object)
SHAPE_STAR = ["..X..",
              ".XXX.",
              "XXXXX",
              ".XXX.",
              "..X.."]
SHAPE_BOMB = [".XXX.",
              "XXXXX",
              "XXXXX",
              "XXXXX",
              ".XXX."]
SHAPE_HEART = [".X.X.",
               "XXXXX",
               "XXXXX",
               ".XXX.",
               "..X.."]

YELLOW = Color(255, 200, 0)
RED = Color(255, 30, 30)
CYAN = Color(0, 200, 255)
WHITE = Color(255, 255, 255)
GRAY = Color(70, 70, 70)
GREEN = Color(0, 220, 80)


# ---------------------------------------------------------------- Motor as score counter

class MotorCounter:
    """
    Takes rotation requests (in steps, positive = right) and sounds and
    works through them in its own thread. The game only calls add(),
    reset() or play() and never has to wait for the motor.
    """

    def __init__(self):
        self.motor = create_motor()
        self.lock = threading.Lock()
        self.target = 0           # where the motor should be (steps from start)
        self.position = 0         # where the motor is (steps from start)
        self.melodies = deque()   # sounds that still have to be played
        self.connected = False
        self.error = ""

    def play(self, melody, priority: bool = False) -> None:
        """
        Queue a sound. priority=True discards all waiting sounds
        (for game over). Otherwise at most 2 sounds are queued, so that
        nothing piles up endlessly when many stars are caught.
        """
        with self.lock:
            if priority:
                self.melodies.clear()
            elif len(self.melodies) >= 2:
                return
            self.melodies.append(melody)

    def _play_melody(self, melody) -> None:
        """
        Every note is a short move at the matching speed. The direction
        alternates from note to note so the motor does not wander off. Whatever
        is left over at the end is evened out by the loop (target/position).

        The whole melody is sent to the ESP32 in one command (SEQ), so it plays
        the notes without Bluetooth gaps in between.
        """
        segments = []
        net = 0
        direction = 1
        for frequency, duration in melody:
            if frequency <= 0:
                segments.append(("pause", max(1, round(duration * 1000))))
                continue
            speed_us = max(1000, min(20000, round(1_000_000 / (2 * frequency))))
            steps = max(1, round(duration * 1_000_000 / (2 * speed_us)))
            segments.append(("right" if direction > 0 else "left", steps, speed_us))
            net += direction * steps
            direction = -direction

        self.motor.move_sequence(segments, wait=True)
        with self.lock:
            self.position += net

    def add(self, steps: int) -> None:
        with self.lock:
            self.target += steps

    def reset(self) -> None:
        """Back to the start position (even if a rotation is still running)."""
        with self.lock:
            self.target = 0

    def loop(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            if not self.motor.is_connected:
                try:
                    self.motor.connect()
                    self.connected, self.error = True, ""
                except MotorAuthError as e:
                    # Do not retry, otherwise the ESP32 locks the login
                    self.connected, self.error = False, f"Login failed: {e}"
                    log.error(self.error)
                    return
                except MotorError as e:
                    self.connected, self.error = False, str(e)
                    stop_event.wait(5)
                    continue

            with self.lock:
                melody = self.melodies.popleft() if self.melodies else None
                steps = self.target - self.position
            if melody is None and steps == 0:
                stop_event.wait(0.03)
                continue

            try:
                if melody:
                    self._play_melody(melody)
                else:
                    direction = "right" if steps > 0 else "left"
                    self.motor.move(direction, abs(steps), MOTOR_SPEED_US, wait=True)
                    with self.lock:
                        self.position += steps
            except MotorLimitError as e:
                # At the limit switch: this position becomes the new start
                log.warning("Limit switch %s, counter is reset", e.side)
                with self.lock:
                    self.position = 0
                    self.target = 0
            except MotorError as e:
                log.warning("Motor: %s", e)
                self.connected = self.motor.is_connected
                self.error = str(e)

    def shutdown(self) -> None:
        try:
            if self.motor.is_connected:
                self.motor.stop()
        except MotorError:
            pass
        self.motor.close()


# ---------------------------------------------------------------- Game

class Game:
    def __init__(self, counter: MotorCounter):
        self.counter = counter
        self.lock = threading.Lock()
        self.state = "waiting"        # "waiting" -> "running" -> "over"
        self.score = 0
        self.highscore = 0
        self.lives = START_LIVES
        self.paddle_x = (WIDTH - PADDLE_WIDTH) / 2
        self.objects = []             # [x, y, is_bomb]
        self.until_next = 0.0
        self.flash = 0.0              # red border after losing a life
        self.left_until = 0.0         # key counts as pressed until this time
        self.right_until = 0.0

    # --- called by the web page

    def set_input(self, left: bool, right: bool) -> None:
        until = time.monotonic() + INPUT_VALID_S
        with self.lock:
            self.left_until = until if left else 0.0
            self.right_until = until if right else 0.0

    def start(self) -> None:
        with self.lock:
            if self.state == "running":
                return
            self.state = "running"
            self.score = 0
            self.lives = START_LIVES
            self.objects = []
            self.until_next = 0.5
            self.paddle_x = (WIDTH - PADDLE_WIDTH) / 2
        log.info("New game")

    def to_dict(self) -> dict:
        with self.lock:
            return {
                "state": self.state,
                "score": self.score,
                "highscore": self.highscore,
                "lives": self.lives,
                "motor_connected": self.counter.connected,
                "motor_error": self.counter.error,
            }

    # --- Game logic

    def fall_speed(self) -> float:
        """Falling speed in pixels per second, increases with the score."""
        return 18 + self.score * 1.5

    def update(self, dt: float) -> None:
        with self.lock:
            self.flash = max(0.0, self.flash - dt)
            if self.state != "running":
                return

            # Move the paddle
            now = time.monotonic()
            direction = (now < self.right_until) - (now < self.left_until)
            self.paddle_x += direction * PADDLE_SPEED * dt
            self.paddle_x = max(0.0, min(WIDTH - PADDLE_WIDTH, self.paddle_x))

            # New stars/bombs
            self.until_next -= dt
            if self.until_next <= 0:
                self.objects.append([random.randint(3, WIDTH - 4), -3.0,
                                     random.random() < BOMB_SHARE])
                self.until_next = max(0.35, 1.3 - self.score * 0.03)

            # Let them fall and check
            speed = self.fall_speed()
            remaining = []
            for obj in self.objects:
                obj[1] += speed * dt
                x, y, bomb = obj
                # Object is 5x5: its bottom edge y+2 touches the paddle
                caught = (PADDLE_Y - 3 <= y <= PADDLE_Y and
                          self.paddle_x - 2 <= x <= self.paddle_x + PADDLE_WIDTH + 1)
                if caught:
                    if bomb:
                        self._lose_life()
                    else:
                        self.score += 1
                        self.counter.add(STEPS_PER_POINT)
                        self.counter.play(SOUND_STAR)
                elif y > HEIGHT + 3:
                    if not bomb:
                        self._lose_life()      # missed a star
                else:
                    remaining.append(obj)
            self.objects = remaining

            if self.lives <= 0:
                self.state = "over"
                new_highscore = self.score > self.highscore
                self.highscore = max(self.highscore, self.score)
                self.counter.play(SOUND_HIGHSCORE if new_highscore else SOUND_GAME_OVER,
                                  priority=True)
                self.objects = []
                self.counter.reset()
                log.info("Game over with %d points", self.score)

    def _lose_life(self) -> None:
        self.lives -= 1
        self.flash = 0.3
        self.counter.play(SOUND_LIFE_LOST)

    # --- Drawing

    @staticmethod
    def _centered(canvas, font, char_width, y, color, text):
        """Draws text centered horizontally (fixed-width fonts)."""
        graphics.DrawText(canvas, font, (WIDTH - len(text) * char_width) // 2, y, color, text)

    def draw(self, canvas, font, small) -> None:
        with self.lock:
            canvas.Clear()

            if self.flash > 0:              # red border after losing a life
                graphics.DrawLine(canvas, 0, 0, WIDTH - 1, 0, RED)
                graphics.DrawLine(canvas, 0, HEIGHT - 1, WIDTH - 1, HEIGHT - 1, RED)
                graphics.DrawLine(canvas, 0, 0, 0, HEIGHT - 1, RED)
                graphics.DrawLine(canvas, WIDTH - 1, 0, WIDTH - 1, HEIGHT - 1, RED)

            if self.state == "waiting":
                self._centered(canvas, font, 9, 20, YELLOW, "Star Catcher")
                self._centered(canvas, small, 6, 42, WHITE, "Open the website")
                self._centered(canvas, small, 6, 54, WHITE, "and press Start")
                return

            if self.state == "over":
                self._centered(canvas, font, 9, 18, RED, "Game Over")
                self._centered(canvas, font, 9, 38, WHITE, f"Score {self.score}")
                self._centered(canvas, small, 6, 56, GRAY, f"Best {self.highscore}")
                return

            # Score and lives
            graphics.DrawText(canvas, small, 2, 9, WHITE, str(self.score))
            for i in range(self.lives):
                self._shape(canvas, SHAPE_HEART, WIDTH - 5 - i * 7, 3, (255, 30, 30))

            # Stars and bombs (5x5, bombs with a white fuse)
            for x, y, bomb in self.objects:
                xi, yi = int(x), int(y)
                if bomb:
                    self._shape(canvas, SHAPE_BOMB, xi, yi, (255, 30, 30))
                    self._pixel(canvas, xi + 1, yi - 3, 255, 255, 255)
                else:
                    self._shape(canvas, SHAPE_STAR, xi, yi, (255, 200, 0))

            # Paddle
            px = int(self.paddle_x)
            for row in range(PADDLE_HEIGHT):
                graphics.DrawLine(canvas, px, PADDLE_Y + row,
                                  px + PADDLE_WIDTH - 1, PADDLE_Y + row, CYAN)

    @classmethod
    def _shape(cls, canvas, shape, mx, my, rgb):
        """Draws a 5x5 shape (list of rows, X = pixel) centered at mx, my."""
        for dy, row in enumerate(shape):
            for dx, char in enumerate(row):
                if char == "X":
                    cls._pixel(canvas, mx + dx - 2, my + dy - 2, *rgb)

    @staticmethod
    def _pixel(canvas, x, y, r, g, b):
        if 0 <= x < WIDTH and 0 <= y < HEIGHT:
            canvas.SetPixel(x, y, r, g, b)


def game_loop(game: Game, matrix, stop_event: threading.Event) -> None:
    canvas = matrix.CreateFrameCanvas()
    font = load_font("9x18B.bdf")
    small = load_font("6x10.bdf")
    last = time.monotonic()
    while not stop_event.is_set():
        now = time.monotonic()
        dt = min(now - last, 0.1)     # on a hiccup, do not "jump" through objects
        last = now
        game.update(dt)
        game.draw(canvas, font, small)
        canvas = matrix.SwapOnVSync(canvas)
        time.sleep(max(0.0, 1 / FPS - (time.monotonic() - now)))


# ---------------------------------------------------------------- Web server

GAME = None   # set in main()


class Handler(BaseHTTPRequestHandler):

    def do_GET(self):
        if self.path in ("/", "/game.html"):
            with open(os.path.join(WEB_DIR, "game.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif self.path == "/api/game":
            self._json(200, GAME.to_dict())
        else:
            self._json(404, {"error": "Not found"})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json(400, {"error": "Invalid request"})

        if self.path == "/api/input":
            GAME.set_input(bool(data.get("left")), bool(data.get("right")))
            self._json(200, {"ok": True})
        elif self.path == "/api/start":
            GAME.start()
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
    global GAME
    matrix = create_matrix(brightness=60)
    counter = MotorCounter()
    GAME = Game(counter)
    stop_event = threading.Event()

    threads = [
        threading.Thread(target=game_loop, args=(GAME, matrix, stop_event), daemon=True),
        threading.Thread(target=counter.loop, args=(stop_event,), daemon=True),
    ]
    for t in threads:
        t.start()

    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    name = socket.gethostname()
    if not name.endswith(".local"):
        name += ".local"
    print()
    print("Star Catcher is running. Open in the browser:")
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
        threads[0].join(timeout=1)
        counter.shutdown()
        matrix.Clear()


if __name__ == "__main__":
    main()
