#!/bin/bash
# start.sh - startet ein Matrix+Motor-Skript richtig.
#
#   ./start.sh beispiel_matrix_motor.py
#
# Warum ein eigenes Startskript?
#   - Die LED-Matrix braucht root-Rechte (sudo).
#   - sudo loescht aber die Umgebungsvariablen, also auch MOTOR_PASSWORD.
#   Darum wird das Passwort hier ausdruecklich an sudo weitergegeben.

cd "$(dirname "$0")"

if [ -z "$1" ]; then
  echo "Verwendung: ./start.sh <skript.py>"
  exit 1
fi

if [ -z "$MOTOR_PASSWORD" ]; then
  echo "MOTOR_PASSWORD ist nicht gesetzt."
  echo "Pruefen mit:  grep MOTOR_PASSWORD ~/.bashrc"
  exit 1
fi

# Laeuft plaza-info noch? Dann ist die Matrix belegt.
if systemctl is-active --quiet plaza-info.service; then
  echo "plaza-info.service laeuft noch und belegt die Matrix."
  echo "Zuerst stoppen:  sudo systemctl stop plaza-info.service"
  exit 1
fi

# Python aus einer virtuellen Umgebung nehmen, falls vorhanden (siehe README)
PYTHON=python3
if [ -x "$HOME/matrix-venv/bin/python" ]; then
  PYTHON="$HOME/matrix-venv/bin/python"
fi

exec sudo MOTOR_PASSWORD="$MOTOR_PASSWORD" "$PYTHON" "$@"
