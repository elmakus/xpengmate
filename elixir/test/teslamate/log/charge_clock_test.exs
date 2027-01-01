defmodule TeslaMate.Log.ChargeClockTest do
  use TeslaMate.DataCase, async: false
  alias TeslaMate.Log

  test "a shared endpoint must still belong to this car and this charge instant" do
    {:ok, car} = Log.create_car(%{eid: 77, vid: 77, vin: "SYNTHETIC-A"})
    {:ok, other} = Log.create_car(%{eid: 78, vid: 78, vin: "SYNTHETIC-B"})
    t = ~U[2026-01-01 01:23:00.000000Z]
    attrs = %{date: t, gps_as_of: t, latitude: 0.0, longitude: 0.0, battery_level: 51}
    {:ok, pos} = Log.insert_position(car, attrs)
    opts = [lookup_address: false]
    {:ok, yes} = Log.start_charging_process(car, pos, DateTime.add(t, 150, :millisecond), opts)
    assert yes.position_id == pos.id

    for {target, delta} <- [{car, -1}, {car, 5}, {other, 0}] do
      date = DateTime.add(t, delta)
      {:ok, no} = Log.start_charging_process(target, pos, date, opts)
      assert no.start_date == date and no.position_id == nil and no.geofence_id == nil
    end

    assert Repo.aggregate(Log.Position, :count) == 1
  end

  test "unqualified coordinates keep non-location readings but cannot locate the charge" do
    {:ok, car} = Log.create_car(%{eid: 79, vid: 79, vin: "SYNTHETIC-C"})
    at = ~U[2026-01-01 01:23:00.000000Z]
    charged = DateTime.add(at, 10)

    {:ok, no} =
      Log.start_charging_process(
        car,
        %{date: at, gps_as_of: at, speed: 0, latitude: 10.0, longitude: 15.0, battery_level: 51},
        charged
      )

    assert no.position_id == nil and no.address_id == nil and no.start_date == charged

    assert [%{latitude: nil, longitude: nil, battery_level: 51, date: ^at}] =
             Repo.all(Log.Position)
  end
end
