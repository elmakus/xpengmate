defmodule TeslaMate.Terrain.UpdatePositionsTest do
  use TeslaMate.DataCase
  alias TeslaMate.{Log, Terrain}
  alias TeslaMate.Log.Drive
  @start ~U[2024-01-01 12:00:00.000000Z]

  setup do
    {:ok, car} = Log.create_car(%{efficiency: 0.15, eid: 42, vid: 42, model: "G6", vin: "test"})
    {:ok, drive} = Log.start_drive(car, @start)
    %{car: car, drive: drive}
  end

  defp point(d, i, origin, attrs) do
    date = DateTime.add(@start, i)
    {:ok, p} = Log.insert_position(d, Map.merge(%{date: date, odometer: 42.0 + i}, attrs), origin)
    p
  end

  defp fix(d, i, origin, attrs \\ %{}) do
    point(
      d,
      i,
      origin,
      Map.merge(%{gps_as_of: DateTime.add(@start, i), latitude: i, longitude: 0}, attrs)
    )
  end

  defp close(d) do
    {:ok, d} = Log.close_drive(d, lookup_address: false)
    d
  end

  defp answers(points, values),
    do:
      Enum.zip_with(points, values, fn p, v -> {p.id, {Log.Terrain.proof(p), v}} end) |> Map.new()

  test "worker resolves queued, closed, old accepted coordinates and leaves a new subscriber no work",
       %{drive: d, test: name} do
    first = fix(d, 0, :poll)
    second = fix(d, 1, :poll)
    third = fix(d, 2, :poll)
    assert Log.get_terrain_elevation_drives() == []
    close(d)
    assert [%{id: id}] = Log.get_terrain_elevation_drives()
    assert id == d.id
    srtm = :"srtm_#{name}"

    start_supervised!(
      {SRTMMock,
       name: srtm,
       pid: self(),
       responses: %{
         {0.0, 0.0} => fn -> {:ok, 100} end,
         {1.0, 0.0} => fn ->
           Process.sleep(110)
           {:ok, 130}
         end,
         {2.0, 0.0} => fn -> {:ok, 120} end
       }}
    )

    start_supervised!({Terrain, name: name, timeout: 100, deps_srtm: {SRTMMock, srtm}})
    repair = start_supervised!({Terrain.Repair, name: nil, deps_terrain: {Terrain, name}})

    for n <- [0.0, 1.0, 2.0],
        do: assert_receive({SRTM, {:get_elevation, ^n, +0.0, [disk_cache_path: _, sources: []]}})

    TestHelper.eventually(fn -> assert [] == Log.get_terrain_elevation_drives() end)
    assert Enum.map([first, second, third], &Repo.reload!(&1).elevation) == [100, 130, 120]
    assert %Drive{ascent: 30, descent: 10} = Repo.reload!(d)
    send(repair, :repair)
    refute_receive {SRTM, _}
  end

  test "proof follows coordinates; a changed fix or manual update wins; no-data settles without making a zero",
       %{drive: d} do
    a = fix(d, 0, :poll)
    b = fix(d, 1, :poll)
    close(d)
    Log.update_position(a, %{longitude: 1})
    Log.update_position(b, %{elevation: 66})
    :ok = Log.add_terrain_elevation(d.id, answers([a, b], [10, 11]), :complete)
    assert Repo.reload!(a).elevation == nil
    assert Repo.reload!(b).elevation == 66
    assert [_job] = Log.get_terrain_elevation_drives()
    [new_a] = Log.get_positions_without_elevation(d.id)
    :ok = Log.add_terrain_elevation(d.id, answers([new_a], [nil]), :complete)
    assert [] == Log.get_terrain_elevation_drives()
    assert is_nil(Repo.reload!(d).ascent)
  end

  test "unlocated real observations discriminate polling, streaming and mixed legacy evidence", %{
    drive: d
  } do
    unlocated = point(d, 0, :stream, %{elevation: 123})
    point(d, 1, :poll, %{})
    a = fix(d, 2, :poll)
    b = fix(d, 3, :poll)
    assert [b.id] == Enum.map(Log.get_positions_without_elevation(d.id), & &1.id)
    assert Repo.reload!(unlocated).elevation == 123
    assert is_nil(Repo.reload!(a).elevation)
    unproved = point(d, 4, nil, %{streamed: false})
    assert unproved.streamed == nil
    assert Log.get_positions_without_elevation(d.id) == []
    close(d)
    assert Log.get_terrain_elevation_drives() == []
  end

  test "unproved coords, naked stream coords and out-of-window acquisitions never request lookup",
       %{drive: d} do
    point(d, 0, :stream, %{elevation: 9})
    point(d, 1, :poll, %{})
    point(d, 2, :poll, %{latitude: 0, longitude: 0})
    p = point(d, 3, :poll, %{latitude: 0, longitude: 1, gps_as_of: DateTime.add(@start, 8)})
    assert is_nil(p.gps_as_of)
    assert [] == Log.get_positions_without_elevation(d.id)
    close(d)
    assert [] == Log.get_terrain_elevation_drives()
  end

  test "explicit history ownership wins even if independently attached positions are marked", %{
    drive: d
  } do
    fix(d, 0, :poll)
    fix(d, 1, :poll)
    close(d)
    assert [_] = Log.get_terrain_elevation_drives()
    Repo.query!("CREATE TABLE IF NOT EXISTS xpengmate_import(kind text,target_id bigint)")
    Repo.query!("INSERT INTO xpengmate_import(kind,target_id) VALUES('export-drive',$1)", [d.id])
    assert [] == Log.get_positions_without_elevation(d.id)
    assert [] == Log.get_terrain_elevation_drives()
    :ok = Log.add_terrain_elevation(d.id, %{}, :complete)
    assert Repo.exists?(from q in "terrain_elevation_queue", where: q.drive_id == ^d.id)
  end

  test "closed gap uses event-time order; no provisional fills and no queue starvation", %{
    car: car,
    drive: d
  } do
    point(d, 0, :stream, %{})
    point(d, 1, :poll, %{})
    # This later stream arrives first, so the final poll qualifies by date only.
    point(d, 5, :stream, %{elevation: 122})
    point(d, 2, :poll, %{})
    candidate = fix(d, 3, :poll)
    assert Log.get_positions_without_elevation(d.id) == []
    close(d)
    assert [candidate.id] == Enum.map(Log.get_positions_without_elevation(d.id), & &1.id)
    {:ok, d2} = Log.start_drive(car, DateTime.add(@start, 10))
    fix(d2, 10, :poll)
    fix(d2, 11, :poll)
    close(d2)
    :ok = Log.add_terrain_elevation(d.id, %{}, :failed, now: DateTime.add(@start, 15))
    assert [d2.id, d.id] == Enum.map(Log.get_terrain_elevation_drives(), & &1.id)
    Repo.delete!(d)
    assert [d2.id] == Enum.map(Log.get_terrain_elevation_drives(), & &1.id)
  end

  test "changed owner at the write boundary cannot be repaired; copying an old marker cannot bless a standalone row",
       %{car: car, drive: d} do
    {:ok, legacy} =
      Log.insert_position(car, %{
        date: @start,
        gps_as_of: @start,
        latitude: 0,
        longitude: 0,
        odometer: 42.0
      })

    assert legacy.streamed == nil
    same = fix(d, 0, :poll)
    assert same.id == legacy.id and is_nil(same.streamed)
    fix(d, 1, :poll)
    close(d)
    assert Log.get_terrain_elevation_drives() == []
  end

  test "mixed actual measured heights produce NULL rather than false zero on overflow", %{
    car: car
  } do
    for {i, last, want} <- [{1, 0, 0}, {2, 32767, 32767}, {3, 32768, nil}] do
      {:ok, d} = Log.start_drive(car, @start)
      point(d, 0, :stream, %{elevation: -1, odometer: 2.0 * i})
      point(d, 1, :stream, %{elevation: last - 1, odometer: 2.0 * i + 1})
      # Both measured stream values are stored regardless of the absent fix.
      closed = close(d)
      assert closed.ascent == want
      assert closed.descent == 0
    end
  end
end
