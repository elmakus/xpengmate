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
             Log.start_charging_process(car, %{
               date: t,
               latitude: nil,
               longitude: nil,
               battery_level: 50
             })

    assert is_nil(cp.position_id)
    assert is_nil(cp.address_id) and is_nil(cp.geofence_id)
  end

  test "same or older source fix cannot create another point; measurements remain" do
    {:ok, car} = Log.create_car(%{eid: 43, vid: 43, vin: "TEST-ONLY-2", model: "XPeng"})
    {:ok, drive} = Log.start_drive(car)
    t = ~U[2026-01-01 00:00:00.000000Z]
    row = %{date: t, latitude: 0.0, longitude: 0.0, gps_as_of: t, speed: 0}
    {:ok, cached} = Log.insert_position(drive, %{row | gps_as_of: DateTime.add(t, -100)})
    assert is_nil(cached.latitude)
    {:ok, first} = Log.insert_position(drive, row)
    assert not is_nil(first.latitude)
    {:ok, repeated} = Log.insert_position(drive, %{row | date: DateTime.add(t, 1), speed: 10})
    assert is_nil(repeated.latitude) and repeated.speed == 10

    {:ok, newer} =
      Log.insert_position(drive, %{row | date: DateTime.add(t, 30), gps_as_of: DateTime.add(t, 2)})

    assert not is_nil(newer.latitude)
  end
end
