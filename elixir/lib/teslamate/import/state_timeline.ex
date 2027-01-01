defmodule TeslaMate.Import.StateTimeline do
  @moduledoc false
  import Ecto.Query
  alias TeslaMate.Import.SessionOwner
  alias TeslaMate.Log.{Car, State}
  alias TeslaMate.Repo

  # An import runs exclusively before the original native state history.
  # Never temporarily close the real open state to free up the unique index.
  def observe(run_id, %Car{id: car_id}, state, date) do
    SessionOwner.with_run(run_id, car_id, fn run ->
      unless run.date_limit_captured and match?(%DateTime{}, date),
        do: Repo.rollback(:missing_csv_clock)

      cutoff = run.date_limit
      if cutoff && DateTime.compare(date, cutoff) != :lt, do: Repo.rollback(:outside_csv_prefix)

      scope = from s in State, where: s.car_id == ^car_id

      tail =
        if cutoff do
          unless Repo.exists?(from s in scope, where: s.start_date == ^cutoff),
            do: Repo.rollback(:native_boundary_changed)

          prefix = from s in scope, where: s.start_date < ^cutoff

          latest =
            Repo.one(
              from s in prefix,
                order_by: [desc: s.start_date, desc: s.id],
                limit: 1,
                lock: "FOR UPDATE"
            )

          if latest && latest.end_date != cutoff, do: Repo.rollback(:ambiguous_csv_prefix)
          latest
        else
          Repo.one(
            from s in scope,
              order_by: [desc: s.start_date, desc: s.id],
              limit: 1,
              lock: "FOR UPDATE"
          )
        end

      if tail && is_nil(cutoff) && tail.end_date != nil, do: Repo.rollback(:ambiguous_csv_prefix)

      cond do
        is_nil(tail) ->
          insert!(car_id, state, date, cutoff)

        DateTime.compare(date, tail.start_date) == :lt ->
          Repo.rollback(:reversed_csv_clock)

        tail.state == state ->
          tail

        DateTime.compare(date, tail.start_date) == :eq ->
          Repo.rollback(:conflicting_csv_clock)

        true ->
          tail |> State.changeset(%{end_date: date}) |> Repo.update!()
          insert!(car_id, state, date, cutoff)
      end
    end)
  end

  defp insert!(car_id, state, date, cutoff) do
    %State{car_id: car_id}
    |> State.changeset(%{state: state, start_date: date, end_date: cutoff})
    |> Repo.insert!()
  end
end
