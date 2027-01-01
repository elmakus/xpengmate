defmodule TeslaMate.Repo.Migrations.TrackCsvOpenSessions do
  use Ecto.Migration

  def up do
    alter table(:import_runs) do
      add :open_drive_id, references(:drives, type: :integer, on_delete: :nilify_all)

      add :open_charging_process_id,
          references(:charging_processes, type: :integer, on_delete: :nilify_all)
    end
  end

  def down do
    execute """
    DO $$ BEGIN
      IF EXISTS (SELECT FROM import_runs
                 WHERE open_drive_id IS NOT NULL OR open_charging_process_id IS NOT NULL) THEN
        RAISE EXCEPTION 'finish or back up open CSV sessions before rollback';
      END IF;
    END $$
    """

    alter table(:import_runs) do
      remove :open_charging_process_id
      remove :open_drive_id
    end
  end
end
