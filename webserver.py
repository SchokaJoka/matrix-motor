"""
webserver.py - Webseite im lokalen Netzwerk zum Steuern von Motor und Matrix.

Starten:   ./start.sh webserver.py          (Port 8080)
           ./start.sh webserver.py 80       (anderer Port)
Danach im Browser (Handy oder Laptop im selben Netzwerk):
           http://PiMen5.local:8080
Beenden:   Strg+C (Motor wird gestoppt, Matrix geloescht)

Aufbau (drei Teile laufen gleichzeitig):
  - Webserver:      beantwortet die Anfragen der Webseite (Ordner web/)
  - Motor-Waechter: verbindet mit dem ESP32, fragt 4x pro Sekunde STATUS
                    und 1x pro Sekunde die Endschalter ab
  - Anzeige:        zeichnet 30x pro Sekunde Text und Status auf die Matrix

Schnittstelle (fuer eigene Erweiterungen):
  GET  /api/status                         -> aktueller Zustand als JSON
  POST /api/move  {"grad": 90, "rpm": 60}  -> Fahrt starten (positiv = rechts)
  POST /api/stop                           -> Motor sofort stoppen
  POST /api/text  {"text": "Hallo", "farbe": "#ffc800"}

Hinweis: Jeder im selben Netzwerk kann die Seite oeffnen und den Motor bewegen.
Nur in einem vertrauenswuerdigen Netzwerk laufen lassen.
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

MIN_RPM, MAX_RPM = 7.5, 150       # entspricht speed_us 20000 bis 1000
SEITE = {"left": "links", "right": "rechts"}

# Werden in main() gesetzt
MOTOR = None
ZUSTAND = None


# ---------------------------------------------------------------- Zustand

class Zustand:
    """Gemeinsamer Zustand. Alle Zugriffe mit 'with self.lock'."""

    def __init__(self):
        self.lock = threading.Lock()
        self.verbunden = False
        self.fehler = ""              # letzte Fehlermeldung
        self.busy = False
        self.steps = 0                # Schritte der aktuellen/letzten Fahrt
        self.remaining = 0
        self.limit = None             # "left"/"right": letzte Fahrt dort gestoppt
        self.schalter = {"left": False, "right": False}
        self.text = "Hallo!"
        self.farbe = (255, 200, 0)

    def als_dict(self) -> dict:
        with self.lock:
            fortschritt = 0.0
            if self.steps:
                fortschritt = 1.0 if not self.busy else (self.steps - self.remaining) / self.steps
            return {
                "verbunden": self.verbunden,
                "fehler": self.fehler,
                "busy": self.busy,
                "fortschritt": round(fortschritt, 3),
                "limit": self.limit,
                "schalter": dict(self.schalter),
                "text": self.text,
                "farbe": "#%02x%02x%02x" % self.farbe,
            }


# ---------------------------------------------------------------- Motor-Waechter

def motor_waechter(stop_event: threading.Event) -> None:
    """Haelt die Verbindung aufrecht und fragt regelmaessig den Zustand ab."""
    naechste_schalter_abfrage = 0.0

    while not stop_event.is_set():
        if not MOTOR.is_connected:
            try:
                MOTOR.connect()
                with ZUSTAND.lock:
                    ZUSTAND.verbunden = True
                    ZUSTAND.fehler = ""
            except MotorAuthError as e:
                # Nicht erneut versuchen, sonst sperrt der ESP32 nach 3 Fehlversuchen
                log.error("Anmeldung fehlgeschlagen: %s", e)
                with ZUSTAND.lock:
                    ZUSTAND.verbunden = False
                    ZUSTAND.fehler = f"Anmeldung fehlgeschlagen: {e}"
                return
            except MotorError as e:
                with ZUSTAND.lock:
                    ZUSTAND.verbunden = False
                    ZUSTAND.fehler = str(e)
                stop_event.wait(5)
                continue

        try:
            status = MOTOR.status()
            with ZUSTAND.lock:
                ZUSTAND.verbunden = True
                ZUSTAND.fehler = ""
                ZUSTAND.busy = status["busy"]
                ZUSTAND.remaining = status["remaining"]
                ZUSTAND.limit = status["limit"]

            if time.monotonic() >= naechste_schalter_abfrage:
                naechste_schalter_abfrage = time.monotonic() + 1.0
                schalter = MOTOR.limits()
                with ZUSTAND.lock:
                    ZUSTAND.schalter = schalter
        except MotorError as e:
            log.warning("Abfrage fehlgeschlagen: %s", e)
            with ZUSTAND.lock:
                ZUSTAND.verbunden = MOTOR.is_connected
                ZUSTAND.fehler = str(e)

        stop_event.wait(0.25)


# ---------------------------------------------------------------- Anzeige

def anzeige_schleife(matrix, stop_event: threading.Event) -> None:
    """Zeichnet den Text (laeuft durch, wenn er zu lang ist) und eine Statuszeile."""
    canvas = matrix.CreateFrameCanvas()
    font = load_font("7x13B.bdf")
    klein = load_font("4x6.bdf")
    grau = Color(60, 60, 60)
    letzter_text = None
    x = 0

    while not stop_event.is_set():
        z = ZUSTAND.als_dict()
        text = z["text"]
        farbe = Color(*(int(z["farbe"][i:i + 2], 16) for i in (1, 3, 5)))
        canvas.Clear()

        # --- Text: passt er, wird er zentriert, sonst laeuft er durch
        breite = sum(max(font.CharacterWidth(ord(ch)), 0) for ch in text)
        if text != letzter_text:
            letzter_text = text
            x = canvas.width
        if breite <= canvas.width:
            tx = (canvas.width - breite) // 2
        else:
            x -= 1
            if x < -breite:
                x = canvas.width
            tx = x
        graphics.DrawText(canvas, font, tx, 32, farbe, text)

        # --- Statuszeile unten
        if not z["verbunden"]:
            status, status_farbe = "Keine Verbindung", Color(255, 0, 0)
        elif z["limit"]:
            status, status_farbe = f"Endschalter {SEITE.get(z['limit'], '?')}", Color(255, 120, 0)
        elif z["busy"]:
            status, status_farbe = f"Faehrt {round(z['fortschritt'] * 100)}%", Color(0, 200, 255)
            ende = round((canvas.width - 1) * z["fortschritt"])
            graphics.DrawLine(canvas, 0, 54, canvas.width - 1, 54, grau)
            if ende > 0:
                graphics.DrawLine(canvas, 0, 54, ende, 54, status_farbe)
        else:
            status, status_farbe = "Bereit", Color(0, 160, 60)
        graphics.DrawText(canvas, klein, 1, 62, status_farbe, status)

        # Endschalter rechts unten: L und R leuchten orange, wenn gedrueckt
        for buchstabe, seite, sx in (("L", "left", 118), ("R", "right", 123)):
            graphics.DrawText(canvas, klein, sx, 62,
                              Color(255, 120, 0) if z["schalter"][seite] else grau, buchstabe)

        canvas = matrix.SwapOnVSync(canvas)
        time.sleep(1 / 30)


# ---------------------------------------------------------------- Webserver

class Handler(BaseHTTPRequestHandler):

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._datei("index.html", "text/html; charset=utf-8")
        elif self.path == "/api/status":
            self._json(200, ZUSTAND.als_dict())
        else:
            self._json(404, {"fehler": "Nicht gefunden"})

    def do_POST(self):
        try:
            laenge = int(self.headers.get("Content-Length", 0))
            daten = json.loads(self.rfile.read(laenge) or b"{}")
        except ValueError:
            return self._json(400, {"fehler": "Ungueltige Anfrage"})

        if self.path == "/api/move":
            self._move(daten)
        elif self.path == "/api/stop":
            self._stop()
        elif self.path == "/api/text":
            self._text(daten)
        else:
            self._json(404, {"fehler": "Nicht gefunden"})

    # --- Befehle

    def _move(self, daten):
        try:
            grad = float(daten.get("grad"))
            rpm = float(daten.get("rpm", 60))
        except (TypeError, ValueError):
            return self._json(400, {"fehler": "Winkel und Drehzahl muessen Zahlen sein"})
        if not MIN_RPM <= rpm <= MAX_RPM:
            return self._json(400, {"fehler": f"Drehzahl muss zwischen {MIN_RPM} und {MAX_RPM} liegen"})
        steps = round(abs(grad) / 360 * MOTOR.steps_per_rev)
        if steps == 0:
            return self._json(400, {"fehler": "Winkel zu klein (mindestens 1.8 Grad)"})
        if steps > MAX_STEPS:
            return self._json(400, {"fehler": "Winkel zu gross"})
        if not MOTOR.is_connected:
            return self._json(503, {"fehler": "Keine Verbindung zum ESP32"})

        try:
            MOTOR.move("right" if grad > 0 else "left", steps,
                       MOTOR.rpm_to_speed_us(rpm), wait=False)
        except MotorBusyError:
            return self._json(409, {"fehler": "Motor faehrt noch"})
        except MotorLimitError as e:
            return self._json(409, {"fehler": f"Endschalter {SEITE.get(e.side, e.side)} ist gedrueckt"})
        except MotorError as e:
            return self._json(500, {"fehler": str(e)})

        with ZUSTAND.lock:
            ZUSTAND.busy = True
            ZUSTAND.steps = steps
            ZUSTAND.remaining = steps
            ZUSTAND.limit = None
        self._json(200, {"ok": True})

    def _stop(self):
        if not MOTOR.is_connected:
            return self._json(503, {"fehler": "Keine Verbindung zum ESP32"})
        try:
            MOTOR.stop()
        except MotorError as e:
            return self._json(500, {"fehler": str(e)})
        with ZUSTAND.lock:
            ZUSTAND.busy = False
        self._json(200, {"ok": True})

    def _text(self, daten):
        text = str(daten.get("text", "")).strip()[:100]
        farbe = str(daten.get("farbe", "#ffc800"))
        try:
            rgb = tuple(int(farbe[i:i + 2], 16) for i in (1, 3, 5))
            if len(farbe) != 7 or farbe[0] != "#":
                raise ValueError
        except ValueError:
            return self._json(400, {"fehler": "Farbe im Format #rrggbb angeben"})
        with ZUSTAND.lock:
            ZUSTAND.text = text
            ZUSTAND.farbe = rgb
        self._json(200, {"ok": True})

    # --- Hilfsfunktionen

    def _json(self, code, daten):
        body = json.dumps(daten).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _datei(self, name, content_type):
        with open(os.path.join(WEB_DIR, name), "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        # Die vielen Status-Abfragen nicht ins Terminal schreiben
        if "/api/status" not in self.path:
            log.info("%s %s", self.address_string(), fmt % args)


def eigene_ip() -> str:
    """IP-Adresse des Pi im Netzwerk (ohne dass etwas gesendet wird)."""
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
    global MOTOR, ZUSTAND
    matrix = create_matrix(brightness=60)
    ZUSTAND = Zustand()
    MOTOR = create_motor()
    stop_event = threading.Event()

    anzeige = threading.Thread(target=anzeige_schleife, args=(matrix, stop_event), daemon=True)
    waechter = threading.Thread(target=motor_waechter, args=(stop_event,), daemon=True)
    anzeige.start()
    waechter.start()

    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    print()
    print("Webseite laeuft. Im Browser oeffnen:")
    name = socket.gethostname()
    if not name.endswith(".local"):
        name += ".local"
    print(f"  http://{name}:{PORT}")
    print(f"  http://{eigene_ip()}:{PORT}")
    print("Beenden mit Strg+C.")
    print()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBeende ...")
    finally:
        stop_event.set()
        server.server_close()
        anzeige.join(timeout=1)
        try:
            if MOTOR.is_connected:
                MOTOR.stop()
        except MotorError:
            pass
        MOTOR.close()
        matrix.Clear()


if __name__ == "__main__":
    main()
