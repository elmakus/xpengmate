defmodule TeslaMate.Repo.Migrations.AllowUnmeasuredChargeEnergy do
  use Ecto.Migration

  def up, do: execute("ALTER TABLE charges ALTER COLUMN charge_energy_added DROP NOT NULL")

  # Refuse downgrade while an unknown value exists; zero is actual evidence.
  def down, do: execute("ALTER TABLE charges ALTER COLUMN charge_energy_added SET NOT NULL")
end
