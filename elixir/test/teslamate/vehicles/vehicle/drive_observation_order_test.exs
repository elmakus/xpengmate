defmodule TeslaMate.Vehicles.Vehicle.DriveObservationOrderTest do
  use TeslaMate.VehicleCase, async: false
  alias TeslaApi.Stream.Data, as: Frame

  for {gear, moving, finish_delta} <- [{"P", "R", 2}, {nil, "N", 3}] do
    @tag :capture_log
    test "late #{inspect(gear)} after #{moving} is history, not a stop (end +#{finish_delta})", %{
      test: name
    } do
      t = DateTime.to_unix(DateTime.utc_now(), :millisecond)
      late_at = DateTime.from_unix!(t + 1, :millisecond)
      moving_at = DateTime.from_unix!(t + 2, :millisecond)
      end_at = DateTime.from_unix!(t + unquote(finish_delta), :millisecond)

      events = [
        {:ok, online_event(t - 1)},
        {:ok, drive_event(t, "D", 10)},
        held({:ok, drive_event(t + 1, unquote(gear), 0)}),
        held({:ok, drive_event(t + unquote(finish_delta), "P", 0)}),
        held({:error, :closed})
      ]

      :ok = start_vehicle(name, events)
      assert_receive {:start_drive, _car}
      assert_receive :continue?
      send(name, {:stream, %Frame{time: moving_at, shift_state: unquote(moving), speed: 20}})
      assert_receive {:insert_position, drive, %{date: ^moving_at}}
      send(:"api_#{name}", :continue)
      assert_receive {:insert_position, ^drive, %{date: ^late_at}}
      assert_receive :continue?

      assert {:driving,
              %{
                newest_drive_position: %{date: ^moving_at},
                last_response: %{drive_state: %{shift_state: unquote(moving)}}
              }} = :sys.get_state(name)

      refute_received {:close_drive, _, _}
      send(:"api_#{name}", :continue)
      assert_receive {:insert_position, ^drive, %{date: ^end_at}}
      assert_receive {:close_drive, ^drive, _}
      assert_receive :continue?
      assert {:online, %{newest_drive_position: nil}} = :sys.get_state(name)
      refute_received {:start_drive, _}
    end
  end

  @tag :capture_log
  test "a delayed poll can update range and climate, never roll back the drive or newer poll", %{
    test: name
  } do
    t = DateTime.to_unix(DateTime.utc_now(), :millisecond)

    poll = fn delta, temp, range ->
      ms = t + delta

      online_event(ms,
        drive_state: %{shift_state: "P", speed: 0},
        charge_state: %{
          timestamp: ms,
          battery_level: 40,
          usable_battery_level: 39,
          est_battery_range: range
        },
        climate_state: %{timestamp: ms, inside_temp: temp}
      )
    end

    :ok =
      start_vehicle(name, [
        {:ok, online_event(t - 1)},
        {:ok, drive_event(t, "D", 10)},
        held({:ok, poll.(15, 18.5, 100)}),
        held({:ok, poll.(14, 5.0, 50)}),
        held({:ok, drive_event(t + 30, "P", 0)}),
        held({:error, :closed})
      ])

    assert_receive {:start_drive, _}
    assert_receive :continue?
    at = DateTime.from_unix!(t + 22, :millisecond)
    send(name, {:stream, %Frame{time: at, shift_state: "R", speed: 20, soc: 66}})
    assert_receive {:insert_position, drive, %{date: ^at}}

    for delta <- [15, 14] do
      stamp = DateTime.from_unix!(t + delta, :millisecond)
      send(:"api_#{name}", :continue)
      assert_receive {:insert_position, ^drive, %{date: ^stamp}}
      assert_receive :continue?

      assert {:driving, %{last_response: %{drive_state: %{shift_state: "R"}}}} =
               :sys.get_state(name)

      summary = TeslaMate.Vehicles.Vehicle.summary(Process.whereis(name))
      assert summary.inside_temp == 18.5
      assert summary.battery_level == 66
      assert summary.usable_battery_level == 39
      assert_in_delta summary.est_battery_range_km, 160.93, 0.01
      refute_received {:close_drive, _, _}
    end

    send(:"api_#{name}", :continue)
    assert_receive {:close_drive, ^drive, _}
  end
end
