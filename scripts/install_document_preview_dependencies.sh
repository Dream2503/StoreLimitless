#!/usr/bin/env bash
set -euo pipefail

sudo apt-get update
sudo apt-get install -y libreoffice-impress poppler-utils
python -m pip install --upgrade PyMuPDF Pillow
