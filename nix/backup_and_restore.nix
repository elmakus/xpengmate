{
  stdenv,
  lib,
  writeShellScript,
  databaseEndpoint,
  databaseConn,
  databaseName,
  postgresqlClient,
  ...
}:
let
  # As the service user, so peer authentication works on a local socket.
  conn = lib.escapeShellArg databaseConn;
  backup = writeShellScript "teslamate-backup" ''
    set -euo pipefail
    : ''${1?'Please specify a new file to save backup'}
    umask 077
    temporary="$(mktemp -- "$1.XXXXXXXX")"
    trap 'rm -f -- "$temporary"' EXIT
    sudo -u teslamate ${lib.getExe' postgresqlClient "pg_dump"} -d ${conn} > "$temporary"
    test -s "$temporary"
    # Do not overwrite a previously verified backup.
    ln -T -- "$temporary" "$1"
    sha256sum -- "$1"
  '';
  restore = writeShellScript "teslamate-restore" ''
    set -euo pipefail
    if [ "$#" -ne 4 ] || [ "$1" != "--isolated-target" ]; then
      echo "Usage: teslamate-restore --isolated-target TARGET_DATABASE VERIFIED_DUMP EXPECTED_SHA256" >&2
      exit 1
    fi
    target="$2"
    dump="$3"
    expected="$4"
    # Refuse the configured database. Require a separate database that the
    # operator has created offline, with every writer stopped. This also
    # excludes connection-string syntax from the target argument.
    if ! [[ "$target" =~ ^[a-zA-Z0-9_]{1,63}$ ]] || [ "$target" = ${lib.escapeShellArg databaseName} ]; then
      echo "Restore target must be a separate, simple database name." >&2
      exit 1
    fi
    if ! [[ "$expected" =~ ^[a-fA-F0-9]{64}$ ]] || [ ! -f "$dump" ] || [ ! -s "$dump" ]; then
      echo "A nonempty, verified backup and its recorded SHA256 are required." >&2
      exit 1
    fi
    actual="$(sha256sum < "$dump")"
    if [ "''${actual%% *}" != "''${expected,,}" ]; then
      echo "Backup checksum mismatch." >&2
      exit 1
    fi
    # Check the empty target in the same transaction as the restore.
    # The dump must be a trusted output of teslamate-backup, never arbitrary
    # SQL. No DROP, service stop, restart or promotion of the restored DB.
    sudo -u teslamate ${lib.getExe' postgresqlClient "psql"} -X -1 -v ON_ERROR_STOP=1 \
      -d ${lib.escapeShellArg databaseEndpoint}" dbname=$target" -c "
      DO \$\$
      BEGIN
        IF EXISTS (SELECT 1 FROM pg_stat_activity
          WHERE datname = current_database() AND pid <> pg_backend_pid())
          OR EXISTS (SELECT 1 FROM pg_namespace
            WHERE nspname NOT IN ('public', 'pg_catalog', 'information_schema')
              AND nspname NOT LIKE 'pg_%')
          OR EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public')
          OR EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public')
        THEN
          RAISE EXCEPTION 'Restore target is not empty or has other connections';
        END IF;
      END \$\$;
    " -f - < "$dump"
    echo "Restore complete in isolated database $target. Verify it before intentional service cutover."
  '';
in
stdenv.mkDerivation {
  pname = "teslamate-backup";
  version = "0.1.0";
  src = ./.;

  phases = [ "installPhase" ];

  installPhase = ''
    mkdir -p $out/bin
    ln -s ${backup} $out/bin/teslamate-backup
    ln -s ${restore} $out/bin/teslamate-restore
  '';
}
