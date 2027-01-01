defmodule TeslaMate.Import.SessionOwner do
  @moduledoc false
  import Ecto.Query

  alias TeslaMate.Import.{Checkpoint, RejectedRow, Run}
  alias TeslaMate.Log.{Car, Charge, ChargingProcess, Drive, Position}
  alias TeslaMate.Log
  alias TeslaMate.Repo

  # Only the CSV recorder calls these functions. The session row is created
  # *inside* the claim transaction, not adopted by matching a car or date.
  def open(run_id, car_id, schema, create) when schema in [Drive, ChargingProcess] do
    with_run(run_id, car_id, fn run ->
      slot = slot(schema)
      unless is_nil(Map.fetch!(run, slot)), do: Repo.rollback(:session_already_owned)

      case create.() do
        {:ok, %^schema{car_id: ^car_id, end_date: nil, id: id} = session} when is_integer(id) ->
          put(run, slot, id)
          session

        {:error, reason} ->
          Repo.rollback(reason)

        _ ->
          Repo.rollback(:invalid_session)
      end
    end)
  end

  # A second checkout (or a stale callback) may not finish another run's row.
  def close(run_id, car_id, %schema{id: id}, finish) when schema in [Drive, ChargingProcess] do
    with_run(run_id, car_id, fn run ->
      slot = slot(schema)
      unless Map.fetch!(run, slot) == id and is_integer(id), do: Repo.rollback(:not_owned)

      session =
        Repo.one(
          from s in schema,
            where: s.id == ^id and s.car_id == ^car_id and is_nil(s.end_date),
            lock: "FOR UPDATE"
        )

      unless session, do: Repo.rollback(:session_changed)

      if match?(%ChargingProcess{cost: cost} when not is_nil(cost), session),
        do: Repo.rollback(:protected_session)

      if history_owned?(schema, id), do: Repo.rollback(:protected_session)
      protect_children!(session, run.date_limit)

      case finish.(session) do
        {:ok, %^schema{id: ^id} = finished} ->
          if Repo.exists?(from s in schema, where: s.id == ^id and is_nil(s.end_date)),
            do: Repo.rollback(:session_still_open)

          put(run, slot, nil)
          finished

        {:error, reason} ->
          Repo.rollback(reason)

        _ ->
          Repo.rollback(:invalid_session)
      end
    end)
  end

  # Recovery uses only the two IDs captured when *this* recorder inserted a
  # row. Neither a similar timestamp nor an empty cutoff grants permission.
  def pending(%Run{open_drive_id: drive, open_charging_process_id: charge}) do
    [{Drive, drive}, {ChargingProcess, charge}]
    |> Enum.reject(fn {_, id} -> is_nil(id) end)
    |> Enum.map(fn {schema, id} -> struct(schema, id: id) end)
  end

  def ambiguous_legacy?(%Run{
        open_drive_id: nil,
        open_charging_process_id: nil,
        car_id: car_id,
        date_limit: cutoff
      })
      when is_integer(car_id) do
    # Older releases did not record session ownership. Only inspect; never
    # adopt an unclaimed row. A definitely later native session is harmless.
    ds = from d in Drive, where: d.car_id == ^car_id and is_nil(d.end_date)
    cs = from c in ChargingProcess, where: c.car_id == ^car_id and is_nil(c.end_date)

    if cutoff do
      Repo.exists?(
        from d in ds,
          left_join: p in Position,
          on: p.drive_id == d.id,
          where: d.start_date < ^cutoff or p.date < ^cutoff
      ) or
        Repo.exists?(
          from c in cs,
            left_join: ch in Charge,
            on: ch.charging_process_id == c.id,
            where: c.start_date < ^cutoff or ch.date < ^cutoff
        )
    else
      Repo.exists?(ds) or Repo.exists?(cs)
    end
  end

  def ambiguous_legacy?(_), do: false

  def recover(run_id, car_id, %schema{} = ref, row) when schema in [Drive, ChargingProcess] do
    case close(run_id, car_id, ref, &finish/1) do
      {:ok, _} -> :closed
      {:error, reason} -> {:held, reason}
    end
  rescue
    DBConnection.EncodeError ->
      # Encoding the aggregate can fail although each source row fits (e.g.
      # a very long drive). Without the exact last row, leave it for review.
      reject_unstorable(run_id, car_id, ref, row)

    _ in [DBConnection.ConnectionError, Postgrex.Error] ->
      {:held, :database_unavailable}
  end

  defp finish(%Drive{} = drive), do: Log.close_drive(drive, lookup_address: false)
  defp finish(%ChargingProcess{} = charge), do: Log.complete_charging_process(charge)

  defp reject_unstorable(_, _, _, nil), do: {:held, :unreportable_source_row}

  defp reject_unstorable(run_id, car_id, ref, {path, line, fingerprint})
       when is_binary(path) and is_integer(line) and is_binary(fingerprint) do
    rejected = RejectedRow.new(path, line, :unstorable_session, [], fingerprint)

    case close(run_id, car_id, ref, fn session ->
           unless oversized_duration?(session), do: Repo.rollback(:unexplained_encoding_failure)

           case Checkpoint.record_rejection(run_id, rejected) do
             :existing -> Repo.rollback(:already_reported)
             :inserted -> delete_session(session)
           end
         end) do
      {:ok, _} -> {:removed, rejected}
      {:error, reason} -> {:held, reason}
    end
  end

  defp reject_unstorable(_, _, _, _), do: {:held, :unreportable_source_row}

  # The known aggregate failure is a smallint overflow. A generic EncodeError
  # (including one after a provisional update) is not proof a source row is bad.
  defp oversized_duration?(session) do
    samples =
      case session do
        %Drive{id: id} -> from p in Position, where: p.drive_id == ^id
        %ChargingProcess{id: id} -> from c in Charge, where: c.charging_process_id == ^id
      end

    case Repo.one(from s in samples, select: {min(s.date), max(s.date)}) do
      {%DateTime{} = first, %DateTime{} = last} ->
        DateTime.diff(last, first, :microsecond) >= (32_767 * 60 + 30) * 1_000_000

      _ ->
        false
    end
  end

  defp delete_session(%Drive{id: id} = session) do
    Repo.delete_all(from p in Position, where: p.drive_id == ^id)
    Repo.delete(session)
  end

  defp delete_session(%ChargingProcess{} = session) do
    # The standalone position may be independent or shared. Destroying it
    # is not necessary to remove an unstorable, owned session.
    Repo.delete(session)
  end

  defp protect_children!(%Drive{id: id, car_id: car}, cutoff) do
    if Repo.exists?(from r in "terrain_elevation_queue", where: r.drive_id == ^id),
      do: Repo.rollback(:protected_session)

    points =
      Repo.all(
        from p in Position,
          where: p.drive_id == ^id,
          select: {p.id, p.date, p.car_id},
          order_by: p.id,
          lock: "FOR UPDATE"
      )

    ids = Enum.map(points, &elem(&1, 0))

    if Enum.any?(points, fn {_, date, c} -> c != car or outside?(date, cutoff) end) or
         (cutoff != nil and points == []),
       do: Repo.rollback(:outside_csv_prefix)

    if ids != [] and
         (Repo.exists?(from c in ChargingProcess, where: c.position_id in ^ids) or
            Repo.exists?(
              from d in Drive,
                where: d.id != ^id and (d.start_position_id in ^ids or d.end_position_id in ^ids)
            ) or
            marked?(~w(position), ids)),
       do: Repo.rollback(:protected_session)
  end

  defp protect_children!(%ChargingProcess{id: id}, cutoff) do
    if Repo.exists?(
         from c in "xpengmate_export_charge_coverage", where: c.charging_process_id == ^id
       ) or
         Repo.exists?(from c in "xpengmate_evconduit_curve", where: c.charging_process_id == ^id),
       do: Repo.rollback(:protected_session)

    dates =
      Repo.all(
        from c in Charge,
          where: c.charging_process_id == ^id,
          select: c.date,
          order_by: c.id,
          lock: "FOR UPDATE"
      )

    if (cutoff != nil and dates == []) or Enum.any?(dates, &outside?(&1, cutoff)),
      do: Repo.rollback(:outside_csv_prefix)
  end

  defp outside?(_, nil), do: false
  defp outside?(date, cutoff), do: DateTime.compare(date, cutoff) != :lt

  # ZIP/relay ownership is lazily initialized by the separate history writer.
  # A query failure raises and rolls back; it is not interpreted as "unowned".
  @doc false
  def history_owned?(schema, id),
    do:
      marked?(
        if(schema == Drive, do: ~w(drive export-drive), else: ~w(charging_process export-charge)),
        [id]
      )

  defp marked?(kinds, ids) do
    case Repo.query!(
           "SELECT to_regclass(format('%I.xpengmate_import',current_schema())) IS NOT NULL"
         ).rows do
      [[false]] ->
        false

      [[true]] ->
        [[found]] =
          Repo.query!(
            "SELECT EXISTS(SELECT FROM xpengmate_import WHERE target_id=ANY($1::bigint[]) AND kind=ANY($2::text[]))",
            [ids, kinds]
          ).rows

        found
    end
  end

  def with_run(run_id, car_id, fun) do
    Repo.transaction(fn ->
      run =
        Repo.one(
          from r in Run,
            where: r.id == ^run_id and r.car_id == ^car_id and r.status == :running,
            lock: "FOR UPDATE"
        )

      unless run, do: Repo.rollback(:inactive_or_foreign_run)
      Repo.one!(from c in Car, where: c.id == ^car_id, select: c.id, lock: "FOR UPDATE")
      fun.(run)
    end)
  end

  defp put(run, slot, value) do
    run |> Ecto.Changeset.change([{slot, value}]) |> Repo.update!()
  end

  defp slot(Drive), do: :open_drive_id
  defp slot(ChargingProcess), do: :open_charging_process_id
end
