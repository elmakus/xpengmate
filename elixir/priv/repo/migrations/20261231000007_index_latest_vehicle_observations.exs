defmodule TeslaMate.Repo.Migrations.IndexLatestVehicleObservations do
  use Ecto.Migration

  # A vehicle can report SoC, odometer or temperature without any standardized range.
  def change do
    create index(:positions, [:car_id, :date])
  end
end
