defmodule TeslaMate.Repo.Migrations.CreateTerrainElevationQueue do
  use Ecto.Migration

  # TeslaMate f0b1ae1459a2, originally 20261102130000. Append after XPengMate's
  # accepted history; do not guess the source of existing vehicle positions.
  def up do
    alter table(:positions), do: add(:streamed, :boolean)

    create table(:terrain_elevation_queue, primary_key: false) do
      add :drive_id, references(:drives, type: :integer, on_delete: :delete_all),
        primary_key: true

      add :attempted_at, :utc_datetime_usec
    end
  end

  def down do
    execute """
    DO $$ BEGIN
      IF EXISTS (SELECT FROM terrain_elevation_queue)
      OR EXISTS (SELECT FROM positions WHERE streamed IS NOT NULL) THEN
        RAISE EXCEPTION 'back up queued terrain work and position provenance before rollback';
      END IF;
    END $$
    """

    drop table(:terrain_elevation_queue)
    alter table(:positions), do: remove(:streamed)
  end
end
