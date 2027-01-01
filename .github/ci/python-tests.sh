#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
set -euo pipefail
umask 077
root="$PWD"
lab="$(mktemp -d "${RUNNER_TEMP:?}/xpeng-ci.XXXXXXXX")"
mkdir "$lab/socket"
export PGHOST="$lab/socket" PGPORT=55432 PGUSER=agent PGDATABASE=postgres
export DATABASE_SOCKET_DIR="$PGHOST" DATABASE_PORT="$PGPORT" DATABASE_USER="$PGUSER"
export DATABASE_NAME=xpengmate_campaign_test ELIXIR_ASSERT_TIMEOUT=1000 TZ=UTC
export XPENGMATE_TEST_DSN="host=$PGHOST port=$PGPORT dbname=xpengmate_campaign_test user=agent"
initdb -D "$lab/pg" -U agent -E UTF8 --locale=C --auth-local=peer --auth-host=reject
# The ephemeral CI runner has a different Unix account than the deliberate
# database guard role. Only map the current runner's peer identity.
runner_user="$(id -un)"
[[ "$runner_user" =~ ^[a-z_][a-z0-9_-]*$ ]]
printf 'ci_agent %s agent\n' "$runner_user" > "$lab/pg/pg_ident.conf"
printf 'local all agent peer map=ci_agent\n' > "$lab/pg/pg_hba.conf"
trap 'pg_ctl -D "$lab/pg" -m fast -w stop' EXIT
pg_ctl -D "$lab/pg" -l "$lab/pg.log" -o "-k $PGHOST -p $PGPORT -c listen_addresses='' -c timezone=UTC" -w start
createdb "$DATABASE_NAME"
test "$(psql -XAt -v ON_ERROR_STOP=1 "$XPENGMATE_TEST_DSN" -c "SELECT current_database()='xpengmate_campaign_test' AND current_user='agent' AND inet_server_addr() IS NULL AND current_setting('listen_addresses')=''")" = t
test "$(psql -XAt -v ON_ERROR_STOP=1 "$XPENGMATE_TEST_DSN" -c 'SHOW data_directory')" = "$lab/pg"
major="$(psql -XAt -v ON_ERROR_STOP=1 "$XPENGMATE_TEST_DSN" -c 'SHOW server_version_num')"
test "$((major / 10000))" = 18
(cd elixir && mix ecto.migrate)
for service in engine history; do
    python3.12 -m venv "$lab/$service"
    "$lab/$service/bin/python" -m pip install -r "$service/requirements.txt"
    "$lab/$service/bin/python" -m pip check
    (
        cd "$service"
        PYTHONPATH="$PWD" PYTHONDONTWRITEBYTECODE=1 "$lab/$service/bin/python" - <<'PY'
import unittest
suite = unittest.defaultTestLoader.discover("tests")
result = unittest.TextTestRunner(verbosity=2).run(suite)
if not result.testsRun or not result.wasSuccessful():
    raise SystemExit(1)
if any("disposable" in reason.casefold() for _, reason in result.skipped):
    raise SystemExit("Database suites must not be skipped")
PY
    )
done
