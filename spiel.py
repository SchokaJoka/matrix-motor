"""
spiel.py - "Sternfaenger": ein kleines Spiel auf der LED-Matrix,
gesteuert ueber eine Webseite, mit dem Motor als Punktezaehler.

Spielregeln:
  - Unten auf der Matrix ist ein Balken. Mit den Knoepfen auf der Webseite
    (oder den Pfeiltasten) faehrt er nach links und rechts.
  - Gelbe Sterne fangen: +1 Punkt, der Motor dreht ein Stueck nach rechts.
  - Rote Bomben NICHT fangen, und keinen Stern verpassen: sonst -1 Leben.
  - 3 Leben. Je mehr Punkte, desto schneller faellt alles.
  - Game Over: der Motor dreht zurueck zum Start.

Toene: Ein Schrittmotor "singt" in seiner Schrittfrequenz (Schritte pro Sekunde
= 1 / (2 x speed_us)). Mit passendem speed_us spielt er also Noten, moeglich sind
etwa 25 bis 500 Hz. Stern = kurzes Piepen, Leben weg = tiefes "Bonk",
Game Over = trauriges Abwaerts-Lied, neuer Rekord = Fanfare.

Starten:   ./start.sh spiel.py          (Port 8080)
           ./start.sh spiel.py 80       (anderer Port)
Danach im Browser: http://PiMen5.local:8080
Beenden:   Strg+C

Aufbau (drei Teile laufen gleichzeitig):
  - Webserver:   liefert web/spiel.html und nimmt die Tasten entgegen
  - Spiel:       rechnet 30x pro Sekunde und zeichnet auf die Matrix
  - Motor:       arbeitet die Drehungen nacheinander ab (eigener Thread,
                 damit das Spiel nie auf Bluetooth warten muss)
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
log = logging.getLogger("spiel")

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# --- Spiel-Einstellungen
BREITE, HOEHE = 128, 64
FPS = 30
BALKEN_BREITE = 20
BALKEN_HOEHE = 3
BALKEN_Y = 60                 # oberste Zeile des Balkens
BALKEN_TEMPO = 90             # Pixel pro Sekunde
LEBEN_START = 3
BOMBEN_ANTEIL = 0.25          # so viele der fallenden Dinge sind Bomben
EINGABE_GUELTIG = 0.5         # Sekunden: so lange gilt ein Tastendruck ohne Wiederholung

# --- Motor-Einstellungen
SCHRITTE_PRO_PUNKT = 4        # 4 Schritte = 7.2 Grad pro Stern
MOTOR_SPEED_US = 1500         # schnell, damit kurze Drehungen kurz bleiben

# --- Toene: Liste von (Frequenz in Hz, Dauer in Sekunden), Frequenz 0 = Pause.
#     Moeglich sind etwa 25 bis 500 Hz (speed_us 20000 bis 1000).
TON_STERN = [(330, 0.05), (440, 0.08)]
TON_LEBEN_WEG = [(140, 0.10), (100, 0.20)]
TON_VERLOREN = [(247, 0.25), (233, 0.25), (220, 0.25), (196, 0.60)]
TON_REKORD = [(262, 0.12), (330, 0.12), (392, 0.12), (0, 0.06),
              (330, 0.10), (392, 0.10), (494, 0.40)]

# --- Formen (5x5 Pixel, Mitte = Position des Objekts)
FORM_STERN = ["..X..",
              ".XXX.",
              "XXXXX",
              ".XXX.",
              "..X.."]
FORM_BOMBE = [".XXX.",
              "XXXXX",
              "XXXXX",
              "XXXXX",
              ".XXX."]
FORM_HERZ = [".X.X.",
             "XXXXX",
             "XXXXX",
             ".XXX.",
             "..X.."]

GELB = Color(255, 200, 0)
ROT = Color(255, 30, 30)
CYAN = Color(0, 200, 255)
WEISS = Color(255, 255, 255)
GRAU = Color(70, 70, 70)
GRUEN = Color(0, 220, 80)


# ---------------------------------------------------------------- Motor als Punktezaehler

class MotorZaehler:
    """
    Nimmt Drehwuensche (in Schritten, positiv = rechts) und Toene entgegen und
    arbeitet sie in einem eigenen Thread ab. Das Spiel ruft nur dazu(),
    zurueck() oder spielen() auf und muss nie auf den Motor warten.
    """

    def __init__(self):
        self.motor = create_motor()
        self.lock = threading.Lock()
        self.ziel = 0             # wohin der Motor soll (Schritte ab Start)
        self.position = 0         # wo der Motor ist (Schritte ab Start)
        self.melodien = deque()   # Toene, die noch gespielt werden sollen
        self.verbunden = False
        self.fehler = ""

    def spielen(self, melodie, vorrang: bool = False) -> None:
        """
        Ton abspielen lassen. vorrang=True verwirft alle wartenden Toene
        (fuer Game Over). Sonst werden hoechstens 2 Toene gesammelt, damit
        sich bei vielen Sternen nichts endlos staut.
        """
        with self.lock:
            if vorrang:
                self.melodien.clear()
            elif len(self.melodien) >= 2:
                return
            self.melodien.append(melodie)

    def _melodie_spielen(self, melodie) -> None:
        """
        Jede Note ist eine kurze Fahrt mit passender Geschwindigkeit. Die Richtung
        wechselt von Note zu Note, damit der Motor nicht wegwandert. Was am Ende
        uebrig bleibt, gleicht die Schleife danach automatisch aus (ziel/position).

        Die ganze Melodie geht in einem Befehl an den ESP32 (SEQ), so spielt er
        die Noten ohne Bluetooth-Pausen dazwischen.
        """
        abschnitte = []
        netto = 0
        richtung = 1
        for frequenz, dauer in melodie:
            if frequenz <= 0:
                abschnitte.append(("pause", max(1, round(dauer * 1000))))
                continue
            speed_us = max(1000, min(20000, round(1_000_000 / (2 * frequenz))))
            schritte = max(1, round(dauer * 1_000_000 / (2 * speed_us)))
            abschnitte.append(("right" if richtung > 0 else "left", schritte, speed_us))
            netto += richtung * schritte
            richtung = -richtung

        self.motor.move_sequence(abschnitte, wait=True)
        with self.lock:
            self.position += netto

    def dazu(self, schritte: int) -> None:
        with self.lock:
            self.ziel += schritte

    def zurueck(self) -> None:
        """Zur Startposition zurueck (auch wenn gerade noch eine Drehung laeuft)."""
        with self.lock:
            self.ziel = 0

    def schleife(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            if not self.motor.is_connected:
                try:
                    self.motor.connect()
                    self.verbunden, self.fehler = True, ""
                except MotorAuthError as e:
                    # Nicht wiederholen, sonst sperrt der ESP32
                    self.verbunden, self.fehler = False, f"Anmeldung fehlgeschlagen: {e}"
                    log.error(self.fehler)
                    return
                except MotorError as e:
                    self.verbunden, self.fehler = False, str(e)
                    stop_event.wait(5)
                    continue

            with self.lock:
                melodie = self.melodien.popleft() if self.melodien else None
                schritte = self.ziel - self.position
            if melodie is None and schritte == 0:
                stop_event.wait(0.03)
                continue

            try:
                if melodie:
                    self._melodie_spielen(melodie)
                else:
                    richtung = "right" if schritte > 0 else "left"
                    self.motor.move(richtung, abs(schritte), MOTOR_SPEED_US, wait=True)
                    with self.lock:
                        self.position += schritte
            except MotorLimitError as e:
                # Am Endschalter: Position gilt ab hier als neuer Start
                log.warning("Endschalter %s, Zaehler wird zurueckgesetzt", e.side)
                with self.lock:
                    self.position = 0
                    self.ziel = 0
            except MotorError as e:
                log.warning("Motor: %s", e)
                self.verbunden = self.motor.is_connected
                self.fehler = str(e)

    def beenden(self) -> None:
        try:
            if self.motor.is_connected:
                self.motor.stop()
        except MotorError:
            pass
        self.motor.close()


# ---------------------------------------------------------------- Spiel

class Spiel:
    def __init__(self, zaehler: MotorZaehler):
        self.zaehler = zaehler
        self.lock = threading.Lock()
        self.zustand = "warten"       # "warten" -> "laeuft" -> "vorbei"
        self.punkte = 0
        self.rekord = 0
        self.leben = LEBEN_START
        self.balken_x = (BREITE - BALKEN_BREITE) / 2
        self.dinge = []               # [x, y, ist_bombe]
        self.bis_naechstes = 0.0
        self.blitz = 0.0              # roter Rand nach Lebensverlust
        self.links_bis = 0.0          # Taste gilt bis zu diesem Zeitpunkt
        self.rechts_bis = 0.0

    # --- von der Webseite aufgerufen

    def eingabe(self, links: bool, rechts: bool) -> None:
        bis = time.monotonic() + EINGABE_GUELTIG
        with self.lock:
            self.links_bis = bis if links else 0.0
            self.rechts_bis = bis if rechts else 0.0

    def starten(self) -> None:
        with self.lock:
            if self.zustand == "laeuft":
                return
            self.zustand = "laeuft"
            self.punkte = 0
            self.leben = LEBEN_START
            self.dinge = []
            self.bis_naechstes = 0.5
            self.balken_x = (BREITE - BALKEN_BREITE) / 2
        log.info("Neues Spiel")

    def als_dict(self) -> dict:
        with self.lock:
            return {
                "zustand": self.zustand,
                "punkte": self.punkte,
                "rekord": self.rekord,
                "leben": self.leben,
                "motor_verbunden": self.zaehler.verbunden,
                "motor_fehler": self.zaehler.fehler,
            }

    # --- Spiellogik

    def tempo(self) -> float:
        """Fallgeschwindigkeit in Pixel pro Sekunde, steigt mit den Punkten."""
        return 18 + self.punkte * 1.5

    def schritt(self, dt: float) -> None:
        with self.lock:
            self.blitz = max(0.0, self.blitz - dt)
            if self.zustand != "laeuft":
                return

            # Balken bewegen
            jetzt = time.monotonic()
            richtung = (jetzt < self.rechts_bis) - (jetzt < self.links_bis)
            self.balken_x += richtung * BALKEN_TEMPO * dt
            self.balken_x = max(0.0, min(BREITE - BALKEN_BREITE, self.balken_x))

            # Neue Sterne/Bomben
            self.bis_naechstes -= dt
            if self.bis_naechstes <= 0:
                self.dinge.append([random.randint(3, BREITE - 4), -3.0,
                                   random.random() < BOMBEN_ANTEIL])
                self.bis_naechstes = max(0.35, 1.3 - self.punkte * 0.03)

            # Fallen lassen und pruefen
            tempo = self.tempo()
            bleiben = []
            for ding in self.dinge:
                ding[1] += tempo * dt
                x, y, bombe = ding
                # Objekt ist 5x5: Unterkante y+2 beruehrt den Balken
                gefangen = (BALKEN_Y - 3 <= y <= BALKEN_Y and
                            self.balken_x - 2 <= x <= self.balken_x + BALKEN_BREITE + 1)
                if gefangen:
                    if bombe:
                        self._leben_weg()
                    else:
                        self.punkte += 1
                        self.zaehler.dazu(SCHRITTE_PRO_PUNKT)
                        self.zaehler.spielen(TON_STERN)
                elif y > HOEHE + 3:
                    if not bombe:
                        self._leben_weg()      # Stern verpasst
                else:
                    bleiben.append(ding)
            self.dinge = bleiben

            if self.leben <= 0:
                self.zustand = "vorbei"
                neuer_rekord = self.punkte > self.rekord
                self.rekord = max(self.rekord, self.punkte)
                self.zaehler.spielen(TON_REKORD if neuer_rekord else TON_VERLOREN, vorrang=True)
                self.dinge = []
                self.zaehler.zurueck()
                log.info("Game Over mit %d Punkten", self.punkte)

    def _leben_weg(self) -> None:
        self.leben -= 1
        self.blitz = 0.3
        self.zaehler.spielen(TON_LEBEN_WEG)

    # --- Zeichnen

    @staticmethod
    def _mitte(canvas, font, zeichen_breite, y, farbe, text):
        """Text waagrecht zentriert zeichnen (Schriften mit fester Zeichenbreite)."""
        graphics.DrawText(canvas, font, (BREITE - len(text) * zeichen_breite) // 2, y, farbe, text)

    def zeichnen(self, canvas, font, klein) -> None:
        with self.lock:
            canvas.Clear()

            if self.blitz > 0:              # roter Rahmen nach Lebensverlust
                graphics.DrawLine(canvas, 0, 0, BREITE - 1, 0, ROT)
                graphics.DrawLine(canvas, 0, HOEHE - 1, BREITE - 1, HOEHE - 1, ROT)
                graphics.DrawLine(canvas, 0, 0, 0, HOEHE - 1, ROT)
                graphics.DrawLine(canvas, BREITE - 1, 0, BREITE - 1, HOEHE - 1, ROT)

            if self.zustand == "warten":
                self._mitte(canvas, font, 9, 20, GELB, "Sternfaenger")
                self._mitte(canvas, klein, 6, 42, WEISS, "Webseite oeffnen")
                self._mitte(canvas, klein, 6, 54, WEISS, "und Start druecken")
                return

            if self.zustand == "vorbei":
                self._mitte(canvas, font, 9, 18, ROT, "Game Over")
                self._mitte(canvas, font, 9, 38, WEISS, f"Punkte {self.punkte}")
                self._mitte(canvas, klein, 6, 56, GRAU, f"Rekord {self.rekord}")
                return

            # Punkte und Leben
            graphics.DrawText(canvas, klein, 2, 9, WEISS, str(self.punkte))
            for i in range(self.leben):
                self._form(canvas, FORM_HERZ, BREITE - 5 - i * 7, 3, (255, 30, 30))

            # Sterne und Bomben (5x5, mit weisser Zuendschnur auf der Bombe)
            for x, y, bombe in self.dinge:
                xi, yi = int(x), int(y)
                if bombe:
                    self._form(canvas, FORM_BOMBE, xi, yi, (255, 30, 30))
                    self._pixel(canvas, xi + 1, yi - 3, 255, 255, 255)
                else:
                    self._form(canvas, FORM_STERN, xi, yi, (255, 200, 0))

            # Balken
            bx = int(self.balken_x)
            for zeile in range(BALKEN_HOEHE):
                graphics.DrawLine(canvas, bx, BALKEN_Y + zeile,
                                  bx + BALKEN_BREITE - 1, BALKEN_Y + zeile, CYAN)

    @classmethod
    def _form(cls, canvas, form, mx, my, rgb):
        """Zeichnet eine 5x5-Form (Liste von Zeilen, X = Pixel) mit Mitte bei mx, my."""
        for dy, zeile in enumerate(form):
            for dx, zeichen in enumerate(zeile):
                if zeichen == "X":
                    cls._pixel(canvas, mx + dx - 2, my + dy - 2, *rgb)

    @staticmethod
    def _pixel(canvas, x, y, r, g, b):
        if 0 <= x < BREITE and 0 <= y < HOEHE:
            canvas.SetPixel(x, y, r, g, b)


def spiel_schleife(spiel: Spiel, matrix, stop_event: threading.Event) -> None:
    canvas = matrix.CreateFrameCanvas()
    font = load_font("9x18B.bdf")
    klein = load_font("6x10.bdf")
    letzte = time.monotonic()
    while not stop_event.is_set():
        jetzt = time.monotonic()
        dt = min(jetzt - letzte, 0.1)     # bei Ruckler nicht durch Dinge "springen"
        letzte = jetzt
        spiel.schritt(dt)
        spiel.zeichnen(canvas, font, klein)
        canvas = matrix.SwapOnVSync(canvas)
        time.sleep(max(0.0, 1 / FPS - (time.monotonic() - jetzt)))


# ---------------------------------------------------------------- Webserver

SPIEL = None   # wird in main() gesetzt


class Handler(BaseHTTPRequestHandler):

    def do_GET(self):
        if self.path in ("/", "/spiel.html"):
            with open(os.path.join(WEB_DIR, "spiel.html"), "rb") as f:
                self._senden(200, f.read(), "text/html; charset=utf-8")
        elif self.path == "/api/spiel":
            self._json(200, SPIEL.als_dict())
        else:
            self._json(404, {"fehler": "Nicht gefunden"})

    def do_POST(self):
        try:
            laenge = int(self.headers.get("Content-Length", 0))
            daten = json.loads(self.rfile.read(laenge) or b"{}")
        except ValueError:
            return self._json(400, {"fehler": "Ungueltige Anfrage"})

        if self.path == "/api/eingabe":
            SPIEL.eingabe(bool(daten.get("links")), bool(daten.get("rechts")))
            self._json(200, {"ok": True})
        elif self.path == "/api/start":
            SPIEL.starten()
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
    global SPIEL
    matrix = create_matrix(brightness=60)
    zaehler = MotorZaehler()
    SPIEL = Spiel(zaehler)
    stop_event = threading.Event()

    threads = [
        threading.Thread(target=spiel_schleife, args=(SPIEL, matrix, stop_event), daemon=True),
        threading.Thread(target=zaehler.schleife, args=(stop_event,), daemon=True),
    ]
    for t in threads:
        t.start()

    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    name = socket.gethostname()
    if not name.endswith(".local"):
        name += ".local"
    print()
    print("Sternfaenger laeuft. Im Browser oeffnen:")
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
        threads[0].join(timeout=1)
        zaehler.beenden()
        matrix.Clear()


if __name__ == "__main__":
    main()
