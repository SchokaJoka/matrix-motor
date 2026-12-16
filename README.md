# Matrix + Motor

Python scripts that control the **LED matrix** (2 panels 64x64 = 128 x 64 pixels) and the **ESP32 stepper motor** (over Bluetooth) at the same time.

## Contents of this folder

* `matrix_motor.py`: shared base. Creates the matrix and the motor with our settings.
* `esp32_motor.py`: motor library (Bluetooth protocol, login, `move`, `move_sequence`, `stop`, `status`, `limits`)
* `example_matrix_motor.py`: example. The motor runs a small program, the matrix shows name, angle, speed, a progress bar and a pointer that turns with the shaft.
* `webserver.py` and `web/index.html`: web page to control everything in the local network (see "Web page")
* `game.py` and `web/game.html`: "Star Catcher", a game on the matrix with the motor as score counter (see "Game")
* `remote_control.py` and `web/remote_control.html`: drive the motor with the keyboard, with adjustable speed (see "Remote control")
* `start.sh`: start script (important, see below)
* `fonts/`: fonts from the matrix library (4x6, 6x10, 7x13B, 9x18B)

---

## How the matrix samples work

The samples in `RGB-Matrix-Px-xx/example/Raspberry-Pi/bindings/python/samples/` all share the same structure:

1. `samplebase.py` reads the command line options (`--led-rows`, `--led-chain`, `--led-slowdown-gpio` …), fills an `RGBMatrixOptions` object with them and creates the `RGBMatrix`.
2. Every sample is a class that inherits from `SampleBase` and has a `run()` method. That is where the drawing happens.
3. Drawing works like this:
   * `canvas = matrix.CreateFrameCanvas()` creates an invisible canvas
   * draw on it: `canvas.SetPixel(x, y, r, g, b)`, `canvas.Fill(...)`, `canvas.Clear()`, `graphics.DrawText(...)`, `graphics.DrawLine(...)`, `graphics.DrawCircle(...)`, `canvas.SetImage(pillow_image)`
   * `canvas = matrix.SwapOnVSync(canvas)` shows the finished image and returns the next free canvas (double buffering, no flicker)

In this folder `create_matrix()` replaces `SampleBase`. The settings are fixed (the same as for `plaza-info`), so there is no need to pass `--led-...` options anymore.

---

## The problem with sudo (and the solution)

* The **matrix** needs root privileges, so `sudo`.
* The **motor** needs the password from `MOTOR_PASSWORD`. But `sudo` clears the environment variables. That is why it used to say "start without sudo".

`start.sh` solves this: it passes the password to `sudo` explicitly. So **always** start scripts like this:

```bash
./start.sh example_matrix_motor.py
```

`start.sh` also checks whether `plaza-info.service` is still running. That service uses the matrix, two programs at the same time do not work.

---

## Setup on the Pi (once)

**1. Get the repository onto the Pi:**

```bash
cd ~/Documents
git clone https://github.com/SchokaJoka/matrix-motor.git
```

Later, fetch changes with `cd ~/Documents/matrix-motor && git pull`.

**2. Make the start script executable** (on the Pi):

```bash
cd ~/Documents/matrix-motor
chmod +x start.sh
```

**3. Check whether the Python module `rgbmatrix` is already installed:**

```bash
sudo python3 -c "import rgbmatrix; print('rgbmatrix ok')"
```

If `rgbmatrix ok` appears, continue with step 5. On `ModuleNotFoundError` continue with step 4.

**4. Install `rgbmatrix`** (only if needed). We use a virtual environment, because `pip install` is blocked on this system otherwise:

```bash
sudo apt-get update
sudo apt-get install python3-dev python3-venv cython3 cmake -y
python3 -m venv ~/matrix-venv
cd ~/Desktop/MENX-Physical-Prototyping/example/Rasberry-Pi
~/matrix-venv/bin/pip install .
```

Compiling takes a few minutes. Then check:

```bash
sudo ~/matrix-venv/bin/python -c "import rgbmatrix; print('rgbmatrix ok')"
```

`start.sh` detects `~/matrix-venv` automatically and then uses that Python.

**5. Free the matrix and start the example:**

```bash
sudo systemctl stop plaza-info.service
cd ~/Documents/matrix-motor
./start.sh example_matrix_motor.py
```

What should happen: The matrix shows "Connecting", then "Connected". Then the motor does four moves (right, left, one turn, slow), and the matrix shows each move live. At the end "Done!" appears. Ctrl+C stops the motor immediately and clears the matrix.

Afterwards start `plaza-info` again:

```bash
sudo systemctl start plaza-info.service
```

---

## Web page (control from a phone or laptop)

