defmodule TeslaMate.Repo.Migrations.AllowTelemetryWithoutGps do
  use Ecto.Migration

  def up do
    execute "ALTER TABLE positions ALTER COLUMN latitude DROP NOT NULL, ALTER COLUMN longitude DROP NOT NULL"
    alter table(:positions), do: add(:gps_as_of, :utc_datetime_usec)

    create constraint(:positions, :positions_coordinate_pair,
             check:
               "(latitude IS NULL) = (longitude IS NULL) AND (gps_as_of IS NULL OR latitude IS NOT NULL)"
           )

    create index(:positions, [:car_id, :gps_as_of], where: "gps_as_of IS NOT NULL")
    execute "ALTER TABLE charging_processes ALTER COLUMN position_id DROP NOT NULL"
  end

  def down do
    # Fail closed if telemetry has since arrived that the old schema cannot represent.
    execute "ALTER TABLE positions ALTER COLUMN latitude SET NOT NULL, ALTER COLUMN longitude SET NOT NULL"
    execute "ALTER TABLE charging_processes ALTER COLUMN position_id SET NOT NULL"

    execute "DO $$ BEGIN IF EXISTS (SELECT 1 FROM positions WHERE gps_as_of IS NOT NULL) THEN RAISE EXCEPTION 'back up acquired GPS timestamps before rollback'; END IF; END $$"

    drop index(:positions, [:car_id, :gps_as_of])
    drop constraint(:positions, :positions_coordinate_pair)
    alter table(:positions), do: remove(:gps_as_of)
  end
end
