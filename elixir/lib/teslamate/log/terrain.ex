defmodule TeslaMate.Log.Terrain do
  @moduledoc false
  import Ecto.Query
  alias TeslaMate.Repo
  alias TeslaMate.Log.{Drive, Position}
  alias TeslaMate.Import.SessionOwner

  @queue "terrain_elevation_queue"

  # Only the normal recorder enqueues at close. Don't reconsider every old
  # drive every six hours: a fully answered cache void is a real result.
  def queued(_opts) do
    Repo.all(
      from q in @queue,
        join: d in Drive,
        on: d.id == q.drive_id,
        where: not is_nil(d.end_date),
        order_by: [asc_nulls_first: q.attempted_at, asc: d.id],
        select: %{id: d.id, end_date: d.end_date, queued: true}
    )
    |> Enum.filter(&live?(&1.id))
  end

  defp live?(id) do
    rows = from p in Position, join: d in Drive, on: d.id == p.drive_id, where: d.id == ^id

    Repo.exists?(rows) and
      not Repo.exists?(from [p, d] in rows, where: is_nil(p.streamed) or p.car_id != d.car_id) and
      not SessionOwner.history_owned?(Drive, id)
  end

  def enqueue(%Drive{id: id, end_date: date}) when not is_nil(date) do
    if live?(id) and Repo.exists?(candidates(id)),
      do: Repo.insert_all(@queue, [%{drive_id: id}], on_conflict: :nothing)

    :ok
  end

  def enqueue(_), do: :ok

  def missing(id),
    do: if(live?(id), do: Repo.all(from p in candidates(id), order_by: [p.date, p.id]), else: [])

  # Include unlocated points in the window: they are still observed polls
  # or stream samples. Test position eligibility only after counting the gap.
  defp candidates(id) do
    by_date = gaps(id, [:date, :id])
    by_id = gaps(id, [:id])

    from p in Position,
      join: d in Drive,
      on: d.id == p.drive_id,
      join: a in subquery(by_date),
      on: a.id == p.id,
      join: b in subquery(by_id),
      on: b.id == p.id,
      where:
        d.id == ^id and p.car_id == d.car_id and p.streamed == false and
          is_nil(p.elevation) and not is_nil(p.latitude) and not is_nil(p.longitude) and
          not is_nil(p.gps_as_of) and p.gps_as_of <= p.date and
          p.gps_as_of >= fragment("date_trunc('second',?)", d.start_date) and
          (is_nil(d.end_date) or p.gps_as_of <= d.end_date) and
          a.gap and (not is_nil(d.end_date) or b.gap)
  end

  defp gaps(id, order) do
    segments =
      from p in Position,
        where: p.drive_id == ^id,
        windows: [ordered: [order_by: ^order]],
        select: %{
          id: p.id,
          date: p.date,
          streamed: p.streamed,
          streams: filter(count(), p.streamed) |> over(partition_by: p.drive_id),
          segment: filter(count(), p.streamed) |> over(:ordered)
        }

    from p in subquery(segments),
      windows: [
        preceding: [
          partition_by: p.segment,
          order_by: ^order,
          frame: ^dynamic(fragment("ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING"))
        ]
      ],
      select: %{
        id: p.id,
        gap:
          p.streams == 0 or
            (not p.streamed and
               filter(count(), not p.streamed) |> over(:preceding) >= 2)
      }
  end

  def proof(%Position{} = p),
    do: {p.drive_id, p.car_id, p.date, p.gps_as_of, p.latitude, p.longitude}

  def apply_answers(id, answers, status, opts) when status in [:failed, :complete, :incomplete] do
    now = Keyword.get_lazy(opts, :now, &DateTime.utc_now/0)

    {:ok, :ok} =
      Repo.transaction(fn ->
        d = Repo.one(from d in Drive, where: d.id == ^id, lock: "FOR NO KEY UPDATE")

        if d && d.end_date && Repo.exists?(from q in @queue, where: q.drive_id == ^id) do
          # Keep an intervening manual elevation or changed coordinate, and
          # preserve the queue if the observed roster/authority has changed.
          Repo.all(
            from p in Position,
              where: p.drive_id == ^id,
              order_by: p.id,
              select: p.id,
              lock: "FOR UPDATE"
          )

          if live?(id), do: store(id, answers, status, now)
        end

        :ok
      end)

    :ok
  end

  defp store(id, answers, status, now) do
    positions = Repo.all(candidates(id))

    valid =
      for p <- positions,
          proof = proof(p),
          {^proof, value} <- [Map.get(answers, p.id)],
          is_nil(value) or is_integer(value),
          do: %{id: p.id, elevation: value}

    writes = Enum.reject(valid, &is_nil(&1.elevation))

    for batch <- Enum.chunk_every(writes, 1000) do
      {n, _} =
        Repo.update_all(
          from(p in Position,
            join: v in values(batch, %{id: :id, elevation: :integer}),
            on: v.id == p.id,
            where: p.drive_id == ^id and is_nil(p.elevation),
            update: [set: [elevation: v.elevation]]
          ),
          []
        )

      if n != length(batch), do: Repo.rollback(:changed_positions)
    end

    if writes != [] do
      Repo.update_all(
        from(d in Drive,
          join: e in subquery(elevation_data(id)),
          on: true,
          where: d.id == ^id,
          update: [set: [ascent: e.elevation_gains, descent: e.elevation_losses]]
        ),
        []
      )
    end

    job = from q in @queue, where: q.drive_id == ^id

    cond do
      status == :complete and length(valid) == length(positions) and
          map_size(answers) == length(valid) ->
        Repo.delete_all(job)

      status != :incomplete ->
        Repo.update_all(job, set: [attempted_at: now])

      true ->
        :ok
    end
  end

  def elevation_data(id) do
    deltas =
      from p in Position,
        where: p.drive_id == ^id and not is_nil(p.elevation),
        select: %{
          delta:
            fragment("?::bigint", p.elevation) -
              (lag(p.elevation) |> over(order_by: [asc: p.date, asc: p.id]))
        }

    from row in subquery(deltas),
      select: %{
        elevation_gains:
          fragment(
            "CASE WHEN count(?) > 0 AND sum(greatest(?, 0)) <= 32767 THEN sum(greatest(?, 0))::int END",
            row.delta,
            row.delta,
            row.delta
          ),
        elevation_losses:
          fragment(
            "CASE WHEN count(?) > 0 AND sum(greatest(-?, 0)) <= 32767 THEN sum(greatest(-?, 0))::int END",
            row.delta,
            row.delta,
            row.delta
          )
      }
  end
end
