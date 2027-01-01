# Position index migrations

Run one XPengMate web/migration process during an upgrade. The acquired-position and latest-observation indexes
(`positions_car_id_gps_as_of_index`, `positions_car_id_date_index`) are created and dropped concurrently to let
telemetry writers proceed. Adding the coordinate columns and constraints is still
transactional and may briefly lock the table. Concurrent builds still scan data
and can wait for other transactions; schedule large installations accordingly.

If a build is interrupted, stop competing migrators. Inspect `pg_stat_progress_create_index`
and, **on the intended database and schema**, inspect the exact table, index definition
and validity before doing anything:

```sql
SELECT i.indrelid::regclass AS on_table, i.indexrelid::regclass AS index_name,
       i.indisvalid, i.indisready, pg_get_indexdef(i.indexrelid)
FROM pg_index AS i WHERE i.indrelid = 'positions'::regclass;
```

Only if the index matches the migration definition, is invalid, and no build is
in progress, drop that one schema-qualified index with `DROP INDEX CONCURRENTLY`
outside a transaction, then rerun the normal migrator. No telemetry rows need
to be deleted or modified. Do not remove a valid or unrelated index or mark an
unverified migration as complete. If a valid index already exists without its
migration receipt, investigate its origin rather than blindly dropping it.
