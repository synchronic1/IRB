#!/usr/bin/env bash
set -euo pipefail

# Inference Ring Bus deployment script
# Usage: ./scripts/deploy.sh [local|docker]

MODE="${1:-local}"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

cd "$DIR"

case "$MODE" in
  local)
    echo "Installing IRB locally..."
    python -m pip install -e ".[dev,metrics]"
    echo "Done. Run: irb run --config irb.yaml"
    ;;
  docker)
    echo "Building IRB Docker image..."
    docker build -t irb:latest .
    echo "Done. Run: docker run -v \$(pwd)/irb.yaml:/app/irb.yaml irb"
    ;;
  compose)
    echo "Starting IRB with docker-compose..."
    docker-compose up --build -d
    echo "Done. Check status with: docker-compose logs -f irb"
    ;;
  *)
    echo "Unknown mode: $MODE"
    echo "Usage: $0 [local|docker|compose]"
    exit 1
    ;;
esac
