#!/usr/bin/env bash
set -euo pipefail

# Install the native extractor required by rarfile/RAR5 and multipart RAR sets.
apt-get update
apt-get install -y --no-install-recommends unar
rm -rf /var/lib/apt/lists/*

python -m pip install --upgrade pip
python -m pip install -r requirements.txt
