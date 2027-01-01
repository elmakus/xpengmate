defmodule TeslaMate.Repo.Migrations.RetainExportChargeCoverage do
  use Ecto.Migration

  def up do
    execute """
    CREATE TABLE xpengmate_export_charge_coverage (
      charging_process_id integer PRIMARY KEY REFERENCES charging_processes(id) ON DELETE CASCADE,
      duration_s numeric(18,6) NOT NULL CHECK (duration_s > 0),
      input_s numeric(18,6) NOT NULL CHECK (input_s BETWEEN 0 AND duration_s),
      pack_s numeric(18,6) NOT NULL CHECK (pack_s BETWEEN 0 AND duration_s),
      input_observed_kwh numeric CHECK (input_observed_kwh >= 0),
      pack_observed_kwh numeric,
      CHECK ((input_s = 0) = (input_observed_kwh IS NULL)),
      CHECK ((pack_s = 0) = (pack_observed_kwh IS NULL))
    )
    """
  end

  def down do
    execute """
    DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM xpengmate_export_charge_coverage) THEN
        RAISE EXCEPTION 'archive and clear measured export coverage before rollback';
      END IF;
    END $$
    """
    drop table(:xpengmate_export_charge_coverage)
  end
end
