"""
esp32_motor.py - Control the ESP32 stepper motor over Bluetooth.

The connection is protected by a password (challenge-response,
HMAC-SHA256). The password itself is never transmitted.

The ESP32 monitors two limit switches. If the switch in the direction of
travel is triggered, it rejects the move or stops on the way. This library
reports both as MotorLimitError.

Example:
    from esp32_motor import Esp32Motor, MotorLimitError

    with Esp32Motor("E4:65:B8:82:F7:CE", password="secret") as motor:
        try:
            motor.rotate_degrees(90)
        except MotorLimitError as e:
            print("Limit switch reached:", e.side)
"""

import hashlib
import hmac
import logging
import socket
import threading
import time

log = logging.getLogger(__name__)

MIN_SPEED_US = 600     # must match the firmware (MIN_SPEED_US in the .ino)
MAX_SPEED_US = 20000
MAX_STEPS = 100_000
MAX_PAUSE_MS = 10_000
QUEUE_SIZE = 64        # size of the ESP32's move queue
SEQ_CHUNK = 16         # segments per SEQ line


# ---------------------------------------------------------------- Errors

class MotorError(Exception):
    """Base class for all errors of this library."""


class MotorConnectionError(MotorError):
    """Bluetooth connection failed or was lost."""


class MotorAuthError(MotorError):
    """Wrong password or login locked."""


class MotorBusyError(MotorError):
    """Motor is still moving, the new move command was rejected."""


class MotorCommandError(MotorError):
    """The ESP32 rejected the command as invalid."""


class MotorTimeoutError(MotorError):
    """No answer from the ESP32 in time."""


