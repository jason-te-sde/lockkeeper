#!/usr/bin/env bash
# Throwaway local Postgres for integration tests: scripts/pgtest.sh start|stop|dsn
# Set PGTEST_PORT to run on another port (default 55433); each port has its own data dir.
set -euo pipefail
export LC_ALL=C

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${PGTEST_PORT:-55433}"
if [ "$PORT" = 55433 ]; then
  DIR="$ROOT/.pgtest"
else
  DIR="$ROOT/.pgtest-$PORT"
fi
DSN="postgresql://postgres@127.0.0.1:$PORT/lockkeeper"

running() {
  [ -d "$DIR/data" ] && pg_ctl -D "$DIR/data" status >/dev/null 2>&1
}

case "${1:-}" in
  start)
    if ! running; then
      if [ ! -d "$DIR/data" ]; then
        mkdir -p "$DIR"
        initdb -D "$DIR/data" -U postgres -E UTF8 --locale=C --auth=trust >/dev/null
      fi
      pg_ctl -D "$DIR/data" -l "$DIR/server.log" -w \
        -o "-p $PORT -c listen_addresses=127.0.0.1 -c unix_socket_directories=" start >/dev/null
    fi
    psql -h 127.0.0.1 -p "$PORT" -U postgres -d postgres -tAc \
      "SELECT 1 FROM pg_database WHERE datname='lockkeeper'" | grep -q 1 \
      || createdb -h 127.0.0.1 -p "$PORT" -U postgres lockkeeper
    echo "$DSN"
    ;;
  stop)
    if running; then
      pg_ctl -D "$DIR/data" -m fast -w stop >/dev/null
    fi
    rm -rf "$DIR"
    ;;
  dsn)
    echo "$DSN"
    ;;
  *)
    echo "usage: $0 start|stop|dsn" >&2
    exit 2
    ;;
esac
