"""
esp32_motor.py - Ansteuerung des ESP32-Schrittmotors per Bluetooth.

Die Verbindung ist mit einem Passwort geschuetzt (Challenge-Response,
HMAC-SHA256). Das Passwort selbst wird dabei nie uebertragen.

Der ESP32 ueberwacht zwei Endschalter. Ist der Schalter in Fahrtrichtung
ausgeloest, lehnt er die Fahrt ab oder stoppt unterwegs. Beides meldet
diese Bibliothek als MotorLimitError.

Beispiel:
    from esp32_motor import Esp32Motor, MotorLimitError

    with Esp32Motor("E4:65:B8:82:F7:CE", password="geheim") as motor:
        try:
            motor.rotate_degrees(90)
        except MotorLimitError as e:
            print("Endschalter erreicht:", e.side)
"""

import hashlib
import hmac
import logging
import socket
import threading
import time

log = logging.getLogger(__name__)

MIN_SPEED_US = 600     # muss zur Firmware passen (MIN_SPEED_US im .ino)
MAX_SPEED_US = 20000
MAX_STEPS = 100_000
MAX_PAUSE_MS = 10_000
QUEUE_SIZE = 64        # Platz in der Warteschlange des ESP32
SEQ_CHUNK = 16         # Abschnitte pro SEQ-Zeile


# ---------------------------------------------------------------- Fehler

class MotorError(Exception):
    """Basisklasse fuer alle Fehler dieser Bibliothek."""


class MotorConnectionError(MotorError):
    """Bluetooth-Verbindung fehlgeschlagen oder abgebrochen."""


class MotorAuthError(MotorError):
    """Passwort falsch oder Anmeldung gesperrt."""


class MotorBusyError(MotorError):
    """Motor faehrt noch, neuer Fahrbefehl wurde abgelehnt."""


class MotorCommandError(MotorError):
    """ESP32 hat den Befehl als ungueltig abgelehnt."""


class MotorTimeoutError(MotorError):
    """Keine rechtzeitige Antwort vom ESP32."""


class MotorLimitError(MotorError):
    """
    Endschalter ausgeloest: Fahrt abgelehnt oder unterwegs gestoppt.
    side: "left" oder "right"
    """

    def __init__(self, side: str, message: str = None):
        self.side = side
        super().__init__(message or f"Endschalter {side} ausgeloest")


# ---------------------------------------------------------------- Motor

