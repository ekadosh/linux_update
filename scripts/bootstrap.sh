#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"
python3 -I scripts/ensure_environment.py --bootstrap
echo "Bootstrap complete. Create .env from .env.example before running inventory."
