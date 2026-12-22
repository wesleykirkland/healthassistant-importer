#!/usr/bin/env bash
# End-to-end: the ha-importer image against the pinned Health Assistant in
# tests/e2e/compose.yml, with synthetic documents (tests/e2e/test_e2e.py).
#
#   mise run e2e                                  # builds ha-importer:e2e, then tests it
#   HA_IMPORTER_IMAGE=ghcr.io/o/healthassistant-importer:1.2.3 mise run e2e   # an image that exists
#   E2E_KEEP=1 mise run e2e                       # leave the stack up to look at it
#
# Every secret is generated here, per run, into tests/e2e/.env (gitignored).
set -euo pipefail
cd "$(dirname "$0")/.."
e2e=tests/e2e
compose=(docker compose -f "$e2e/compose.yml" --env-file "$e2e/.env")
ha_image=$(sed -n 's/^x-ha-image: &ha-image //p' "$e2e/compose.yml")

rand() { openssl rand -hex 24; }
# Fernet and VAPID keys, made by Health Assistant's own image (no local tools needed).
keys=$(docker run --rm --entrypoint python "$ha_image" -c '
import base64
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
k = ec.generate_private_key(ec.SECP256R1())
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
pub = k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
print(f"HA_DATA_KEY={Fernet.generate_key().decode()}")
print(f"VAPID_PUBLIC_KEY={b64(pub)}")
priv = k.private_numbers().private_value.to_bytes(32, "big")
print(f"VAPID_PRIVATE_KEY={b64(priv)}")
')
umask 077
cat > "$e2e/.env" <<ENV
HA_IMPORTER_IMAGE=${HA_IMPORTER_IMAGE:-ha-importer:e2e}
POSTGRES_PASSWORD=$(rand)
HA_DB_PASSWORD=$(rand)
REDIS_PASSWORD=$(rand)
HA_SESSION_KEY=$(rand)$(rand)
HA_REFRESH_KEY=$(rand)$(rand)
HA_SETUP_TOKEN=$(rand)
${keys}
ENV

# LOINC's table, made up (tests/loincdata.py), built by the importer's own command and
# mounted into its container: serve does not start without one.
# --no-sync here and below: the environment `mise bootstrap` made, as it is; uv
# installs and builds nothing during the run.
uv run --frozen --no-sync python tests/loincdata.py "$e2e/loinc.csv" >/dev/null
uv run --frozen --no-sync ha-importer loinc build "$e2e/loinc.csv" -o "$e2e/loinc.sqlite"
rm -f "$e2e/loinc.csv"

if [[ -z "${HA_IMPORTER_IMAGE:-}" ]]; then
  bash scripts/build-image.sh --load -t ha-importer:e2e
fi

down() {
  status=$?
  if [[ "$status" -ne 0 ]]; then
    "${compose[@]}" logs --no-color --tail 200 >&2 || true
  fi
  if [[ -n "${E2E_KEEP:-}" ]]; then
    echo "E2E_KEEP: stack left up; stop it with: ${compose[*]} down -v" >&2
  else
    "${compose[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
    rm -f "$e2e/.env" "$e2e/loinc.sqlite"
  fi
  exit "$status"
}
trap down EXIT

"${compose[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
"${compose[@]}" up -d --wait --wait-timeout 300
E2E_ENV_FILE="$e2e/.env" HA_IMPORTER_LOINC="$e2e/loinc.sqlite" uv run --frozen --no-sync pytest -p no:cacheprovider -o addopts= --no-cov "$e2e" -v "$@"
