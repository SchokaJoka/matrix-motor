# Matrix + Motor

Python-Skripte, die gleichzeitig die **LED-Matrix** (2 Panels 64x64 = 128 x 64 Pixel) und den **ESP32-Schrittmotor** (per Bluetooth) steuern.

## Inhalt des Ordners

* `matrix_motor.py`: gemeinsame Grundlage. Erstellt Matrix und Motor mit unseren Einstellungen.
* `esp32_motor.py`: Motor-Bibliothek (unveränderte Kopie von `esp32-pi-instructions/esp32-motor-ctl.py`)
* `beispiel_matrix_motor.py`: Beispiel. Der Motor fährt ein kleines Programm ab, die Matrix zeigt Name, Winkel, Drehzahl, einen Fortschrittsbalken und einen Zeiger, der sich mit der Welle mitdreht.
* `webserver.py` und `web/index.html`: Webseite zum Steuern im lokalen Netzwerk (siehe "Webseite")
* `start.sh`: Startskript (wichtig, siehe unten)
* `fonts/`: drei Schriften aus der Matrix-Bibliothek (4x6, 6x10, 7x13B)

---

## So funktionieren die Matrix-Beispiele (samples)

Die Beispiele in `RGB-Matrix-Px-xx/example/Raspberry-Pi/bindings/python/samples/` sind alle gleich aufgebaut:

1. `samplebase.py` liest die Kommandozeilen-Optionen (`--led-rows`, `--led-chain`, `--led-slowdown-gpio` …), füllt damit ein `RGBMatrixOptions`-Objekt und erstellt die `RGBMatrix`.
2. Jedes Beispiel ist eine Klasse, die von `SampleBase` erbt und eine Methode `run()` hat. Dort wird gezeichnet.
3. Gezeichnet wird so:
   * `canvas = matrix.CreateFrameCanvas()` erstellt eine unsichtbare Zeichenfläche
   * darauf zeichnen: `canvas.SetPixel(x, y, r, g, b)`, `canvas.Fill(...)`, `canvas.Clear()`, `graphics.DrawText(...)`, `graphics.DrawLine(...)`, `graphics.DrawCircle(...)`, `canvas.SetImage(pillow_bild)`
   * `canvas = matrix.SwapOnVSync(canvas)` zeigt das fertige Bild an und gibt die nächste freie Fläche zurück (Doppelpufferung, kein Flackern)

In diesem Ordner ersetzt `create_matrix()` die `SampleBase`. Die Einstellungen sind fest eingetragen (dieselben wie bei `plaza-info`), man muss also keine `--led-...`-Optionen mehr angeben.

---

## Das Problem mit sudo (und die Lösung)

* Die **Matrix** braucht root-Rechte, also `sudo`.
* Der **Motor** braucht das Passwort aus `MOTOR_PASSWORD`. `sudo` löscht aber die Umgebungsvariablen. Deshalb hieß es bisher "ohne sudo starten".

`start.sh` löst das: Es gibt das Passwort ausdrücklich an `sudo` weiter. Darum Skripte **immer** so starten:

```bash
./start.sh beispiel_matrix_motor.py
```

Außerdem prüft `start.sh`, ob `plaza-info.service` noch läuft. Der Dienst belegt die Matrix, zwei Programme gleichzeitig gehen nicht.

---

## Einrichten auf dem Pi (einmalig)

**1. Repository auf den Pi holen:**

```bash
cd ~/Documents
git clone https://github.com/SchokaJoka/matrix-motor.git
```

Später Änderungen holen mit `cd ~/Documents/matrix-motor && git pull`.

**2. Startskript ausführbar machen** (auf dem Pi):

```bash
cd ~/Documents/matrix-motor
chmod +x start.sh
```

**3. Prüfen, ob das Python-Modul `rgbmatrix` schon installiert ist:**

```bash
sudo python3 -c "import rgbmatrix; print('rgbmatrix ok')"
```

Erscheint `rgbmatrix ok`, weiter mit Schritt 5. Bei `ModuleNotFoundError` weiter mit Schritt 4.

**4. `rgbmatrix` installieren** (nur falls nötig). Wir verwenden eine virtuelle Umgebung, weil `pip install` auf diesem System sonst blockiert ist:

```bash
sudo apt-get update
sudo apt-get install python3-dev python3-venv cython3 cmake -y
python3 -m venv ~/matrix-venv
cd ~/Desktop/MENX-Physical-Prototyping/example/Rasberry-Pi
~/matrix-venv/bin/pip install .
```

Das Kompilieren dauert ein paar Minuten. Danach kontrollieren:

```bash
sudo ~/matrix-venv/bin/python -c "import rgbmatrix; print('rgbmatrix ok')"
```

`start.sh` erkennt `~/matrix-venv` automatisch und nimmt dann dieses Python.

**5. Matrix freigeben und Beispiel starten:**

```bash
sudo systemctl stop plaza-info.service
cd ~/Documents/matrix-motor
./start.sh beispiel_matrix_motor.py
```