`webserver.py` starts a web page that any device in the **same network** as the Pi can open. It has:

* Status: connection to the ESP32, progress of the move, state of both limit switches
* a big STOP button
* buttons for fixed angles, a custom angle and a slider for the speed
* a text field with a color picker: the text appears on the matrix (long texts scroll)

The matrix also shows a status line at the bottom and "L" and "R" for the limit switches in the bottom right corner.

Start (on the Pi):

```bash
sudo systemctl stop plaza-info.service
cd ~/Documents/matrix-motor
./start.sh webserver.py
```

The terminal then shows two addresses, e.g.:

```
http://PiMen5.local:8080
http://192.168.1.42:8080
```

Open one of them in the browser. If the `.local` address does not work (often on Android), use the numeric address. Quit with Ctrl+C in the terminal.

Use another port: `./start.sh webserver.py 80` (then `http://PiMen5.local` is enough).

**Important:**

* Anyone in the same network can open the page and move the motor. Only use it in a trusted network.
* Some networks (e.g. school or company Wi-Fi, eduroam, guest Wi-Fi) block connections between devices. Then the page does not load even though everything runs correctly. Test: use a phone hotspot and connect both the Pi and the laptop to it.
* The page polls the status twice per second. That only affects the Wi-Fi, not the Bluetooth connection to the ESP32 (the Pi polls that itself 4 times per second, no matter how many browsers are open).

---

## Game: Star Catcher

```bash
./start.sh game.py
```

Open the address shown in the browser. Move the paddle with the buttons or the arrow keys, start with the space bar. Catch yellow stars, avoid red bombs. Every star turns the motor a bit further, and the motor plays sounds (it "sings" at its step frequency).

---

## Remote control

```bash
./start.sh remote_control.py
```

Open the address shown in the browser:

| Key | Action |
|---|---|
| hold ← / → | drive, release = stop immediately |
| ↑ / ↓ | faster / slower, also while driving |
| 1 – 9 | pick a speed level directly |
| phone | hold the drive buttons, speed via slider or − / + |

There are 12 speed levels (7.5 to 250 rpm). The levels are defined in `LEVELS_US` in `remote_control.py`. High levels are ramped up automatically from standstill so the motor does not stall. Levels 10–12 need the ESP32 firmware with `MIN_SPEED_US = 600`.

---

## Writing your own script

Create a new file in the `matrix-motor` folder, e.g. `my_test.py`:

```python
import time
from matrix_motor import create_matrix, create_motor, load_font, Color, graphics

matrix = create_matrix(brightness=60)
canvas = matrix.CreateFrameCanvas()
font = load_font("7x13B.bdf")

with create_motor() as motor:
    canvas.Clear()
    graphics.DrawText(canvas, font, 2, 20, Color(255, 200, 0), "Attention!")
    canvas = matrix.SwapOnVSync(canvas)

    motor.rotate_degrees(90)          # blocks until the motor is done

    canvas.Clear()
    graphics.DrawText(canvas, font, 2, 20, Color(0, 255, 80), "Done")
    canvas = matrix.SwapOnVSync(canvas)
    time.sleep(2)

matrix.Clear()
```

Start with `./start.sh my_test.py`.

**Two ways to combine motor and matrix:**

* **One after the other** (simple): draw the image, then `motor.rotate_degrees(...)` with `wait=True`. The image stays still during the move.
* **At the same time** (animation during the move): start the move with `wait=False`, then draw in a loop and poll `motor.status()` now and then until `busy` is False. That is what `example_matrix_motor.py` does in the function `move_with_display()`.

Do not poll `motor.status()` every frame, but about 4 times per second. Every poll goes over Bluetooth and takes a few milliseconds.

**Several moves without gaps:** `motor.move_sequence([...])` sends a whole list of moves and pauses at once, and the ESP32 plays them back to back without a Bluetooth round trip in between:

```python
motor.move_sequence([("right", 40, 1500), ("pause", 60), ("left", 40, 1000)])
```

---

## Notes

* Coordinates: x 0 to 127 (left to right), y 0 to 63 (top to bottom). Left panel x 0 to 63, right panel x 64 to 127.
* With `DrawText`, y is the **baseline** of the text, not the top edge.
* More fonts are in `RGB-Matrix-Px-xx/example/Raspberry-Pi/fonts/`. To use one, copy it into the `fonts/` folder or pass the full path to `load_font()`.
* If the matrix flickers, increase `gpio_slowdown` in `create_matrix()` (e.g. `create_matrix(gpio_slowdown=5)`).
* `create_matrix()` sets `drop_privileges = False`. Otherwise the matrix library switches to a user with fewer privileges after start, and a Bluetooth reconnect could fail afterwards.
