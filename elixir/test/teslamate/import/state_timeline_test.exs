defmodule TeslaMate.Import.StateTimelineTest do
  use TeslaMate.DataCase, async: true
  alias TeslaMate.{Log, Repo}
  alias TeslaMate.Log.State
  alias TeslaMate.Import.{Checkpoint, StateTimeline}

  @date ~U[2026-03-03 10:00:20.500000Z]

  defp car(id),
    do: elem(Log.create_car(%{vin: "TEST#{id}", eid: id, vid: id, name: "Original"}), 1)

  defp run(c) do
    {:ok, run} = Checkpoint.start_run("case-#{c.id}", "Etc/UTC")
    :ok = Checkpoint.set_car(run.id, c.id)
    {:ok, limit} = Checkpoint.original_date_limit(run.id, c.id)
    {run, limit}
  end

  test "the historical prefix never reopens, shortens or replaces the native timeline" do
    c = car(102)
    {:ok, native1} = Log.start_state(c, :offline, date: @date)
    {:ok, native2} = Log.start_state(c, :online, date: DateTime.add(@date, 300))
    baseline = Repo.all(from s in State, where: s.id in ^[native1.id, native2.id], order_by: s.id)
    {run, limit} = run(c)
    assert limit == @date
    before = DateTime.add(@date, -30)
    transition = DateTime.add(@date, -10)
    assert {:ok, first} = StateTimeline.observe(run.id, c, :online, before)
    assert first.end_date == @date
    assert {:ok, ^first} = StateTimeline.observe(run.id, c, :online, DateTime.add(before, 1))
    assert {:ok, last} = StateTimeline.observe(run.id, c, :asleep, transition)
    assert Repo.get!(State, first.id).end_date == transition
    assert last.end_date == @date
    assert {:error, :outside_csv_prefix} = StateTimeline.observe(run.id, c, :offline, @date)
    assert {:error, :reversed_csv_clock} = StateTimeline.observe(run.id, c, :online, before)

    assert {:error, :conflicting_csv_clock} =
             StateTimeline.observe(run.id, c, :online, transition)

    assert baseline ==
             Repo.all(from s in State, where: s.id in ^[native1.id, native2.id], order_by: s.id)
  end

  test "an import ignores conflicting first-row IDs instead of reassigning either car" do
    c = car(103)
    d = car(104)
    assert {:error, :vehicle_conflict} = Log.car_for_csv(%{eid: c.eid, vid: c.vid, vin: d.vin})
    assert {:error, :vehicle_conflict} = Log.car_for_csv(%{eid: d.eid, vid: d.vid, vin: c.vin})

    assert {:ok, existing} =
             Log.car_for_csv(%{eid: c.eid, vid: c.vid, vin: c.vin, name: "Old Name"})

    assert {:ok, existing_again} =
             Log.car_for_csv(%{eid: 999_999, vid: Integer.to_string(c.vid), vin: c.vin})

    assert existing_again.id == c.id
    assert existing_again.eid == c.eid
    assert {:error, :vehicle_conflict} = Log.car_for_csv(%{eid: d.eid, vid: c.vid, vin: c.vin})
    assert existing.name == "Original"
    assert Log.get_car!(d.id).vin == d.vin
  end
end
