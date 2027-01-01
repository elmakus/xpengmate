defmodule TeslaMate.Import.SessionOwner do
  @moduledoc false
  import Ecto.Query

  alias TeslaMate.Import.Run
  alias TeslaMate.Log.{Car, ChargingProcess, Drive}
  alias TeslaMate.Repo

  # Only the CSV recorder calls these functions. The session row is created
  # *inside* the claim transaction, not adopted by matching a car or date.
  def open(run_id, car_id, schema, create) when schema in [Drive, ChargingProcess] do
    transact(run_id, car_id, fn run ->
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
    transact(run_id, car_id, fn run ->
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

  # ZIP/relay ownership is lazily initialized by the separate history writer.
  # A query failure raises and rolls back; it is not interpreted as "unowned".
  defp history_owned?(schema, id) do
    case Repo.query!(
           "SELECT to_regclass(format('%I.xpengmate_import', current_schema())) IS NOT NULL"
         ).rows do
      [[false]] ->
        false

      [[true]] ->
        kinds =
          if schema == Drive, do: ~w(drive export-drive), else: ~w(charging_process export-charge)

        [[owned]] =
          Repo.query!(
            "SELECT EXISTS(SELECT FROM xpengmate_import WHERE target_id=$1 AND kind=ANY($2::text[]))",
            [id, kinds]
          ).rows

        owned
    end
  end

  defp transact(run_id, car_id, fun) do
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
