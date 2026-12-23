#!/usr/bin/env bash
# Throwaway Odoo servers for the version-matrix tests (official Docker images).
#
#   tests/matrix/odoo_matrix.sh up 18 19     start + seed; http://localhost:80<version>
#   tests/matrix/odoo_matrix.sh down         remove every container this script made
#
# Logins and API keys end up in $ODOO_MATRIX_STATE/<version>.json (default .odoo-matrix/).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../.." && pwd)"
state="${ODOO_MATRIX_STATE:-$root/.odoo-matrix}"
addons="${ODOO_MATRIX_ADDONS:-}" # optional extra addons directory
modules="${ODOO_MATRIX_MODULES:-hr,hr_holidays,sale_management,account,contacts}"
net=odoo-matrix

ensure_db() {
  docker network inspect "$net" >/dev/null 2>&1 || docker network create "$net" >/dev/null
  docker inspect "$net-db" >/dev/null 2>&1 || docker run -d --name "$net-db" --network "$net" \
    -e POSTGRES_USER=odoo -e POSTGRES_PASSWORD=odoo -e POSTGRES_DB=postgres postgres:16 >/dev/null
  until docker exec "$net-db" pg_isready -h localhost -U odoo -q; do sleep 1; done
}

run_odoo() { # version, docker-args..., -- odoo-args...
  local v="$1"; shift
  local dargs=()
  while [ "$1" != "--" ]; do dargs+=("$1"); shift; done; shift
  [ -z "$addons" ] || dargs+=(-v "$addons:/mnt/extra-addons:ro")
  docker run "${dargs[@]}" --network "$net" -e HOST="$net-db" -e USER=odoo -e PASSWORD=odoo \
    "odoo:$v.0" "$@"
}

up() {
  local v="$1" demo=()
  [ "$v" -ge 19 ] && demo=(--with-demo)
  if ! docker exec "$net-db" psql -U odoo -lqt postgres | cut -d'|' -f1 | grep -qw "odoo$v"; then
    run_odoo "$v" --rm -- odoo -d "odoo$v" -i "$modules" "${demo[@]}" --stop-after-init >"$state/$v.init.log" 2>&1
    if ! docker exec "$net-db" psql -U odoo -d "odoo$v" -qtc "select 1 from res_users limit 1" >/dev/null 2>&1; then
      docker exec "$net-db" dropdb -U odoo --if-exists "odoo$v"
      echo "odoo $v: init failed, see $state/$v.init.log" >&2
      return 1
    fi
  fi
  if [ ! -s "$state/$v.json" ]; then
    run_odoo "$v" --rm -i -- odoo shell -d "odoo$v" --no-http <"$here/seed.py" 2>"$state/$v.seed.log" \
      | sed -n 's/^.*MATRIX_JSON://p' >"$state/$v.json"
    [ -s "$state/$v.json" ] || { echo "odoo $v: seeding failed, see $state/$v.seed.log" >&2; return 1; }
  fi
  docker rm -f "$net-$v" >/dev/null 2>&1 || true
  run_odoo "$v" -d --name "$net-$v" -p "127.0.0.1:80$v:8069" -- odoo -d "odoo$v" >/dev/null
  until curl -fs -o /dev/null "http://127.0.0.1:80$v/web/login"; do sleep 2; done
  echo "odoo $v ready: http://127.0.0.1:80$v (db odoo$v)"
}

case "${1:-}" in
  up) shift; mkdir -p "$state"; ensure_db; for v in "$@"; do up "$v"; done ;;
  down)
    docker ps -aq --filter "name=^/$net-" | xargs -r docker rm -fv >/dev/null
    docker network rm "$net" >/dev/null 2>&1 || true
    rm -rf "$state" ;;
  *) sed -n '2,8p' "$0"; exit 2 ;;
esac