class Esp32Motor:
    def __init__(self, mac: str, password: str, channel: int = 1,
                 steps_per_rev: int = 200, default_speed_us: int = 1500,
                 connect_retries: int = 3, response_timeout: float = 5.0):
        self.mac = mac
        self.password = password
        self.channel = channel
        self.steps_per_rev = steps_per_rev
        self.default_speed_us = default_speed_us
        self.connect_retries = connect_retries
        self.response_timeout = response_timeout

        self._sock = None
        self._buffer = b""
        self._moving = False
        self._expected_end = 0.0
        self._limit_hit = None          # "left" / "right" / None
        self._lock = threading.RLock()

    # ------------------------------------------------ Verbindung

    def connect(self) -> None:
        """Baut die Bluetooth-Verbindung auf und meldet sich an."""
        with self._lock:
            if self._sock:
                return
            last_error = None
            for attempt in range(1, self.connect_retries + 1):
                sock = None
                try:
                    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM,
                                         socket.BTPROTO_RFCOMM)
                    sock.settimeout(10)
                    sock.connect((self.mac, self.channel))
                    self._sock = sock
                    self._buffer = b""
                    log.info("Verbunden mit %s", self.mac)

                    # Anmelden (bei falschem Passwort kein erneuter Versuch)
                    self._authenticate()

                    # Zustand abgleichen, falls der Motor noch faehrt
                    self._moving = self._parse_status(self._command("STATUS"))["busy"]
                    return
                except OSError as e:
                    last_error = e
                    log.warning("Verbindungsversuch %d/%d fehlgeschlagen: %s",
                                attempt, self.connect_retries, e)
                    if sock:
                        sock.close()
                    self._sock = None
                    time.sleep(2)
            raise MotorConnectionError(f"ESP32 {self.mac} nicht erreichbar: {last_error}")

    def close(self) -> None:
        """Trennt die Verbindung."""
        with self._lock:
            if self._sock:
                try:
                    self._sock.close()
                finally:
                    self._sock = None
                log.info("Verbindung getrennt.")

    @property
    def is_connected(self) -> bool:
        return self._sock is not None

    @property
    def is_moving(self) -> bool:
        """Letzter bekannter Zustand (ohne Nachfrage beim ESP32)."""
        return self._moving

    @property
    def stopped_at_limit(self):
        """
        "left" / "right", wenn die letzte Fahrt an einem Endschalter gestoppt hat,
        sonst None. Wird beim naechsten erfolgreich gestarteten move() zurueckgesetzt.
        """
        return self._limit_hit

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------ Fahrbefehle

    def move(self, direction: str, steps: int, speed_us: int = None,
             wait: bool = True) -> None:
        """
        Faehrt eine Anzahl Schritte.
        direction: "right" (Uhrzeigersinn) oder "left"
        speed_us:  Halbperiode in Mikrosekunden, kleiner = schneller
        wait:      True = blockiert bis die Fahrt fertig ist

        Wirft MotorLimitError, wenn der Endschalter in Fahrtrichtung schon
        ausgeloest ist oder (bei wait=True) die Fahrt dort gestoppt hat.
        """
        direction = direction.lower()
        if direction not in ("left", "right"):
            raise ValueError("direction muss 'left' oder 'right' sein")
        steps = int(steps)
        if not 1 <= steps <= MAX_STEPS:
            raise ValueError(f"steps muss zwischen 1 und {MAX_STEPS} liegen")
        speed_us = int(speed_us or self.default_speed_us)
        if not MIN_SPEED_US <= speed_us <= MAX_SPEED_US:
            raise ValueError(f"speed_us muss zwischen {MIN_SPEED_US} und {MAX_SPEED_US} liegen")

        with self._lock:
            # Kein automatisches Wiederholen: ein doppelter MOVE wuerde doppelt fahren
            answer = self._command(f"MOVE {direction} {steps} {speed_us}")
            if answer == "OK":
                self._moving = True
                self._limit_hit = None
                self._expected_end = time.monotonic() + steps * 2 * speed_us / 1_000_000
                log.info("Fahrt gestartet: %s, %d Schritte, %d us", direction, steps, speed_us)
            elif answer.startswith("BUSY"):
                raise MotorBusyError(f"Motor faehrt noch ({answer})")
            elif answer.startswith("ERR limit"):
                side = answer.split()[-1]
                raise MotorLimitError(
                    side, f"Endschalter {side} ist ausgeloest, Fahrt nach {direction} nicht erlaubt")
            elif answer.startswith("ERR"):
                raise MotorCommandError(answer[4:])
            else:
                raise MotorError(f"Unerwartete Antwort: {answer}")

            if wait:
                self.wait_until_done()

    def move_sequence(self, segments, wait: bool = True) -> None:
        """
        Schickt mehrere Fahrten gebuendelt. Der ESP32 spielt sie direkt
        hintereinander ab, ohne Bluetooth-Rundreise dazwischen.

        segments: Liste aus
            ("right" / "left", steps, speed_us)   Fahrt
            ("pause", ms)                         Pause, Motor steht

        Laeuft schon eine Fahrt, werden die Abschnitte hinten angehaengt.
        Lange Listen werden in Stuecken nachgeschoben, sobald der ESP32 Platz hat.
        Ein Endschalter stoppt die ganze Folge (MotorLimitError).
        """
        parts, duration = [], 0.0
        for seg in segments:
            text, seconds = self._format_segment(seg)
            parts.append(text)
            duration += seconds
        if not parts:
            return

        with self._lock:
            self._limit_hit = None
            for i in range(0, len(parts), SEQ_CHUNK):
                chunk = parts[i:i + SEQ_CHUNK]
                if i > 0:
                    self._wait_for_queue_space(len(chunk))
                answer = self._command("SEQ " + ";".join(chunk))
                if answer == "OK":
                    self._moving = True
                elif answer.startswith("ERR limit"):
                    side = answer.split()[-1]
                    raise MotorLimitError(side, f"Endschalter {side} ist ausgeloest")
                elif answer.startswith("ERR queue full"):
                    raise MotorBusyError(f"Warteschlange des ESP32 voll ({answer})")
                elif answer.startswith("ERR"):
                    raise MotorCommandError(answer[4:])
                else:
                    raise MotorError(f"Unerwartete Antwort: {answer}")
            # Obere Schranke, nur fuer den Timeout in wait_until_done()
            self._expected_end = max(self._expected_end, time.monotonic()) + duration
            log.info("Folge gestartet: %d Abschnitte, ca. %.2f s", len(parts), duration)

            if wait:
                self.wait_until_done()

    @staticmethod
    def _format_segment(seg) -> tuple:
        """Prueft einen Abschnitt, liefert (Text fuer SEQ, Dauer in Sekunden)."""
        kind = str(seg[0]).lower()
        if kind == "pause":
            ms = int(seg[1])
            if not 1 <= ms <= MAX_PAUSE_MS:
                raise ValueError(f"Pause muss zwischen 1 und {MAX_PAUSE_MS} ms liegen")
            return f"pause {ms}", ms / 1000
        if kind not in ("left", "right"):
            raise ValueError("Abschnitt muss 'left', 'right' oder 'pause' sein")
        steps, speed_us = int(seg[1]), int(seg[2])
        if not 1 <= steps <= MAX_STEPS:
            raise ValueError(f"steps muss zwischen 1 und {MAX_STEPS} liegen")
        if not MIN_SPEED_US <= speed_us <= MAX_SPEED_US:
            raise ValueError(f"speed_us muss zwischen {MIN_SPEED_US} und {MAX_SPEED_US} liegen")
        return f"{kind} {steps} {speed_us}", steps * 2 * speed_us / 1_000_000

    def _wait_for_queue_space(self, needed: int) -> None:
        """Wartet, bis in der Warteschlange des ESP32 Platz fuer 'needed' Abschnitte ist."""
        while True:
            status = self._parse_status(self._command("STATUS"))
            if self._limit_hit:
                raise MotorLimitError(self._limit_hit,
                                      f"Folge am Endschalter {self._limit_hit} gestoppt")
            if not status["busy"] or QUEUE_SIZE - status["queued"] >= needed:
                return
            time.sleep(0.05)

    def rotate_degrees(self, degrees: float, speed_us: int = None, wait: bool = True) -> None:
        """Dreht um einen Winkel. Positiv = rechts, negativ = links."""
        steps = round(abs(degrees) / 360 * self.steps_per_rev)
        if steps == 0:
            return
        self.move("right" if degrees > 0 else "left", steps, speed_us, wait)

    def rotate_revolutions(self, revolutions: float, speed_us: int = None,
                           wait: bool = True) -> None:
        """Dreht um ganze oder halbe Umdrehungen. Positiv = rechts."""
        self.rotate_degrees(revolutions * 360, speed_us, wait)

    def rpm_to_speed_us(self, rpm: float) -> int:
        """Rechnet Umdrehungen pro Minute in speed_us um."""
        return round(60_000_000 / (rpm * self.steps_per_rev * 2))

    def wait_until_done(self, timeout: float = None) -> None:
        """
        Blockiert, bis der ESP32 'DONE' oder 'LIMIT' meldet.
        Wirft MotorLimitError, wenn die letzte Fahrt an einem Endschalter gestoppt hat.
        """
        with self._lock:
            if self._moving:
                if timeout is None:
                    timeout = max(self._expected_end - time.monotonic(), 0) + 5
                deadline = time.monotonic() + timeout
                while self._moving:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise MotorTimeoutError("Motor hat die Fahrt nicht rechtzeitig beendet")
                    answer = self._read_line(remaining)
                    if answer == "DONE":
                        self._moving = False
                        log.info("Fahrt beendet.")
                    elif answer.startswith("LIMIT "):
                        self._handle_limit_message(answer)
                    elif answer:
                        log.debug("Unerwartete Nachricht beim Warten: %s", answer)

            if self._limit_hit:
                raise MotorLimitError(self._limit_hit,
                                      f"Fahrt am Endschalter {self._limit_hit} gestoppt")

    def stop(self) -> None:
        """Stoppt den Motor sofort."""
        with self._lock:
            answer = self._command_with_reconnect("STOP")
            if answer != "STOPPED":
                raise MotorError(f"Unerwartete Antwort auf STOP: {answer}")
            self._moving = False
            log.info("Motor gestoppt.")

    def status(self) -> dict:
        """
        Fragt den ESP32: {'busy': bool, 'remaining': int, 'limit': "left"/"right"/None}
        'limit' zeigt, ob die letzte Fahrt an einem Endschalter gestoppt hat.
        """
        with self._lock:
            result = self._parse_status(self._command_with_reconnect("STATUS"))
            self._moving = result["busy"]
            result["limit"] = self._limit_hit
            return result

    def limits(self) -> dict:
        """Fragt den aktuellen Zustand der Endschalter: {'left': bool, 'right': bool}"""
        with self._lock:
            answer = self._command_with_reconnect("LIMITS")
            parts = answer.split()
            if len(parts) != 3 or parts[0] != "LIMITS":
                raise MotorError(f"Unerwartete Antwort auf LIMITS: {answer}")
            return {"left": parts[1] == "1", "right": parts[2] == "1"}

    # ------------------------------------------------ intern

    def _handle_limit_message(self, answer: str) -> None:
        """Verarbeitet 'LIMIT left' / 'LIMIT right' vom ESP32."""
        side = answer.split()[1] if len(answer.split()) > 1 else "?"
        self._moving = False
        self._limit_hit = side
        log.warning("Fahrt am Endschalter %s gestoppt.", side)

    def _authenticate(self) -> None:
        """Challenge-Response-Anmeldung: das Passwort wird nie gesendet."""
        answer = self._command("HELLO")
        if not answer.startswith("CHALLENGE "):
            self.close()
            if answer == "ERR locked":
                raise MotorAuthError("Anmeldung gesperrt (zu viele Fehlversuche). "
                                     "30 Sekunden warten.")
            raise MotorAuthError(f"Anmeldung nicht moeglich: {answer}")

        nonce = answer.split(" ", 1)[1]
        digest = hmac.new(self.password.encode(), nonce.encode(),
                          hashlib.sha256).hexdigest()

        answer = self._command(f"AUTH {digest}")
        if answer != "AUTH OK":
            self.close()
            if answer == "AUTH FAIL":
                raise MotorAuthError("Passwort falsch.")
            raise MotorAuthError(f"Anmeldung abgelehnt: {answer}")
        log.info("Anmeldung erfolgreich.")

    @staticmethod
    def _parse_status(answer: str) -> dict:
        if answer == "IDLE":
            return {"busy": False, "remaining": 0, "queued": 0}
        if answer.startswith("BUSY"):
            parts = answer.split()
            # Aeltere Firmware schickt nur "BUSY <schritte>"
            queued = int(parts[2]) if len(parts) > 2 else 0
            return {"busy": True, "remaining": int(parts[1]), "queued": queued}
        raise MotorError(f"Unerwartete Status-Antwort: {answer}")

    def _ensure_connected(self) -> None:
        if self._sock is None:
            self.connect()

    def _command_with_reconnect(self, line: str) -> str:
        """Nur fuer Befehle, die man gefahrlos wiederholen kann (STATUS, STOP, LIMITS)."""
        try:
            return self._command(line)
        except MotorConnectionError:
            log.warning("Verbindung verloren, verbinde neu ...")
            self.close()
            self.connect()
            return self._command(line)

    def _command(self, line: str, timeout: float = None) -> str:
        """Sendet eine Zeile und liefert die erste Antwort, die kein DONE/LIMIT ist."""
        self._ensure_connected()
        self._send_line(line)
        deadline = time.monotonic() + (timeout or self.response_timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MotorTimeoutError(f"Keine Antwort auf '{line.split()[0]}'")
            answer = self._read_line(remaining)
            if answer == "DONE":
                # Gehoert zu einer frueheren Fahrt
                self._moving = False
                continue
            if answer.startswith("LIMIT "):
                # Gehoert ebenfalls zu einer frueheren Fahrt
                self._handle_limit_message(answer)
                continue
            if answer:
                return answer

    def _send_line(self, line: str) -> None:
        if self._sock is None:
            raise MotorConnectionError("Nicht verbunden")
        try:
            self._sock.sendall((line + "\n").encode())
        except OSError as e:
            self.close()
            raise MotorConnectionError(f"Senden fehlgeschlagen: {e}") from e

    def _read_line(self, timeout: float) -> str:
        if self._sock is None:
            raise MotorConnectionError("Nicht verbunden")
        self._sock.settimeout(timeout)
        try:
            while b"\n" not in self._buffer:
                chunk = self._sock.recv(256)
                if not chunk:
                    raise ConnectionError("ESP32 hat die Verbindung getrennt")
                self._buffer += chunk
        except socket.timeout as e:
            raise MotorTimeoutError(f"Keine Antwort innerhalb von {timeout:.1f} s") from e
        except OSError as e:
            self.close()
            raise MotorConnectionError(f"Verbindung abgebrochen: {e}") from e
        line, self._buffer = self._buffer.split(b"\n", 1)
        return line.decode(errors="ignore").strip()