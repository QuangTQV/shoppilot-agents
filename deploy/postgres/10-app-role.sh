#!/bin/sh
# Creates the least-privilege login the API uses. Grants on tables are applied by migration 0001
# (role shoppilot_app); this login only inherits them.
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<SQL
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'shoppilot_app') THEN CREATE ROLE shoppilot_app NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'shoppilot_api') THEN
    CREATE ROLE shoppilot_api LOGIN PASSWORD '${SHOPPILOT_APP_DB_PASSWORD}' IN ROLE shoppilot_app;
  END IF;
END \$\$;
SQL
