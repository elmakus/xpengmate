defmodule TeslaMate.Log.GpsEvidenceTest do
  use TeslaMate.DataCase, async: false
  alias TeslaMate.Log
  alias TeslaMate.Log.Drive

  test "telemetry without geography closes real drive and starts unlocated charge" do
    {:ok, car} = Log.create_car(%{eid: 42, vid: 42, vin: "TEST-ONLY", model: "XPeng"})
    {:ok, drive} = Log.start_drive(car)
    t = ~U[2026-01-01 00:00:00.000000Z]
    assert {:error, _} = Log.insert_position(drive, %{date: t, latitude: 11, odometer: 22})

    for {s, km} <- [{0, 11}, {60, 12}] do
      {:ok, _} =
        Log.insert_position(drive, %{
          date: DateTime.add(t, s),
          speed: 45,
          odometer: km,
          ideal_battery_range_km: 200
        })
    end

    assert {:ok, _} = Log.close_drive(drive)
    found = Repo.get!(Drive, drive.id)
    assert found.distance == 1.0
    assert is_nil(found.start_position_id) and is_nil(found.end_position_id)

    assert {:ok, cp} =
             Log.start_charging_process(
               car,
               %{
                 date: t,
                 latitude: nil,
                 longitude: nil,
                 battery_level: 50
               },
               t
             )

    assert is_nil(cp.position_id)
    assert is_nil(cp.address_id) and is_nil(cp.geofence_id)
  end

  test "missing edge odometers retain measured movement and full frame duration" do
    {:ok, car} = Log.create_car(%{eid: 44, vid: 44, vin: "SYNTH-METER", model: "XPeng"})
    {:ok, drive} = Log.start_drive(car)
    t = ~U[2026-01-01 00:00:00.000000Z]

    for {seconds, meter} <- [{0, nil}, {30, 100}, {60, 100.5}, {90, 101}, {120, nil}] do
      {:ok, _} =
        Log.insert_position(drive, %{
          date: DateTime.add(t, seconds),
          speed: 30,
          odometer: meter,
          ideal_battery_range_km: 200
        })
    end

    assert {:ok, _} = Log.close_drive(drive, lookup_address: false)
    found = Repo.get!(Drive, drive.id)

    assert {found.start_km, found.end_km, found.distance, found.duration_min} ==
             {100.0, 101.0, 1.0, 2}

    assert found.start_date == t and found.end_date == DateTime.add(t, 120)
    assert is_nil(found.start_position_id) and is_nil(found.end_position_id)
  end

  test "the very same startup acquisition is not duplicated by drive or charge" do
    {:ok, car} = Log.create_car(%{eid: 49, vid: 49, vin: "SYNTH-REUSE", model: "XPeng"})
    t = ~U[2026-01-01 00:00:00.000000Z]
    row = %{date: t, gps_as_of: t, latitude: 0, longitude: 0, speed: 0}
    {:ok, before_drive} = Log.insert_position(car, row)
    {:ok, drive} = Log.start_drive(car)
    {:ok, start_fix} = Log.insert_position(drive, row)
    assert start_fix.id == before_drive.id and start_fix.drive_id == drive.id
    {:ok, unrelated} = Log.start_charging_process(car, row, row.date, lookup_address: false)
    assert is_nil(unrelated.position_id)
    next = %{row | date: DateTime.add(t, 60), gps_as_of: DateTime.add(t, 60)}
    {:ok, before_charge} = Log.insert_position(car, next)
    {:ok, charge} = Log.start_charging_process(car, next, next.date, lookup_address: false)
    assert charge.position_id == before_charge.id
    assert Repo.aggregate(Log.Position, :count) == 2
  end

  test "an impossible future fix in retained history cannot suppress actual GPS" do
    {:ok, car} = Log.create_car(%{eid: 50, vid: 50, vin: "SYNTH-CLOCK", model: "XPeng"})
    date = ~U[2026-01-01 00:00:00.000000Z]

    Repo.insert!(%Log.Position{
      car_id: car.id,
      date: date,
      gps_as_of: DateTime.add(date, 86_400),
      latitude: Decimal.new(1),
      longitude: Decimal.new(2)
    })

    now = DateTime.add(date, 5)

    assert {:ok, row} =
             Log.insert_position(car, %{date: now, gps_as_of: now, latitude: 0, longitude: 0})

    assert row.gps_as_of == now and Decimal.equal?(row.latitude, 0)
  end

  test "same or older source fix cannot create another point; measurements remain" do
    {:ok, car} = Log.create_car(%{eid: 43, vid: 43, vin: "TEST-ONLY-2", model: "XPeng"})
    {:ok, drive} = Log.start_drive(car)
    t = ~U[2026-01-01 00:00:00.000000Z]
    row = %{date: t, latitude: 0.0, longitude: 0.0, gps_as_of: t, speed: 0, elevation: 123}
    {:ok, cached} = Log.insert_position(drive, %{row | gps_as_of: DateTime.add(t, -100)})
    assert is_nil(cached.latitude) and is_nil(cached.elevation)
    {:ok, first} = Log.insert_position(drive, row)
    assert not is_nil(first.latitude)
    {:ok, repeated} = Log.insert_position(drive, %{row | date: DateTime.add(t, 1), speed: 10})
    assert is_nil(repeated.latitude) and repeated.speed == 10

    {:ok, newer} =
      Log.insert_position(drive, %{row | date: DateTime.add(t, 30), gps_as_of: DateTime.add(t, 2)})

    assert not is_nil(newer.latitude)
  end
end
