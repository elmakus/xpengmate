defmodule TeslaMate.Repo.Migrations.VersionSnapshotMetadata do
  use Ecto.Migration

  def up do
    # Earlier importers created this table on first use; do not rebuild it.
    execute("""
    CREATE TABLE IF NOT EXISTS xpengmate_snapshot (
      car_id smallint NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
      source text NOT NULL, manifest jsonb NOT NULL, PRIMARY KEY (car_id, source))
    """)

    resize("smallint", "CASCADE")
  end

  def down do
    # Restore the older runtime schema without discarding reconciliation evidence.
    resize("integer", "NO ACTION")
  end

  defp resize(type, deletion) do
    execute("ALTER TABLE xpengmate_snapshot DROP CONSTRAINT xpengmate_snapshot_car_id_fkey")
    execute("ALTER TABLE xpengmate_snapshot ALTER COLUMN car_id TYPE #{type}")

    execute("""
    ALTER TABLE xpengmate_snapshot ADD CONSTRAINT xpengmate_snapshot_car_id_fkey
    FOREIGN KEY (car_id) REFERENCES cars(id) ON DELETE #{deletion}
    """)
  end
end