class MotorLimitError(MotorError):
    """
    Limit switch triggered: move rejected or stopped on the way.
    side: "left" or "right"
    """

    def __init__(self, side: str, message: str = None):
        self.side = side
        super().__init__(message or f"Limit switch {side} triggered")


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

    # ------------------------------------------------ Connection

    def connect(self) -> None:
        """Opens the Bluetooth connection and logs in."""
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
                    log.info("Connected to %s", self.mac)

                    # Log in (no retry on a wrong password)
                    self._authenticate()

                    # Sync state in case the motor is still moving
                    self._moving = self._parse_status(self._command("STATUS"))["busy"]
                    return
                except OSError as e:
                    last_error = e
                    log.warning("Connection attempt %d/%d failed: %s",
                                attempt, self.connect_retries, e)
                    if sock:
                        sock.close()
                    self._sock = None
                    time.sleep(2)
            raise MotorConnectionError(f"ESP32 {self.mac} not reachable: {last_error}")

    def close(self) -> None:
        """Closes the connection."""
        with self._lock:
            if self._sock:
                try:
                    self._sock.close()
                finally:
                    self._sock = None
                log.info("Disconnected.")

    @property
    def is_connected(self) -> bool:
        return self._sock is not None

    @property
    def is_moving(self) -> bool:
        """Last known state (without asking the ESP32)."""
        return self._moving

    @property
    def stopped_at_limit(self):
        """
        "left" / "right" if the last move stopped at a limit switch,
        otherwise None. Reset by the next successfully started move().
        """
        return self._limit_hit

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------ Move commands

    def move(self, direction: str, steps: int, speed_us: int = None,
             wait: bool = True) -> None:
        """
        Moves a number of steps.
        direction: "right" (clockwise) or "left"
        speed_us:  half period in microseconds, smaller = faster
        wait:      True = block until the move is finished

        Raises MotorLimitError if the limit switch in the direction of travel
        is already triggered or (with wait=True) the move stopped there.
        """
        direction = direction.lower()
        if direction not in ("left", "right"):
            raise ValueError("direction must be 'left' or 'right'")
        steps = int(steps)
        if not 1 <= steps <= MAX_STEPS:
            raise ValueError(f"steps must be between 1 and {MAX_STEPS}")
        speed_us = int(speed_us or self.default_speed_us)
        if not MIN_SPEED_US <= speed_us <= MAX_SPEED_US:
            raise ValueError(f"speed_us must be between {MIN_SPEED_US} and {MAX_SPEED_US}")

        with self._lock:
            # No automatic retry: a duplicated MOVE would move twice
            answer = self._command(f"MOVE {direction} {steps} {speed_us}")
            if answer == "OK":
                self._moving = True
                self._limit_hit = None
                self._expected_end = time.monotonic() + steps * 2 * speed_us / 1_000_000
                log.info("Move started: %s, %d steps, %d us", direction, steps, speed_us)
            elif answer.startswith("BUSY"):
                raise MotorBusyError(f"Motor is still moving ({answer})")
            elif answer.startswith("ERR limit"):
                side = answer.split()[-1]
                raise MotorLimitError(
                    side, f"Limit switch {side} is triggered, moving {direction} not allowed")
            elif answer.startswith("ERR"):
                raise MotorCommandError(answer[4:])
            else:
                raise MotorError(f"Unexpected answer: {answer}")

            if wait:
                self.wait_until_done()

    def move_sequence(self, segments, wait: bool = True) -> None:
        """
        Sends several moves as one batch. The ESP32 plays them back to back,
        without a Bluetooth round trip in between.

        segments: list of
            ("right" / "left", steps, speed_us)   move
            ("pause", ms)                         pause, motor stands still

        If a move is already running, the segments are appended to the queue.
        Long lists are sent in chunks as soon as the ESP32 has room.
        A limit switch stops the whole sequence (MotorLimitError).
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
                    raise MotorLimitError(side, f"Limit switch {side} is triggered")
                elif answer.startswith("ERR queue full"):
                    raise MotorBusyError(f"ESP32 queue is full ({answer})")
                elif answer.startswith("ERR"):
                    raise MotorCommandError(answer[4:])
                else:
                    raise MotorError(f"Unexpected answer: {answer}")
            # Upper bound, only used for the timeout in wait_until_done()
            self._expected_end = max(self._expected_end, time.monotonic()) + duration
            log.info("Sequence started: %d segments, about %.2f s", len(parts), duration)

            if wait:
                self.wait_until_done()

    @staticmethod
    def _format_segment(seg) -> tuple:
        """Validates a segment, returns (text for SEQ, duration in seconds)."""
        kind = str(seg[0]).lower()
        if kind == "pause":
            ms = int(seg[1])
            if not 1 <= ms <= MAX_PAUSE_MS:
                raise ValueError(f"pause must be between 1 and {MAX_PAUSE_MS} ms")
            return f"pause {ms}", ms / 1000
        if kind not in ("left", "right"):
            raise ValueError("segment must be 'left', 'right' or 'pause'")
        steps, speed_us = int(seg[1]), int(seg[2])
        if not 1 <= steps <= MAX_STEPS:
            raise ValueError(f"steps must be between 1 and {MAX_STEPS}")
        if not MIN_SPEED_US <= speed_us <= MAX_SPEED_US:
            raise ValueError(f"speed_us must be between {MIN_SPEED_US} and {MAX_SPEED_US}")
        return f"{kind} {steps} {speed_us}", steps * 2 * speed_us / 1_000_000

    def _wait_for_queue_space(self, needed: int) -> None:
        """Waits until the ESP32 queue has room for 'needed' segments."""
        while True:
            status = self._parse_status(self._command("STATUS"))
            if self._limit_hit:
                raise MotorLimitError(self._limit_hit,
                                      f"Sequence stopped at limit switch {self._limit_hit}")
            if not status["busy"] or QUEUE_SIZE - status["queued"] >= needed:
                return
            time.sleep(0.05)

    def rotate_degrees(self, degrees: float, speed_us: int = None, wait: bool = True) -> None:
        """Rotates by an angle. Positive = right, negative = left."""
        steps = round(abs(degrees) / 360 * self.steps_per_rev)
        if steps == 0:
            return
        self.move("right" if degrees > 0 else "left", steps, speed_us, wait)

    def rotate_revolutions(self, revolutions: float, speed_us: int = None,
                           wait: bool = True) -> None:
        """Rotates by whole or partial revolutions. Positive = right."""
        self.rotate_degrees(revolutions * 360, speed_us, wait)

    def rpm_to_speed_us(self, rpm: float) -> int:
        """Converts revolutions per minute to speed_us."""
        return round(60_000_000 / (rpm * self.steps_per_rev * 2))

    def wait_until_done(self, timeout: float = None) -> None:
        """
        Blocks until the ESP32 reports 'DONE' or 'LIMIT'.
        Raises MotorLimitError if the last move stopped at a limit switch.
        """
        with self._lock:
            if self._moving:
                if timeout is None:
                    timeout = max(self._expected_end - time.monotonic(), 0) + 5
                deadline = time.monotonic() + timeout
                while self._moving:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise MotorTimeoutError("Motor did not finish the move in time")
                    answer = self._read_line(remaining)
                    if answer == "DONE":
                        self._moving = False
                        log.info("Move finished.")
                    elif answer.startswith("LIMIT "):
                        self._handle_limit_message(answer)
                    elif answer:
                        log.debug("Unexpected message while waiting: %s", answer)

            if self._limit_hit:
                raise MotorLimitError(self._limit_hit,
                                      f"Move stopped at limit switch {self._limit_hit}")

    def stop(self) -> None:
        """Stops the motor immediately."""
        with self._lock:
            answer = self._command_with_reconnect("STOP")
            if answer != "STOPPED":
                raise MotorError(f"Unexpected answer to STOP: {answer}")
            self._moving = False
            log.info("Motor stopped.")

    def status(self) -> dict:
        """
        Asks the ESP32: {'busy': bool, 'remaining': int, 'queued': int,
                         'limit': "left"/"right"/None}
        'limit' shows whether the last move stopped at a limit switch.
        """
        with self._lock:
            result = self._parse_status(self._command_with_reconnect("STATUS"))
            self._moving = result["busy"]
            result["limit"] = self._limit_hit
            return result

    def limits(self) -> dict:
        """Asks for the current state of the limit switches: {'left': bool, 'right': bool}"""
        with self._lock:
            answer = self._command_with_reconnect("LIMITS")
            parts = answer.split()
            if len(parts) != 3 or parts[0] != "LIMITS":
                raise MotorError(f"Unexpected answer to LIMITS: {answer}")
            return {"left": parts[1] == "1", "right": parts[2] == "1"}

    # ------------------------------------------------ Internal

    def _handle_limit_message(self, answer: str) -> None:
        """Handles 'LIMIT left' / 'LIMIT right' from the ESP32."""
        side = answer.split()[1] if len(answer.split()) > 1 else "?"
        self._moving = False
        self._limit_hit = side
        log.warning("Move stopped at limit switch %s.", side)

    def _authenticate(self) -> None:
        """Challenge-response login: the password is never sent."""
        answer = self._command("HELLO")
        if not answer.startswith("CHALLENGE "):
            self.close()
            if answer == "ERR locked":
                raise MotorAuthError("Login locked (too many failed attempts). "
                                     "Wait 30 seconds.")
            raise MotorAuthError(f"Login not possible: {answer}")

        nonce = answer.split(" ", 1)[1]
        digest = hmac.new(self.password.encode(), nonce.encode(),
                          hashlib.sha256).hexdigest()

        answer = self._command(f"AUTH {digest}")
        if answer != "AUTH OK":
            self.close()
            if answer == "AUTH FAIL":
                raise MotorAuthError("Wrong password.")
            raise MotorAuthError(f"Login rejected: {answer}")
        log.info("Login successful.")

    @staticmethod
    def _parse_status(answer: str) -> dict:
        if answer == "IDLE":
            return {"busy": False, "remaining": 0, "queued": 0}
        if answer.startswith("BUSY"):
            parts = answer.split()
            # Older firmware only sends "BUSY <steps>"
            queued = int(parts[2]) if len(parts) > 2 else 0
            return {"busy": True, "remaining": int(parts[1]), "queued": queued}
        raise MotorError(f"Unexpected status answer: {answer}")

    def _ensure_connected(self) -> None:
        if self._sock is None:
            self.connect()

    def _command_with_reconnect(self, line: str) -> str:
        """Only for commands that are safe to repeat (STATUS, STOP, LIMITS)."""
        try:
            return self._command(line)
        except MotorConnectionError:
            log.warning("Connection lost, reconnecting ...")
            self.close()
            self.connect()
            return self._command(line)

    def _command(self, line: str, timeout: float = None) -> str:
        """Sends a line and returns the first answer that is not DONE/LIMIT."""
        self._ensure_connected()
        self._send_line(line)
        deadline = time.monotonic() + (timeout or self.response_timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MotorTimeoutError(f"No answer to '{line.split()[0]}'")
            answer = self._read_line(remaining)
            if answer == "DONE":
                # Belongs to an earlier move
                self._moving = False
                continue
            if answer.startswith("LIMIT "):
                # Also belongs to an earlier move
                self._handle_limit_message(answer)
                continue
            if answer:
                return answer

    def _send_line(self, line: str) -> None:
        if self._sock is None:
            raise MotorConnectionError("Not connected")
        try:
            self._sock.sendall((line + "\n").encode())
        except OSError as e:
            self.close()
            raise MotorConnectionError(f"Sending failed: {e}") from e

    def _read_line(self, timeout: float) -> str:
        if self._sock is None:
            raise MotorConnectionError("Not connected")
        self._sock.settimeout(timeout)
        try:
            while b"\n" not in self._buffer:
                chunk = self._sock.recv(256)
                if not chunk:
                    raise ConnectionError("ESP32 closed the connection")
                self._buffer += chunk
        except socket.timeout as e:
            raise MotorTimeoutError(f"No answer within {timeout:.1f} s") from e
        except OSError as e:
            self.close()
            raise MotorConnectionError(f"Connection lost: {e}") from e
        line, self._buffer = self._buffer.split(b"\n", 1)
        return line.decode(errors="ignore").strip()
