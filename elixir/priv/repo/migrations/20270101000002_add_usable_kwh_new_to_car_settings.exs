defmodule TeslaMate.Repo.Migrations.AddUsableKwhNewToCarSettings do
  use Ecto.Migration

  # TeslaMate 2d61e2017aaf, originally 20261208120000. A missing per-car
  # reference stays unknown. In PostgreSQL numeric NaN compares above infinity.
  def up do
    alter table(:car_settings), do: add(:usable_kwh_new, :decimal, precision: 5, scale: 2)

    create constraint(:car_settings, :positive_usable_kwh_new,
             check: "usable_kwh_new > 0 AND usable_kwh_new < 1000"
           )
  end

  def down do
    execute """
    DO $$ BEGIN
      IF EXISTS (SELECT FROM car_settings WHERE usable_kwh_new IS NOT NULL) THEN
        RAISE EXCEPTION 'back up per-car capacity references before rollback';
      END IF;
    END $$
    """

    drop constraint(:car_settings, :positive_usable_kwh_new)
    alter table(:car_settings), do: remove(:usable_kwh_new)
  end
end
