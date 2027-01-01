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

  @tag :capture_log
  test "a rejected initial sample rolls back the open before a subsequent valid poll" do
    alias TeslaMate.Vehicles.Vehicle
    {:ok, car} = Log.create_car(%{eid: 81, vid: 81, vin: "SYNTHETIC-D"})

    data = %Vehicle.Data{
      car: car,
      store_position_interval: 20_000,
      deps: %{clock: Vehicle.Clock.default(), log: Log}
    }

    t = DateTime.to_unix(~U[2026-01-01 01:53:00Z], :millisecond)
    poll = TeslaMate.VehicleCase.charging_event(t, "Starting", 0.0)
    invalid = put_in(poll.charge_state.charger_phases, 0)

    assert {:keep_state, _, _} =
             Vehicle.handle_event(:internal, {:update, {:online, invalid}}, :online, data)

    refute Repo.exists?(Log.ChargingProcess)
    refute Repo.exists?(Log.Charge)
    refute Repo.exists?(Log.Position)
    valid = put_in(poll.charge_state.charger_phases, 1)

    assert {:next_state, :charging, _, _} =
             Vehicle.handle_event(:internal, {:update, {:online, valid}}, :online, data)

    assert [%{car_id: car_id}] = Repo.all(Log.ChargingProcess)
    assert car_id == car.id
    assert [%{charger_phases: 1}] = Repo.all(Log.Charge)
  end
end
