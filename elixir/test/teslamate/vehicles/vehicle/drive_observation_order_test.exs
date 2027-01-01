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
end