Was passieren sollte: Die Matrix zeigt "Verbinde", dann "Verbunden". Danach fährt der Motor vier Fahrten (rechts, links, eine Runde, langsam), und die Matrix zeigt jede Fahrt live an. Am Ende erscheint "Fertig!". Mit Strg+C wird der Motor sofort gestoppt und die Matrix gelöscht.

Danach `plaza-info` wieder starten:

```bash
sudo systemctl start plaza-info.service
```

---

## Webseite (Steuerung per Handy oder Laptop)

`webserver.py` startet eine Webseite, die jedes Gerät im **selben Netzwerk** wie der Pi öffnen kann. Darauf gibt es:

* Status: Verbindung zum ESP32, Fortschritt der Fahrt, Zustand der beiden Endschalter
* einen großen STOP-Knopf
* Knöpfe für feste Winkel, einen eigenen Winkel und einen Regler für die Drehzahl
* ein Textfeld mit Farbwahl: der Text erscheint auf der Matrix (lange Texte laufen durch)

Die Matrix zeigt unten zusätzlich eine Statuszeile und rechts unten "L" und "R" für die Endschalter.

Starten (auf dem Pi, `(rgbmatrix)` muss im Prompt stehen):

```bash
sudo systemctl stop plaza-info.service
cd ~/Documents/matrix-motor
./start.sh webserver.py
```

Im Terminal erscheinen dann zwei Adressen, z. B.:

```
http://PiMen5.local:8080
http://192.168.1.42:8080
```

Eine davon im Browser öffnen. Funktioniert die `.local`-Adresse nicht (oft bei Android), die Adresse mit der Zahl nehmen. Beenden mit Strg+C im Terminal.

Anderen Port verwenden: `./start.sh webserver.py 80` (dann reicht `http://PiMen5.local`).

**Wichtig:**

* Jeder im selben Netzwerk kann die Seite öffnen und den Motor bewegen. Nur in einem vertrauenswürdigen Netzwerk verwenden.
* Manche Netzwerke (z. B. Schul- oder Firmen-WLAN, eduroam, Gäste-WLAN) blockieren Verbindungen zwischen Geräten. Dann lädt die Seite nicht, obwohl alles richtig läuft. Test: Handy-Hotspot verwenden und Pi und Laptop beide damit verbinden.
* Die Seite fragt den Status 2-mal pro Sekunde ab. Das betrifft nur das WLAN, nicht die Bluetooth-Verbindung zum ESP32 (die fragt der Pi selbst 4-mal pro Sekunde ab, egal wie viele Browser offen sind).

---

## Eigenes Skript schreiben

Neue Datei im Ordner `matrix-motor` anlegen, z. B. `mein_test.py`:

```python
import time
from matrix_motor import create_matrix, create_motor, load_font, Color, graphics

matrix = create_matrix(brightness=60)
canvas = matrix.CreateFrameCanvas()
font = load_font("7x13B.bdf")

with create_motor() as motor:
    canvas.Clear()
    graphics.DrawText(canvas, font, 2, 20, Color(255, 200, 0), "Achtung!")
    canvas = matrix.SwapOnVSync(canvas)

    motor.rotate_degrees(90)          # blockiert, bis der Motor fertig ist

    canvas.Clear()
    graphics.DrawText(canvas, font, 2, 20, Color(0, 255, 80), "Fertig")
    canvas = matrix.SwapOnVSync(canvas)
    time.sleep(2)

matrix.Clear()
```

Starten mit `./start.sh mein_test.py`.

**Zwei Arten, Motor und Matrix zu kombinieren:**

* **Nacheinander** (einfach): Bild zeichnen, dann `motor.rotate_degrees(...)` mit `wait=True`. Während der Fahrt bleibt das Bild stehen.
* **Gleichzeitig** (Animation während der Fahrt): Fahrt mit `wait=False` starten, dann in einer Schleife zeichnen und ab und zu `motor.status()` abfragen, bis `busy` False ist. So macht es `beispiel_matrix_motor.py` in der Funktion `fahre_mit_anzeige()`.

`motor.status()` nicht in jedem Bild abfragen, sondern etwa 4-mal pro Sekunde. Jede Abfrage geht über Bluetooth und dauert ein paar Millisekunden.

---

## Hinweise

* Koordinaten: x 0 bis 127 (links nach rechts), y 0 bis 63 (oben nach unten). Linkes Panel x 0 bis 63, rechtes Panel x 64 bis 127.
* Bei `DrawText` ist y die **Grundlinie** des Textes, nicht die Oberkante.
* Weitere Schriften liegen in `RGB-Matrix-Px-xx/example/Raspberry-Pi/fonts/`. Zum Verwenden in den Ordner `fonts/` kopieren oder den vollständigen Pfad an `load_font()` übergeben.
* Flackert die Matrix, in `create_matrix()` den Wert `gpio_slowdown` erhöhen (z. B. `create_matrix(gpio_slowdown=5)`).
* `create_matrix()` stellt `drop_privileges = False` ein. Sonst wechselt die Matrix-Bibliothek nach dem Start auf einen Benutzer mit weniger Rechten, und ein Bluetooth-Neuverbinden könnte danach scheitern.
* Wird `esp32-motor-ctl.py` geändert, die Kopie `esp32_motor.py` hier ebenfalls aktualisieren.
