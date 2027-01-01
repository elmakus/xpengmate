defmodule TeslaMate.Repo.Migrations.IndexLatestVehicleObservations do
  use Ecto.Migration

  @disable_ddl_transaction true
  @disable_migration_lock true

  # A vehicle can report SoC, odometer or temperature without any standardized range.
  def change do
    create index(:positions, [:car_id, :date], concurrently: true)
  end
end
