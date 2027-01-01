defmodule TeslaMate.Import.SessionOwnerTest do
  use TeslaMate.DataCase, async: false
  alias TeslaMate.Import.{Checkpoint, Run, SessionOwner}
  alias TeslaMate.Log.{Drive, ChargingProcess}
  alias TeslaMate.{Log, Repo}
  @date ~U[2026-01-01 11:00:00.000000Z]

  defp car do
    id = System.unique_integer([:positive])
    {:ok, car} = Log.create_car(%{eid: id, vid: id, vin: "test-#{id}"})
    car
  end

  defp run(car) do
    {:ok, run} = Checkpoint.start_run("test-#{car.id}", "Etc/UTC")
    :ok = Checkpoint.set_car(run.id, car.id)
    :ok = Checkpoint.capture_date_limit(run.id, nil)
    run
  end

  test "a nil cutoff and equal dates do not let another open drive be claimed or closed" do
    car = car()
    run = run(car)
    {:ok, native} = Log.start_drive(car, @date)
    {:ok, owned} = SessionOwner.open(run.id, car.id, Drive, fn -> Log.start_drive(car, @date) end)
    assert Repo.get!(Run, run.id).open_drive_id == owned.id

    assert {:error, :session_already_owned} =
             SessionOwner.open(run.id, car.id, Drive, fn -> flunk() end)

    assert {:error, :not_owned} = SessionOwner.close(run.id, car.id, native, fn _ -> flunk() end)
    assert {:error, :sessions_left_open} = Checkpoint.abandon_run(run.id)
    assert {:error, :sessions_left_open} = Checkpoint.complete_run(run.id)

    assert {:error, :session_still_open} =
             SessionOwner.close(run.id, car.id, owned, fn row -> {:ok, row} end)

    assert {:error, :rejected} =
             SessionOwner.close(run.id, car.id, owned, fn _ -> {:error, :rejected} end)

    assert Repo.get!(Run, run.id).open_drive_id == owned.id

    assert {:ok, _} =
             SessionOwner.close(run.id, car.id, owned, fn row ->
               row |> Drive.changeset(%{end_date: DateTime.add(@date, 60)}) |> Repo.update()
             end)

    assert Repo.get!(Run, run.id).open_drive_id == nil
    assert Repo.get!(Drive, native.id).end_date == nil
    assert :ok = Checkpoint.complete_run(run.id)
  end

  test "recovery closes the claimed drive, not its unowned same-time twin; no ID never grants ownership" do
    car = car()
    run = run(car)
    {:ok, native} = Log.start_drive(car, @date)
    {:ok, owned} = SessionOwner.open(run.id, car.id, Drive, fn -> Log.start_drive(car, @date) end)

    for drive <- [native, owned], {offset, meter} <- [{0, 100}, {120, 103}] do
      {:ok, _} = Log.insert_position(drive, %{date: DateTime.add(@date, offset), odometer: meter})
    end

    assert :closed = SessionOwner.recover(run.id, car.id, owned, nil)
    assert Repo.get!(Drive, owned.id).duration_min == 2
    assert Repo.get!(Drive, native.id).end_date == nil
    assert {:held, :not_owned} = SessionOwner.recover(run.id, car.id, native, {"file", 2, "fp"})
    assert SessionOwner.ambiguous_legacy?(Repo.get!(Run, run.id))
    assert Repo.get!(Drive, native.id).end_date == nil
  end

  test "the wrong car and an inserted foreign row both roll back" do
    a = car()
    foreign = car()
    run = run(a)

    assert {:error, :inactive_or_foreign_run} =
             SessionOwner.open(run.id, foreign.id, Drive, fn -> flunk() end)

    assert {:error, :invalid_session} =
             SessionOwner.open(run.id, a.id, Drive, fn -> Log.start_drive(foreign, @date) end)

    refute Repo.exists?(Drive)
    refute Repo.get!(Run, run.id).open_drive_id
  end

  test "even zero manual cost protects the CSV charge during recovery" do
    car = car()
    run = run(car)

    {:ok, proc} =
      SessionOwner.open(run.id, car.id, ChargingProcess, fn ->
        Log.start_charging_process(car, %{date: @date, latitude: nil, longitude: nil}, @date,
          lookup_address: false
        )
      end)

    {:ok, _} = Log.update_charging_process(proc, %{cost: 0})

    assert {:error, :protected_session} =
             SessionOwner.close(run.id, car.id, proc, fn _ -> flunk() end)

    assert Repo.get!(Run, run.id).open_charging_process_id == proc.id
    assert Decimal.equal?(Repo.get!(ChargingProcess, proc.id).cost, 0)
  end
end
