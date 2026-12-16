"""
fernsteuerung.py - Den Motor mit der Tastatur fahren, ueber eine Webseite.

Bedienung (Browser):
  Pfeil links / rechts gedrueckt halten  -> Motor faehrt, Loslassen -> Stopp
  Pfeil hoch / runter                    -> schneller / langsamer (auch waehrend der Fahrt)
  Tasten 1 ... 9                         -> Tempostufe direkt waehlen (hoeher nur mit Pfeil hoch)
  Auf dem Handy: die zwei grossen Knoepfe und der Tempo-Regler

Die LED-Matrix zeigt Richtung, Tempostufe und die beiden Endschalter.

Starten:   ./start.sh fernsteuerung.py          (Port 8080)
           ./start.sh fernsteuerung.py 80       (anderer Port)
Danach im Browser: http://PiMen5.local:8080
Beenden:   Strg+C

Wie das Fahren ohne Ruckeln funktioniert:
  Solange eine Taste gedrueckt ist, schickt der Pi kurze Fahrstuecke (SEQ)
  und haelt beim ESP32 immer etwa VORLAUF_S Sekunden Fahrt auf Vorrat.
  Der ESP32 spielt die Stuecke lueckenlos hintereinander ab. Beim Loslassen
  oder Richtungswechsel schickt der Pi STOP, das verwirft den Vorrat sofort.
  Kommt von der Webseite nichts mehr (Tab zu, WLAN weg), laeuft der Vorrat
  aus und der Motor bleibt nach spaetestens EINGABE_GUELTIG + VORLAUF_S stehen.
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
log = logging.getLogger("fernsteuerung")

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# --- Motor-Einstellungen
# Tempostufen als Halbperiode in us (kleiner = schneller).
# Die Webseite schickt nur die Stufe und liest die Anzahl vom Pi.
# Stufe 9 = 150 U/min, Stufe 12 = 250 U/min (Vollschritt, 200 Schritte/U).
STUFEN_US = [20000, 10000, 6000, 4000, 3000, 2200, 1700, 1300, 1000, 850, 700, 600]
START_STUFE = 5           # 1 ... len(STUFEN_US)
STEPS_PER_REV = 200

# Hochlauf: Aus dem Stand startet der Motor hoechstens mit RAMPE_START_US
# und wird pro Fahrstueck um RAMPE_FAKTOR schneller, bis das Zieltempo
# erreicht ist. Ohne das verliert er bei hohem Tempo Schritte und brummt nur.
RAMPE_START_US = 1000
RAMPE_FAKTOR = 0.85
STUECK_S = 0.08           # Dauer eines nachgeschobenen Fahrstuecks
VORLAUF_S = 0.25          # so viel Fahrt liegt hoechstens beim ESP32 auf Vorrat
EINGABE_GUELTIG = 0.4     # Webseite wiederholt alle 0.15 s; danach gilt die Taste als losgelassen
ABFRAGE_S = 0.5           # Endschalter so oft abfragen

# --- Matrix
BREITE, HOEHE = 128, 64
FPS = 30

WEISS = Color(255, 255, 255)
GRAU = Color(70, 70, 70)
CYAN = Color(0, 200, 255)
ORANGE = Color(255, 140, 0)
ROT = Color(255, 30, 30)
GRUEN = Color(0, 220, 80)


# ---------------------------------------------------------------- Steuerung

class Steuerung:
    """
    Nimmt die Tasten der Webseite entgegen und faehrt den Motor in einem
    eigenen Thread. Die Webseite und die Matrix lesen nur den Zustand.
    """

    def __init__(self):
        self.motor = create_motor()
        self.lock = threading.Lock()
        # Eingabe von der Webseite
        self.richtung = 0          # -1 links, 0 stopp, 1 rechts
        self.stufe = START_STUFE   # 1 ... len(STUFEN_US)
        self.eingabe_bis = 0.0
        # Zustand fuer Anzeige
        self.faehrt = 0            # Richtung, in die der Motor gerade wirklich faehrt
        self.blockiert = 0         # Richtung, in der ein Endschalter im Weg ist
        self.limits = {"left": None, "right": None}
        self.verbunden = False
        self.fehler = ""

    # --- von der Webseite aufgerufen

    def eingabe(self, richtung: int, stufe: int = None) -> None:
        with self.lock:
            self.richtung = max(-1, min(1, int(richtung)))
            if stufe is not None:
                self.stufe = max(1, min(len(STUFEN_US), int(stufe)))
            self.eingabe_bis = time.monotonic() + EINGABE_GUELTIG if self.richtung else 0.0

    def als_dict(self) -> dict:
        with self.lock:
            speed_us = STUFEN_US[self.stufe - 1]
            schritte_s = 1_000_000 / (2 * speed_us)
            return {
                "faehrt": self.faehrt,
                "stufe": self.stufe,
                "stufen": len(STUFEN_US),
                "speed_us": speed_us,
                "schritte_s": round(schritte_s),
                "upm": round(schritte_s * 60 / STEPS_PER_REV, 1),
                "blockiert": self.blockiert,
                "limits": self.limits,
                "motor_verbunden": self.verbunden,
                "motor_fehler": self.fehler,
            }

    # --- Motor-Thread

    def _wunsch(self):
        with self.lock:
            speed_us = STUFEN_US[self.stufe - 1]
            if time.monotonic() > self.eingabe_bis:
                return 0, speed_us
            return self.richtung, speed_us

    def _verbinden(self, stop_event: threading.Event) -> bool:
        try:
            self.motor.connect()
            with self.lock:
                self.verbunden, self.fehler = True, ""
            return True
        except MotorAuthError as e:
            # Nicht wiederholen, sonst sperrt der ESP32
            with self.lock:
                self.verbunden, self.fehler = False, f"Anmeldung fehlgeschlagen: {e}"
            log.error(self.fehler)
            stop_event.set()
            return False
        except MotorError as e:
            with self.lock:
                self.verbunden, self.fehler = False, str(e)
            stop_event.wait(3)
            return False

    def schleife(self, stop_event: threading.Event) -> None:
        aktiv = 0                # Richtung, in die gerade Stuecke geschickt werden
        vorrat_bis = 0.0         # bis wann die geschickten Stuecke ungefaehr reichen
        ist_us = RAMPE_START_US  # Tempo des zuletzt geschickten Stuecks (fuer die Rampe)
        blockiert = 0
        naechste_abfrage = 0.0

        while not stop_event.is_set():
            if not self.motor.is_connected:
                aktiv, blockiert = 0, 0
                if not self._verbinden(stop_event):
                    continue

            try:
                richtung, speed = self._wunsch()
                jetzt = time.monotonic()

                # Gegen einen Endschalter erst wieder fahren, wenn die Taste
                # einmal losgelassen oder die Richtung gewechselt wurde.
                if richtung == blockiert:
                    richtung = 0
                elif richtung != 0:
                    blockiert = 0

                # Loslassen oder Richtungswechsel: sofort stoppen, Vorrat verwerfen
                if richtung != aktiv:
                    if aktiv != 0:
                        self.motor.stop()
                    aktiv = richtung
                    vorrat_bis = jetzt

                # Vorrat beim ESP32 auffuellen. Ein neues Tempo gilt ab dem
                # naechsten Stueck, also nach spaetestens VORLAUF_S.
                if aktiv != 0 and vorrat_bis - jetzt < VORLAUF_S:
                    if vorrat_bis <= jetzt:
                        # Motor steht (Start oder Vorrat leer): langsam anfahren
                        ist_us = max(speed, RAMPE_START_US)
                    elif speed < ist_us:
                        # schneller werden: schrittweise (Rampe)
                        ist_us = max(speed, round(ist_us * RAMPE_FAKTOR))
                    else:
                        ist_us = speed          # langsamer werden: sofort
                    schritte = max(1, round(STUECK_S * 1_000_000 / (2 * ist_us)))
                    seite = "right" if aktiv > 0 else "left"
                    self.motor.move_sequence([(seite, schritte, ist_us)], wait=False)
                    vorrat_bis = max(vorrat_bis, jetzt) + schritte * 2 * ist_us / 1_000_000

                if jetzt >= naechste_abfrage:
                    limits = self.motor.limits()
                    naechste_abfrage = jetzt + ABFRAGE_S
                    with self.lock:
                        self.limits = limits

                with self.lock:
                    self.faehrt = aktiv
                    self.blockiert = blockiert
                    self.verbunden, self.fehler = True, ""

            except MotorLimitError as e:
                log.info("Endschalter %s erreicht", e.side)
                blockiert = 1 if e.side == "right" else -1
                aktiv = 0
                with self.lock:
                    self.faehrt = 0
                    self.blockiert = blockiert
                    self.limits[e.side] = True
            except MotorError as e:
                log.warning("Motor: %s", e)
                aktiv = 0
                with self.lock:
                    self.faehrt = 0
                    self.verbunden = self.motor.is_connected
                    self.fehler = str(e)

            stop_event.wait(0.02)

    def beenden(self) -> None:
        try:
            if self.motor.is_connected:
                self.motor.stop()
        except MotorError:
            pass
        self.motor.close()


# ---------------------------------------------------------------- Matrix

def _mitte(canvas, font, zeichen_breite, y, farbe, text):
    graphics.DrawText(canvas, font, (BREITE - len(text) * zeichen_breite) // 2, y, farbe, text)


def _pfeil(canvas, richtung, farbe):
    """Grosser Pfeil in der Mitte: Schaft und Spitze aus Linien."""
    mitte_y = 30
    if richtung > 0:
        spitze, ende = 88, 40
    else:
        spitze, ende = 40, 88
    for dy in range(-3, 4):
        graphics.DrawLine(canvas, ende, mitte_y + dy, spitze, mitte_y + dy, farbe)
    for i in range(14):
        x = spitze - richtung * i
        graphics.DrawLine(canvas, x, mitte_y - (13 - i), x, mitte_y + (13 - i), farbe)


def _schalter(canvas, font, x, text, zustand, im_weg):
    """Endschalter-Anzeige unten: rot = ausgeloest, gruen = frei, grau = unbekannt."""
    farbe = GRAU if zustand is None else (ROT if zustand else GRUEN)
    for dy in range(12):
        graphics.DrawLine(canvas, x, 51 + dy, x + 20, 51 + dy, farbe)
    graphics.DrawText(canvas, font, x + 7, 61, Color(0, 0, 0), text)
    if im_weg:
        graphics.DrawLine(canvas, x - 1, 50, x + 21, 50, WEISS)


def anzeige_schleife(steuerung: Steuerung, matrix, stop_event: threading.Event) -> None:
    canvas = matrix.CreateFrameCanvas()
    klein = load_font("6x10.bdf")
    while not stop_event.is_set():
        start = time.monotonic()
        z = steuerung.als_dict()
        canvas.Clear()

        graphics.DrawText(canvas, klein, 2, 9, GRAU, "Fernsteuerung")
        # Tempostufe oben rechts, dazu ein Balken mit einem Strich pro Stufe
        graphics.DrawText(canvas, klein, BREITE - 7 * 6 - 2, 9, ORANGE, f"Tempo {z['stufe']}")
        for i in range(z["stufen"]):
            farbe = ORANGE if i < z["stufe"] else GRAU
            x = BREITE - 2 - (z["stufen"] - i) * 4
            graphics.DrawLine(canvas, x, 12, x + 2, 12, farbe)

        if not z["motor_verbunden"]:
            _mitte(canvas, klein, 6, 32, ROT, "Motor nicht")
            _mitte(canvas, klein, 6, 43, ROT, "verbunden")
        elif z["faehrt"]:
            _pfeil(canvas, z["faehrt"], CYAN)
        else:
            _mitte(canvas, klein, 6, 34, WEISS, "STOPP")

        _schalter(canvas, klein, 2, "L", z["limits"]["left"], z["blockiert"] == -1)
        _schalter(canvas, klein, BREITE - 23, "R", z["limits"]["right"], z["blockiert"] == 1)

        canvas = matrix.SwapOnVSync(canvas)
        time.sleep(max(0.0, 1 / FPS - (time.monotonic() - start)))


# ---------------------------------------------------------------- Webserver

STEUERUNG = None   # wird in main() gesetzt


class Handler(BaseHTTPRequestHandler):

    def do_GET(self):
        if self.path in ("/", "/fernsteuerung.html"):
            with open(os.path.join(WEB_DIR, "fernsteuerung.html"), "rb") as f:
                self._senden(200, f.read(), "text/html; charset=utf-8")
        elif self.path == "/api/status":
            self._json(200, STEUERUNG.als_dict())
        else:
            self._json(404, {"fehler": "Nicht gefunden"})

    def do_POST(self):
        try:
            laenge = int(self.headers.get("Content-Length", 0))
            daten = json.loads(self.rfile.read(laenge) or b"{}")
        except ValueError:
            return self._json(400, {"fehler": "Ungueltige Anfrage"})

        if self.path == "/api/eingabe":
            try:
                richtung = int(daten.get("richtung", 0))
                stufe = daten.get("stufe")
                stufe = int(stufe) if stufe is not None else None
            except (TypeError, ValueError):
                return self._json(400, {"fehler": f"richtung -1/0/1, stufe 1-{len(STUFEN_US)}"})
            STEUERUNG.eingabe(richtung, stufe)
            self._json(200, {"ok": True})
        else:
            self._json(404, {"fehler": "Nicht gefunden"})

    def _json(self, code, daten):
        self._senden(code, json.dumps(daten).encode(), "application/json")

    def _senden(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass   # Tasten und Status-Abfragen nicht ins Terminal schreiben


def eigene_ip() -> str:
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
    global STEUERUNG
    matrix = create_matrix(brightness=60)
    STEUERUNG = Steuerung()
    stop_event = threading.Event()

    threads = [
        threading.Thread(target=anzeige_schleife, args=(STEUERUNG, matrix, stop_event), daemon=True),
        threading.Thread(target=STEUERUNG.schleife, args=(stop_event,), daemon=True),
    ]
    for t in threads:
        t.start()

    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    name = socket.gethostname()
    if not name.endswith(".local"):
        name += ".local"
    print()
    print("Fernsteuerung laeuft. Im Browser oeffnen:")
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
        for t in threads:
            t.join(timeout=1)
        STEUERUNG.beenden()
        matrix.Clear()


if __name__ == "__main__":
    main()
