# Shared helpers for bin/ scripts. Sourced, not run.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
[ -f .env ] || { echo "No .env in $ROOT. Run bin/gen-secrets, then fill in .env." >&2; exit 1; }
set -a; . ./.env; set +a
psql_trading() { docker compose exec -T postgres psql -U postgres -d trading -v ON_ERROR_STOP=1 "$@"; }
