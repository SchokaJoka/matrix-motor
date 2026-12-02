"""
beispiel_matrix_motor.py - Matrix und Motor zusammen.

Der Motor faehrt ein kleines Programm ab. Die LED-Matrix (128 x 64) zeigt dabei:
  linkes Panel:  Name der Fahrt, Winkel, Drehzahl und einen Fortschrittsbalken
  rechtes Panel: einen Zeiger, der sich mit der Motorwelle mitdreht

Der Fortschritt kommt echt vom ESP32 (STATUS -> 'BUSY <restliche Schritte>'),
zwischen zwei Abfragen wird die Bewegung fuer eine fluessige Anzeige geschaetzt.

Endschalter: Ist der Schalter in Fahrtrichtung gedrueckt oder stoppt der ESP32
die Fahrt dort, zeigt die Matrix "Endschalter links/rechts" und das Programm endet.

Starten:   ./start.sh beispiel_matrix_motor.py
Abbrechen: Strg+C (Motor wird gestoppt, Matrix geloescht)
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

# Ablauf: (Winkel in Grad, Drehzahl in U/min, Farbe, Name)
# Positiver Winkel = rechts (Uhrzeigersinn). Drehzahl: 7.5 bis 150 U/min.
PROGRAMM = [
    (90,   60, Color(255, 200, 0),   "Rechts"),
    (-90,  60, Color(0, 200, 255),   "Links"),
    (360,  75, Color(0, 255, 80),    "1 Runde"),
    (-180, 30, Color(255, 60, 200),  "Langsam"),
]

STATUS_INTERVALL = 0.25   # Sekunden zwischen zwei STATUS-Abfragen
FPS = 30

WEISS = Color(255, 255, 255)
GRAU = Color(60, 60, 60)
ROT = Color(255, 0, 0)
ORANGE = Color(255, 120, 0)


# ---------------------------------------------------------------- Anzeige

class Anzeige:
    """Kapselt Matrix, Zeichenflaeche und Schriften."""

    def __init__(self):
        self.matrix = create_matrix(brightness=60)
        self.canvas = self.matrix.CreateFrameCanvas()
        self.font_gross = load_font("7x13B.bdf")
        self.font = load_font("6x10.bdf")
        self.font_klein = load_font("4x6.bdf")

    def zeigen(self):
        # Fertiges Bild anzeigen. SwapOnVSync liefert die naechste freie Flaeche.
        self.canvas = self.matrix.SwapOnVSync(self.canvas)

    def meldung(self, zeile1, zeile2="", farbe=WEISS):
        self.canvas.Clear()
        graphics.DrawText(self.canvas, self.font_gross, 4, 28, farbe, zeile1)
        graphics.DrawText(self.canvas, self.font, 4, 44, WEISS, zeile2)
        self.zeigen()

    def fahrt(self, name, farbe, winkel, drehzahl, fortschritt, wellen_winkel):
        """Ein Bild waehrend einer Fahrt zeichnen."""
        c = self.canvas
        c.Clear()

        # --- linkes Panel (x 0..63): Text und Fortschrittsbalken
        graphics.DrawText(c, self.font_gross, 2, 13, farbe, name)
        graphics.DrawText(c, self.font, 2, 28, WEISS, f"{winkel:+d}°")
        graphics.DrawText(c, self.font, 2, 40, WEISS, f"{drehzahl} U/min")

        x0, x1, y0, y1 = 2, 61, 50, 58
        graphics.DrawLine(c, x0, y0, x1, y0, GRAU)
        graphics.DrawLine(c, x0, y1, x1, y1, GRAU)
        graphics.DrawLine(c, x0, y0, x0, y1, GRAU)
        graphics.DrawLine(c, x1, y0, x1, y1, GRAU)
        breite = round((x1 - x0 - 2) * fortschritt)
        for y in range(y0 + 1, y1):
            if breite > 0:
                graphics.DrawLine(c, x0 + 1, y, x0 + breite, y, farbe)

        # --- rechtes Panel (x 64..127): Zeiger wie die Motorwelle
        self._zeiger(wellen_winkel, farbe)
        self.zeigen()

    def _zeiger(self, wellen_winkel, farbe):
        c = self.canvas
        mx, my, r = 96, 32, 28
        graphics.DrawCircle(c, mx, my, r + 1, GRAU)
        for grad in (0, 90, 180, 270):          # Markierungen
            a = math.radians(grad)
            graphics.DrawLine(c,
                              round(mx + (r - 3) * math.sin(a)), round(my - (r - 3) * math.cos(a)),
                              round(mx + r * math.sin(a)), round(my - r * math.cos(a)), WEISS)
        # 0 Grad = oben, positiv = im Uhrzeigersinn (wie 'right' beim Motor)
        a = math.radians(wellen_winkel)
        graphics.DrawLine(c, mx, my,
                          round(mx + (r - 4) * math.sin(a)), round(my - (r - 4) * math.cos(a)),
                          farbe)
        graphics.DrawCircle(c, mx, my, 2, farbe)

    def loeschen(self):
        self.matrix.Clear()


# ---------------------------------------------------------------- Ablauf

def fahre_mit_anzeige(motor, anzeige, winkel, drehzahl, farbe, name, wellen_winkel):
    """
    Startet eine Fahrt ohne zu blockieren und zeichnet waehrenddessen die Anzeige.
    Gibt den neuen Winkel der Motorwelle zurueck.
    """
    steps = round(abs(winkel) / 360 * motor.steps_per_rev)
    if steps == 0:
        return wellen_winkel
    speed_us = motor.rpm_to_speed_us(drehzahl)
    schritt_dauer = 2 * speed_us / 1_000_000        # Sekunden pro Schritt
    richtung = 1 if winkel > 0 else -1
    grad_pro_schritt = 360 / motor.steps_per_rev

    motor.move("right" if winkel > 0 else "left", steps, speed_us, wait=False)

    start = time.monotonic()
    timeout = start + steps * schritt_dauer + 5
    echt_fertig = 0             # Schritte laut letzter STATUS-Antwort
    zeit_abfrage = start        # Zeitpunkt dieser Antwort
    naechste_abfrage = start + STATUS_INTERVALL

    while True:
        jetzt = time.monotonic()

        if jetzt >= naechste_abfrage:
            status = motor.status()
            zeit_abfrage = time.monotonic()
            naechste_abfrage = zeit_abfrage + STATUS_INTERVALL
            if status["limit"]:
                # Unterwegs am Endschalter gestoppt: Zeiger auf den letzten
                # bekannten Stand setzen, dann Fehler weitergeben
                gestoppt_bei = wellen_winkel + richtung * echt_fertig * grad_pro_schritt
                anzeige.fahrt(name, farbe, winkel, drehzahl, echt_fertig / steps, gestoppt_bei)
                raise MotorLimitError(status["limit"],
                                      f"Fahrt am Endschalter {status['limit']} gestoppt")
            if not status["busy"]:
                break
            echt_fertig = steps - status["remaining"]
            if jetzt > timeout:
                raise MotorTimeoutError("Motor hat die Fahrt nicht rechtzeitig beendet")

        # Zwischen den Abfragen weiterschaetzen, damit der Zeiger fluessig laeuft
        geschaetzt = echt_fertig + (time.monotonic() - zeit_abfrage) / schritt_dauer
        fertig = min(geschaetzt, steps)

        anzeige.fahrt(name, farbe, winkel, drehzahl,
                      fortschritt=fertig / steps,
                      wellen_winkel=wellen_winkel + richtung * fertig * grad_pro_schritt)
        time.sleep(1 / FPS)

    neuer_winkel = wellen_winkel + richtung * steps * grad_pro_schritt
    anzeige.fahrt(name, farbe, winkel, drehzahl, 1.0, neuer_winkel)
    return neuer_winkel


def main():
    anzeige = Anzeige()
    anzeige.meldung("Verbinde", "Bluetooth ...", Color(0, 120, 255))

    motor = create_motor()
    try:
        motor.connect()
    except MotorAuthError as e:
        print(f"Anmeldung fehlgeschlagen: {e}")
        anzeige.meldung("Passwort", "falsch", ROT)
        time.sleep(5)
        anzeige.loeschen()
        return 1
    except MotorError as e:
        print(f"Keine Verbindung: {e}")
        anzeige.meldung("BT Fehler", "ESP32 an?", ROT)
        time.sleep(5)
        anzeige.loeschen()
        return 1

    try:
        anzeige.meldung("Verbunden", "", Color(0, 255, 80))
        time.sleep(1)

        wellen_winkel = 0.0
        for winkel, drehzahl, farbe, name in PROGRAMM:
            print(f"{name}: {winkel:+d} Grad mit {drehzahl} U/min")
            wellen_winkel = fahre_mit_anzeige(motor, anzeige, winkel, drehzahl,
                                              farbe, name, wellen_winkel)
            time.sleep(0.7)

        anzeige.meldung("Fertig!", "", Color(0, 255, 80))
        time.sleep(3)
        return 0

    except KeyboardInterrupt:
        print("\nAbgebrochen mit Strg+C.")
        return 0
    except MotorLimitError as e:
        # Entweder wurde die Fahrt gar nicht gestartet (Schalter schon gedrueckt)
        # oder sie hat unterwegs am Schalter angehalten. Programm beenden.
        seite = {"left": "links", "right": "rechts"}.get(e.side, e.side)
        print(f"Endschalter {seite}: {e}")
        anzeige.meldung("Endschalter", seite, ORANGE)
        time.sleep(5)
        return 1
    except MotorError as e:
        print(f"Motor-Fehler: {e}")
        anzeige.meldung("Fehler", str(e)[:10], ROT)
        time.sleep(5)
        return 1
    finally:
        # Immer: Motor anhalten, Verbindung trennen, Matrix ausschalten
        try:
            if motor.is_connected:
                motor.stop()
        except MotorError:
            pass
        motor.close()
        anzeige.loeschen()


if __name__ == "__main__":
    sys.exit(main())
