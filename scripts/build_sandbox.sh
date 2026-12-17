#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
docker build -f sandbox/Dockerfile -t "${SANDBOX_IMAGE:-debugagent-sandbox:v1}" .
