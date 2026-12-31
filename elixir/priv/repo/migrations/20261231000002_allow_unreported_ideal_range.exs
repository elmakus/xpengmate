defmodule TeslaMate.Repo.Migrations.AllowUnreportedIdealRange do
  use Ecto.Migration

  def up do
    execute("ALTER TABLE charges ALTER COLUMN ideal_battery_range_km DROP NOT NULL")
  end

  def down do
    # PostgreSQL checks all rows and refuses a lossy downgrade. Never invent a range.
    execute("ALTER TABLE charges ALTER COLUMN ideal_battery_range_km SET NOT NULL")
  end
end
