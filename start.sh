#!/bin/bash
# start.sh - starts a matrix+motor script the right way.
#
#   ./start.sh example_matrix_motor.py
#
# Why a separate start script?
#   - The LED matrix needs root privileges (sudo).
#   - But sudo clears the environment variables, including MOTOR_PASSWORD.
#   So the password is passed to sudo explicitly here.

cd "$(dirname "$0")"

if [ -z "$1" ]; then
  echo "Usage: ./start.sh <script.py>"
  exit 1
fi

if [ -z "$MOTOR_PASSWORD" ]; then
  echo "MOTOR_PASSWORD is not set."
  echo "Check with:  grep MOTOR_PASSWORD ~/.bashrc"
  exit 1
fi

# Is plaza-info still running? Then the matrix is in use.
if systemctl is-active --quiet plaza-info.service; then
  echo "plaza-info.service is still running and uses the matrix."
  echo "Stop it first:  sudo systemctl stop plaza-info.service"
  exit 1
fi

# Which Python? Order:
#   1. the currently active virtual environment (e.g. "(rgbmatrix)" in the prompt)
#   2. ~/matrix-venv (see README)
#   3. the system Python
PYTHON=python3
if [ -n "$VIRTUAL_ENV" ] && [ -x "$VIRTUAL_ENV/bin/python" ]; then
  PYTHON="$VIRTUAL_ENV/bin/python"
elif [ -x "$HOME/matrix-venv/bin/python" ]; then
  PYTHON="$HOME/matrix-venv/bin/python"
fi

if ! sudo "$PYTHON" -c "import rgbmatrix" 2>/dev/null; then
  echo "Python module 'rgbmatrix' is missing for: $PYTHON"
  echo "See README.md, section 'Setup'."
  exit 1
fi
echo "Using Python: $PYTHON"

exec sudo MOTOR_PASSWORD="$MOTOR_PASSWORD" "$PYTHON" "$@"
