defmodule TeslaMate.Repo.Migrations.IndexAcquiredPositionTimes do
  use Ecto.Migration

  @disable_ddl_transaction true
  @disable_migration_lock true

  def change do
    create index(:positions, [:car_id, :gps_as_of], where: "gps_as_of IS NOT NULL", concurrently: true)
  end
end
