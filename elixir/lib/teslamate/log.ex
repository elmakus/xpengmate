defmodule TeslaMate.Log do
  @moduledoc """
  The Log context.
  """

  require Logger

  import TeslaMate.CustomExpressions
  import Ecto.Query, warn: false

  alias __MODULE__.{Car, Drive, Update, ChargingProcess, Charge, Position, State}
  alias TeslaMate.{Repo, Locations, Settings}
  alias TeslaMate.Locations.GeoFence
  alias TeslaMate.Settings.{CarSettings, GlobalSettings}

  ## Car

  def list_cars do
    Repo.all(Car)
  end

  def list_car_ids_by_display_order do
    display_order_query()
    |> select([c], c.id)
    |> Repo.all()
  end

  def move_car(car_id, direction) when direction in [:up, :down] do
    Repo.transaction(fn ->
      # Rows re-fetched after waiting on a lock may come back out of ORDER BY order
      cars =
        display_order_query()
        |> lock("FOR UPDATE")
        |> Repo.all()
        |> Enum.sort_by(&{&1.display_priority, &1.id})

      index = Enum.find_index(cars, &(&1.id == car_id)) || Repo.rollback(:not_found)
      neighbour = if direction == :up, do: index - 1, else: index + 1

      cars =
        if neighbour >= 0 and neighbour < length(cars) do
          moved =
            cars
            |> List.replace_at(index, Enum.at(cars, neighbour))
            |> List.replace_at(neighbour, Enum.at(cars, index))

          for {car, priority} <- Enum.with_index(moved, 1), car.display_priority != priority do
            {:ok, _car} = car |> Car.changeset(%{display_priority: priority}) |> Repo.update()
          end

          moved
        else
          cars
        end

      Enum.map(cars, & &1.id)
    end)
  end

  defp display_order_query do
    from(c in Car, order_by: [asc: c.display_priority, asc: c.id])
  end

  def get_car!(id) do
    Repo.get!(Car, id)
  end

  def get_car_by([{_key, nil}]), do: nil
  def get_car_by([{_key, _val}] = opts), do: Repo.get_by(Car, opts)

  # Historical CSV identity must never rebind an existing native car.
  def car_for_csv(attrs) do
    with {:ok, {car, _status}} <- register_csv_car(attrs, %CarSettings{}), do: {:ok, car}
  end

  def register_csv_car(%{vid: value} = attrs, settings) when is_binary(value) do
    case Ecto.Type.cast(:integer, value) do
      {:ok, id} when is_integer(id) -> register_csv_car(%{attrs | vid: id}, settings)
      _ -> {:error, :vehicle_data_incomplete}
    end
  end

  def register_csv_car(%{vin: vin, vid: vid, eid: eid} = attrs, %CarSettings{} = settings)
      when is_binary(vin) and byte_size(vin) > 0 and is_integer(vid) and is_integer(eid) do
    Repo.transaction(fn ->
      matches =
        Repo.all(
          from c in Car,
            where: c.vin == ^vin or c.vid == ^vid or c.eid == ^eid,
            order_by: c.id,
            lock: "FOR UPDATE"
        )

      case matches do
        # CSV event ids are synthetic; never persist one over a native id.
        [%Car{vin: ^vin, vid: ^vid} = car] ->
          {car, :existing}

        [] ->
          case %Car{settings: settings} |> Car.changeset(attrs) |> Repo.insert() do
            {:ok, car} -> {car, :created}
            {:error, reason} -> Repo.rollback(reason)
          end

        _ ->
          Repo.rollback(:vehicle_conflict)
      end
    end)
  end

  def register_csv_car(_, _), do: {:error, :vehicle_data_incomplete}

  # Only the creator carries this in-memory capability. It is never restored
  # from a VIN, date, or checkpoint. Keep recorder-only settings on its car.
  def fill_csv_metadata(
        {run, id, registered_eid},
        run,
        %Car{id: id} = car,
        %TeslaApi.Vehicle{
          state: "online",
          vehicle_config: %TeslaApi.Vehicle.State.VehicleConfig{}
        } = vehicle,
        attrs
      )
      when is_integer(run) and is_integer(id) do
    with {:ok, vid} when is_integer(vid) <- Ecto.Type.cast(:integer, vehicle.vehicle_id),
         %Car{eid: ^registered_eid, vid: ^vid, vin: vin} = locked when vin == vehicle.vin <-
           Repo.one(from c in Car, where: c.id == ^id, lock: "FOR UPDATE") do
      fields = [
        :model,
        :trim_badging,
        :marketing_name,
        :wheel_type,
        :spoiler_type,
        :exterior_color
      ]

      additions =
        for key <- fields,
            Map.get(locked, key) in [nil, ""],
            value = Map.get(attrs, key),
            is_binary(value) and value != "",
            into: %{},
            do: {key, value}

      if additions != %{}, do: locked |> Car.changeset(additions) |> Repo.update!()
      Map.merge(car, Map.take(Map.merge(locked, additions), fields))
    else
      _ -> car
    end
  end

  def fill_csv_metadata(_claim, _run, car, _vehicle, _attrs), do: car

  def create_car(attrs) do
    %Car{settings: %CarSettings{}}
    |> Car.changeset(attrs)
    |> Repo.insert()
  end

  def create_or_update_car(%Ecto.Changeset{} = changeset) do
    with {:ok, car} <- Repo.insert_or_update(changeset) do
      {:ok, Repo.preload(car, [:settings])}
    end
  end

  def update_car(%Car{} = car, attrs, opts \\ []) do
    with {:ok, car} <- car |> Car.changeset(attrs) |> Repo.update() do
      preloads = Keyword.get(opts, :preload, [])
      {:ok, Repo.preload(car, preloads, force: true)}
    end
  end

  def recalculate_efficiencies(%GlobalSettings{} = settings) do
    for car <- list_cars() do
      {:ok, _car} = recalculate_efficiency(car, settings)
    end

    :ok
  end

  ## State

  def start_state(%Car{} = car, state, opts \\ []) when not is_nil(state) do
    now = Keyword.get(opts, :date) || DateTime.utc_now()

    case get_current_state(car) do
      %State{state: ^state} = s ->
        {:ok, s}

      %State{} = s ->
        Repo.transaction(fn ->
          with {:ok, _} <- s |> State.changeset(%{end_date: now}) |> Repo.update(),
               {:ok, new_state} <- create_state(car, %{state: state, start_date: now}) do
            new_state
          else
            {:error, reason} -> Repo.rollback(reason)
          end
        end)

      nil ->
        create_state(car, %{state: state, start_date: now})
    end
  end

  def get_current_state(%Car{id: id}) do
    State
    |> where([s], ^id == s.car_id and is_nil(s.end_date))
    |> Repo.one()
  end

  def create_current_state(%Car{id: id} = car) do
    query =
      from s in State,
        where: s.car_id == ^id,
        order_by: [desc: s.start_date],
        limit: 1

    with nil <- get_current_state(car),
         %State{} = state <- Repo.one(query),
         {:ok, _} <- state |> State.changeset(%{end_date: nil}) |> Repo.update() do
      :ok
    else
      {:error, reason} -> {:error, reason}
      _ -> :ok
    end
  end

  def complete_current_state(%Car{id: id} = car) do
    case get_current_state(car) do
      %State{start_date: date} = state ->
        query =
          from s in State,
            where: s.car_id == ^id and s.start_date > ^date,
            order_by: [asc: s.start_date],
            limit: 1

        end_date =
          case Repo.one(query) do
            %State{start_date: d} -> d
            nil -> DateTime.add(date, 1, :second)
          end

        with {:ok, _} <-
               state
               |> State.changeset(%{end_date: end_date})
               |> Repo.update() do
          :ok
        end

      nil ->
        :ok
    end
  end

  def get_earliest_state(%Car{id: id}) do
    State
    |> where(car_id: ^id)
    |> order_by(asc: :start_date)
    |> limit(1)
    |> Repo.one()
  end

  defp create_state(%Car{id: id}, attrs) do
    %State{car_id: id}
    |> State.changeset(attrs)
    |> Repo.insert()
  end

  ## Position

  def insert_position(parent, attrs), do: insert_position(parent, attrs, nil)

  @doc false
  def insert_position(%Drive{id: id, car_id: car_id}, attrs, origin)
      when origin in [nil, :poll, :stream],
      do:
        insert_position_record(
          %Position{car_id: car_id, drive_id: id, streamed: source_flag(origin)},
          attrs
        )

  def insert_position(%Car{id: id}, attrs, origin) when origin in [nil, :poll, :stream],
    do: insert_position_record(%Position{car_id: id, streamed: source_flag(origin)}, attrs)

  defp source_flag(nil), do: nil
  defp source_flag(:stream), do: true
  defp source_flag(:poll), do: false

  defp insert_position_record(position, %{gps_as_of: %DateTime{} = fix} = attrs) do
    # Serialize independent writers for the same vehicle; stale geometry must
    # never discard the speed/odometer measurement from this frame.
    Repo.transaction(fn ->
      Repo.one!(from c in Car, where: c.id == ^position.car_id, select: c.id, lock: "FOR UPDATE")

      newest = newest_fix(position.car_id, fix)

      first_seen =
        if position.drive_id do
          Repo.one(
            from p in Position, where: p.drive_id == ^position.drive_id, select: min(p.date)
          )
        end

      boundary = DateTime.truncate(first_seen || attrs.date, :second)

      stale =
        not is_nil(newest) or DateTime.compare(fix, boundary) == :lt or
          DateTime.compare(fix, attrs.date) == :gt

      values =
        if stale,
          do: Map.merge(attrs, %{latitude: nil, longitude: nil, gps_as_of: nil, elevation: nil}),
          else: attrs

      result =
        if position.drive_id && is_nil(first_seen) && same_standalone_fix?(newest, attrs) do
          # Startup wrote this very acquisition before it learned that the car was driving.
          newest |> Ecto.Changeset.change(drive_id: position.drive_id) |> Repo.update()
        else
          Repo.insert(Position.changeset(position, values))
        end

      case result do
        {:ok, row} -> row
        {:error, changeset} -> Repo.rollback(changeset)
      end
    end)
  end

  defp insert_position_record(position, attrs),
    do: Repo.insert(Position.changeset(position, attrs))

  defp newest_fix(car_id, fix) do
    Repo.one(
      from p in Position,
        where: p.car_id == ^car_id and p.gps_as_of >= ^fix and p.gps_as_of <= p.date,
        order_by: [desc: p.gps_as_of, desc: p.id],
        limit: 1
    )
  end

  defp same_standalone_fix?(%Position{drive_id: nil} = p, attrs) do
    p.date == attrs.date and p.gps_as_of == attrs.gps_as_of and
      Enum.all?([:latitude, :longitude], fn field ->
        original = Map.get(p, field)
        given = Map.get(attrs, field)

        not is_nil(original) and not is_nil(given) and
          case Decimal.cast(given) do
            {:ok, value} -> Decimal.equal?(original, value)
            :error -> false
          end
      end) and not Repo.exists?(from c in ChargingProcess, where: c.position_id == ^p.id)
  end

  defp same_standalone_fix?(_, _), do: false

  # Order by id for PK scan; geofence map center only.
  def get_last_inserted_position do
    Position
    |> where([p], not is_nil(p.latitude) and not is_nil(p.longitude))
    |> order_by(desc: :id)
    |> limit(1)
    |> Repo.one()
  end

  # A current estimate-only or SOC measurement is useful without a standardized range.
  def get_latest_position(%Car{id: id}) do
    Position
    |> where(
      [p],
      p.car_id == ^id and
        (not is_nil(p.ideal_battery_range_km) or not is_nil(p.est_battery_range_km) or
           not is_nil(p.rated_battery_range_km) or not is_nil(p.battery_level))
    )
    |> order_by(desc: :date, desc: :id)
    |> limit(1)
    |> Repo.one()
  end

  defdelegate get_positions_without_elevation(id), to: __MODULE__.Terrain, as: :missing
  defdelegate get_terrain_elevation_drives(opts \\ []), to: __MODULE__.Terrain, as: :queued

  defdelegate add_terrain_elevation(id, answers, status, opts \\ []),
    to: __MODULE__.Terrain,
    as: :apply_answers

  def in_stream_gap?(preceding), do: preceding >= 2

  def update_position(%Position{} = position, attrs) do
    position
    |> Position.changeset(attrs)
    |> Repo.update()
  end

  ## Drive

  def start_drive(car), do: start_drive(car, DateTime.utc_now())

  def start_drive(%Car{id: id}, %DateTime{} = date) do
    %Drive{car_id: id}
    |> Drive.changeset(%{start_date: date})
    |> Repo.insert()
  end

  def close_drive(%Drive{} = drive, opts \\ []) do
    result =
      Repo.transaction(fn ->
        locked = Repo.one!(from d in Drive, where: d.id == ^drive.id, lock: "FOR NO KEY UPDATE")

        case close_drive_record(locked) do
          {:ok, closed} ->
            if Ecto.get_meta(closed, :state) != :deleted, do: __MODULE__.Terrain.enqueue(closed)
            closed

          {:error, reason} ->
            Repo.rollback(reason)
        end
      end)

    with {:ok, closed} <- result do
      {:ok, TeslaMate.Repair.after_commit(closed, Keyword.get(opts, :lookup_address, true))}
    end
  end

  defp close_drive_record(%Drive{id: id} = drive) do
    drive = Repo.preload(drive, [:car])

    drive_data =
      from p in Position,
        select: %{
          count: count() |> over(:w),
          start_position_id: first_value(p.id) |> over(:w),
          end_position_id: last_value(p.id) |> over(:w),
          outside_temp_avg: avg(p.outside_temp) |> over(:w),
          inside_temp_avg: avg(p.inside_temp) |> over(:w),
          speed_max: max(p.speed) |> over(:w),
          power_max: max(p.power) |> over(:w),
          power_min: min(p.power) |> over(:w),
          start_date: first_value(p.date) |> over(:w),
          end_date: last_value(p.date) |> over(:w),
          start_km: first_value(p.odometer) |> over(:first_meter),
          end_km: first_value(p.odometer) |> over(:last_meter),
          distance:
            (first_value(p.odometer) |> over(:last_meter)) -
              (first_value(p.odometer) |> over(:first_meter)),
          duration_min:
            fragment(
              "round(extract(epoch from (? - ?)) / 60)::integer",
              last_value(p.date) |> over(:w),
              first_value(p.date) |> over(:w)
            ),
          start_ideal_range_km: type(^nil, :decimal),
          end_ideal_range_km: type(^nil, :decimal),
          start_rated_range_km: type(^nil, :decimal),
          end_rated_range_km: type(^nil, :decimal),
          ascent: 0,
          descent: 0
        },
        # Measure only between actually reported odometers on this drive. All
        # frames still count toward its elapsed time; never extrapolate distance.
        windows: [
          first_meter: [order_by: [asc: is_nil(p.odometer), asc: p.date, asc: p.id]],
          last_meter: [order_by: [asc: is_nil(p.odometer), desc: p.date, desc: p.id]],
          w: [
            order_by: [asc: p.date, asc: p.id],
            frame: fragment("RANGE BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING")
          ]
        ],
        where: p.drive_id == ^id,
        limit: 1

    non_streamed_drive_data =
      from p in Position,
        select: %{
          start_ideal_range_km: first_value(p.ideal_battery_range_km) |> over(:w),
          end_ideal_range_km: last_value(p.ideal_battery_range_km) |> over(:w),
          start_rated_range_km: first_value(p.rated_battery_range_km) |> over(:w),
          end_rated_range_km: last_value(p.rated_battery_range_km) |> over(:w)
        },
        windows: [
          w: [
            order_by: [asc: p.date, asc: p.id],
            frame: fragment("ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING")
          ]
        ],
        where: p.drive_id == ^id,
        limit: 1

    elevation_data = __MODULE__.Terrain.elevation_data(id)

    query =
      from d0 in subquery(drive_data),
        left_join: d1 in subquery(non_streamed_drive_data),
        on: true,
        join: e in subquery(elevation_data),
        on: true,
        select: %{
          d0
          | start_ideal_range_km: d1.start_ideal_range_km,
            end_ideal_range_km: d1.end_ideal_range_km,
            start_rated_range_km: d1.start_rated_range_km,
            end_rated_range_km: d1.end_rated_range_km,
            ascent: e.elevation_gains,
            descent: e.elevation_losses
        }

    case Repo.one(query) do
      %{count: count, distance: distance} = attrs
      when count >= 2 and is_number(distance) and distance >= 0.01 ->
        fixes =
          from p in Position,
            where: p.drive_id == ^id and not is_nil(p.latitude) and not is_nil(p.longitude)

        start_pos = Repo.one(from p in fixes, order_by: [asc: p.date, asc: p.id], limit: 1)
        end_pos = Repo.one(from p in fixes, order_by: [desc: p.date, desc: p.id], limit: 1)

        attrs = %{
          attrs
          | start_position_id: start_pos && start_pos.id,
            end_position_id: end_pos && end_pos.id
        }

        attrs =
          attrs
          |> put_geofence(:start_geofence_id, start_pos)
          |> put_geofence(:end_geofence_id, end_pos)

        drive
        |> Drive.changeset(attrs)
        |> Repo.update()

      _ ->
        drive
        |> Drive.changeset(%{distance: 0, duration_min: 0})
        |> Repo.delete()
    end
  end

  defp put_geofence(attrs, _key, nil), do: attrs

  defp put_geofence(attrs, key, position) do
    case Locations.find_geofence(position) do
      %GeoFence{id: id} -> Map.put(attrs, key, id)
      nil -> attrs
    end
  end

  ## ChargingProcess

  def get_charging_process!(id) do
    ChargingProcess
    |> where(id: ^id)
    |> preload([:address, :geofence, :car, :position])
    |> Repo.one!()
  end

  def update_charging_process(%ChargingProcess{} = charge, attrs) do
    charge
    |> ChargingProcess.changeset(attrs)
    |> Repo.update()
  end

  # charge_date belongs to the charge channel, independently of the position
  # timestamp. A committed row is a candidate, not proof of contemporaneous GPS.
  def start_charging_process(car, position, charge_date, opts \\ [])

  def start_charging_process(%Car{id: id}, %Position{id: pos_id}, charge_date, opts) do
    Repo.transaction(fn ->
      lock_charge_car(id)

      position =
        if is_integer(pos_id) do
          Repo.one(
            from p in Position, where: p.id == ^pos_id and p.car_id == ^id, lock: "FOR SHARE"
          )
        end

      accepted = if timely_charge_fix?(position, charge_date), do: position
      save_charge!(id, charge_date, accepted)
    end)
    |> locate_charge(opts)
  end

  def start_charging_process(%Car{id: id} = car, attrs, charge_date, opts)
      when is_map(attrs) and not is_struct(attrs) do
    Repo.transaction(fn ->
      lock_charge_car(id)

      previous =
        if is_integer(id) and match?(%DateTime{}, attrs[:gps_as_of]),
          do: newest_fix(id, attrs.gps_as_of)

      accepted =
        if timely_charge_fix?(attrs, charge_date) do
          case previous do
            nil -> insert_charge_position!(car, attrs, opts)
            previous -> if same_standalone_fix?(previous, attrs), do: previous
          end
        end

      # A drive-to-charge handoff uses the stored-row clause above. For a new
      # poll whose fix is ineligible retain its other readings once, unlinked.
      if is_nil(accepted) and measured_position?(attrs) and
           not stored_observation?(previous, attrs) do
        insert_charge_position!(
          car,
          Map.merge(attrs, %{latitude: nil, longitude: nil, elevation: nil, gps_as_of: nil}),
          opts
        )
      end

      save_charge!(id, charge_date, accepted)
    end)
    |> locate_charge(opts)
  end

  defp lock_charge_car(id) when is_integer(id),
    do: Repo.one!(from c in Car, where: c.id == ^id, select: c.id, lock: "FOR UPDATE")

  defp lock_charge_car(nil), do: :ok

  # An immediately preceding standalone or drive write may already hold
  # this exact acquisition even if it is ineligible as a charge endpoint.
  defp stored_observation?(%Position{} = pos, attrs) do
    Enum.all?(attrs, fn {key, value} ->
      case Map.fetch(pos, key) do
        {:ok, %Decimal{} = old} when not is_nil(value) ->
          case Decimal.cast(value) do
            {:ok, new} -> Decimal.equal?(old, new)
            :error -> false
          end

        {:ok, old} ->
          old == value

        :error ->
          false
      end
    end)
  end

  defp stored_observation?(_, _), do: false

  defp measured_position?(attrs) do
    not is_nil(Map.get(attrs, :date)) and
      Enum.any?(
        Map.drop(attrs, [:date, :latitude, :longitude, :elevation, :gps_as_of, :streamed]),
        fn {_k, v} -> not is_nil(v) end
      )
  end

  defp insert_charge_position!(car, attrs, opts) do
    case insert_position(car, attrs, Keyword.get(opts, :position_origin)) do
      {:ok, pos} -> pos
      {:error, reason} -> Repo.rollback(reason)
    end
  end

  defp timely_charge_fix?(
         %{date: %DateTime{} = at, gps_as_of: %DateTime{} = fix, latitude: lat, longitude: lng},
         %DateTime{} = charged
       )
       when not is_nil(lat) and not is_nil(lng) do
    not DateTime.after?(fix, at) and not DateTime.after?(at, charged) and
      DateTime.compare(DateTime.truncate(fix, :second), DateTime.truncate(charged, :second)) ==
        :eq
  end

  defp timely_charge_fix?(_, _), do: false

  defp locate_charge({:ok, charge}, opts),
    do: {:ok, TeslaMate.Repair.after_commit(charge, Keyword.get(opts, :lookup_address, true))}

  defp locate_charge(error, _opts), do: error

  defp save_charge!(id, charge_date, position) do
    geofence_id =
      if position do
        with %GeoFence{id: found} <- Locations.find_geofence(position), do: found
      end

    case %ChargingProcess{
           car_id: id,
           position_id: position && position.id,
           geofence_id: geofence_id
         }
         |> ChargingProcess.changeset(%{start_date: charge_date})
         |> Repo.insert() do
      {:ok, charge} -> Repo.preload(charge, [:position, :address, :geofence])
      {:error, reason} -> Repo.rollback(reason)
    end
  end

  def insert_charge(%ChargingProcess{id: id}, attrs) do
    %Charge{charging_process_id: id}
    |> Charge.changeset(attrs)
    |> Repo.insert()
  end

  def complete_charging_process(%ChargingProcess{id: id}) do
    Repo.transaction(fn ->
      # A driver may enter an invoice while recording is still open.
      charge = Repo.one!(from c in ChargingProcess, where: c.id == ^id, lock: "FOR UPDATE")

      case finalize_charge(charge) do
        {:ok, updated} -> updated
        {:error, reason} -> Repo.rollback(reason)
      end
    end)
  end

  defp finalize_charge(charging_process) do
    charging_process = Repo.preload(charging_process, [{:car, :settings}, :geofence])
    settings = Settings.get_global_settings!()

    type =
      from(c in Charge,
        select: %{
          fast_charger_type: fragment("mode() WITHIN GROUP (ORDER BY ?)", c.fast_charger_type)
        },
        where: c.charging_process_id == ^charging_process.id and c.charger_power > 0
      )

    stats =
      from(c in Charge,
        join: t in subquery(type),
        on: true,
        select: %{
          start_date: first_value(c.date) |> over(:w),
          end_date: last_value(c.date) |> over(:w),
          start_ideal_range_km: first_value(c.ideal_battery_range_km) |> over(:w),
          end_ideal_range_km: last_value(c.ideal_battery_range_km) |> over(:w),
          start_rated_range_km: first_value(c.rated_battery_range_km) |> over(:w),
          end_rated_range_km: last_value(c.rated_battery_range_km) |> over(:w),
          start_battery_level: first_value(c.battery_level) |> over(:w),
          end_battery_level: last_value(c.battery_level) |> over(:w),
          outside_temp_avg: avg(c.outside_temp) |> over(:w),
          charge_energy_added:
            fragment(
              "CASE WHEN ? = 0 THEN ? ELSE ? END",
              last_value(c.charge_energy_added) |> over(:w),
              max(c.charge_energy_added) |> over(:w),
              last_value(c.charge_energy_added) |> over(:w)
            ) -
              (first_value(c.charge_energy_added) |> over(:w)),
          duration_min:
            duration_min(last_value(c.date) |> over(:w), first_value(c.date) |> over(:w)),
          fast_charger_type: t.fast_charger_type
        },
        windows: [
          w: [
            order_by: [asc: c.date, asc: c.id],
            frame: fragment("RANGE BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING")
          ]
        ],
        where: [charging_process_id: ^charging_process.id],
        limit: 1
      )
      |> Repo.one() || %{end_date: DateTime.utc_now(), charge_energy_added: nil}

    charge_energy_used = calculate_energy_used(charging_process)

    attrs =
      stats
      |> Map.put(:charge_energy_used, charge_energy_used)
      |> Map.update(:charge_energy_added, nil, fn kwh ->
        cond do
          kwh == nil or Decimal.negative?(kwh) -> nil
          true -> kwh
        end
      end)
      |> put_cost(charging_process)

    with {:ok, cproc} <- charging_process |> ChargingProcess.changeset(attrs) |> Repo.update(),
         {:ok, _car} <- recalculate_efficiency(charging_process.car, settings) do
      {:ok, cproc}
    end
  end

  def update_energy_used(%ChargingProcess{} = charging_process) do
    charging_process
    |> ChargingProcess.changeset(%{charge_energy_used: calculate_energy_used(charging_process)})
    |> Repo.update()
  end

  defp calculate_energy_used(%ChargingProcess{id: id} = charging_process) do
    # each row uses the phase count determined for its reported charger_phases
    # value (see determine_phases/1)
    {reported, phases} =
      charging_process
      |> determine_phases()
      |> Enum.map(fn {r, p} -> {r, p && p * 1.0} end)
      |> Enum.unzip()

    query =
      from c in Charge,
        select: %{
          energy_used:
            c_if is_nil(c.charger_phases) do
              c.charger_power
            else
              coalesce(
                fragment(
                  "(?::float8[])[array_position(?::int[], ?)]",
                  ^phases,
                  ^reported,
                  c.charger_phases
                ) * c.charger_actual_current * c.charger_voltage / 1000.0,
                c.charger_power
              )
            end *
              fragment(
                "EXTRACT(epoch FROM (?))",
                c.date - (lag(c.date) |> over(order_by: [asc: c.date, asc: c.id]))
              ) / 3600
        },
        where: c.charging_process_id == ^id

    Repo.one(
      from e in subquery(query),
        select: sum(e.energy_used) |> type(:decimal),
        where: e.energy_used >= 0
    )
  end

  # Returns the phase count to use for each reported charger_phases value.
  # Processes that never switch keep the original detection; only a charger
  # that switches between phase counts (e.g. single and three phases following
  # solar surplus) is detected per reported value.
  defp determine_phases(%ChargingProcess{id: id, car_id: car_id}) do
    reported_values =
      from(c in Charge,
        select: c.charger_phases,
        distinct: true,
        where: c.charging_process_id == ^id and not is_nil(c.charger_phases)
      )
      |> Repo.all()

    stats =
      from(c in Charge,
        select: {
          avg(
            c.charger_power * 1000.0 /
              nullif(type(c.charger_actual_current, :integer) * c.charger_voltage, 0)
          )
          |> type(:float),
          avg(c.charger_phases) |> type(:integer),
          avg(c.charger_voltage) |> type(:float),
          count()
        },
        where: c.charging_process_id == ^id
      )

    # Rule: with at most one distinct reported value, detect over all rows as
    # before. With two or more, detect per reported value: each group needs
    # more than 15 rows of its own, and rows without charger_phases use
    # charger_power. Within a group, the averaged reported value is the key.
    if length(reported_values) > 1 do
      stats
      |> where([c], not is_nil(c.charger_phases))
      |> group_by([c], c.charger_phases)
      |> Repo.all()
      |> Enum.map(fn {_p, reported, _v, _n} = group ->
        {reported, phases_for_group(group, car_id)}
      end)
    else
      phases =
        stats
        |> group_by([c], c.charging_process_id)
        |> Repo.one()
        |> phases_for_group(car_id)

      Enum.map(reported_values, &{&1, phases})
    end
  end

  defp phases_for_group(stats, car_id) do
    case stats do
      {p, r, v, n} when not is_nil(p) and p > 0 and n > 15 ->
        cond do
          r == round(p) ->
            r

          r == 3 and abs(p / :math.sqrt(r) - 1) <= 0.1 ->
            Logger.info("Voltage correction: #{round(v)}V -> #{round(v / :math.sqrt(r))}V",
              car_id: car_id
            )

            :math.sqrt(r)

          round(p) > 0 and abs(round(p) - p) <= 0.3 ->
            Logger.info("Phase correction: #{r} -> #{round(p)}", car_id: car_id)
            round(p)

          true ->
            nil
        end

      _ ->
        nil
    end
  end

  # Finalizing a recording must never replace a booked total, including zero.
  defp put_cost(stats, %ChargingProcess{cost: %Decimal{} = booked}),
    do: Map.put(stats, :cost, booked)

  defp put_cost(stats, %ChargingProcess{} = cp) do
    cost =
      case {stats, cp} do
        {%{fast_charger_type: "Tesla" <> _},
         %{car: %Car{settings: %CarSettings{free_supercharging: true}}}} ->
          0.0

        {_, %{geofence: %GeoFence{cost_per_unit: nil, session_fee: fee}}} ->
          fee

        {_, %{geofence: %GeoFence{cost_per_unit: %Decimal{coef: 0}, session_fee: fee}}} ->
          fee || 0

        {_, %{geofence: %GeoFence{billing_type: kind, cost_per_unit: rate, session_fee: fee}}}
        when kind in [:per_kwh, :per_minute] ->
          quantity =
            case {kind, stats[:charge_energy_used]} do
              {:per_kwh, %Decimal{coef: n, sign: 1} = kwh} when is_integer(n) ->
                # Match the two decimal places stored and shown by the cost editor.
                Decimal.round(kwh, 2, :half_up)

              {:per_kwh, kwh} ->
                kwh

              {:per_minute, _} ->
                stats[:duration_min]
            end

          with %Decimal{} = total <- ChargingProcess.rate_total(rate, quantity),
               do: Decimal.add(total, fee || 0)

        _ ->
          nil
      end

    Map.put(stats, :cost, cost)
  end

  defp recalculate_efficiency(car, settings, opts \\ [{5, 8}, {4, 5}, {3, 3}, {2, 2}])
  defp recalculate_efficiency(car, _settings, []), do: {:ok, car}

  defp recalculate_efficiency(%Car{id: id} = car, settings, [{precision, threshold} | opts]) do
    {start_range, end_range} =
      case settings do
        %GlobalSettings{preferred_range: :ideal} ->
          {:start_ideal_range_km, :end_ideal_range_km}

        %GlobalSettings{preferred_range: :rated} ->
          {:start_rated_range_km, :end_rated_range_km}
      end

    query =
      from c in ChargingProcess,
        select: {
          round(
            c.charge_energy_added / nullif(field(c, ^end_range) - field(c, ^start_range), 0),
            ^precision
          ),
          count()
        },
        where:
          c.car_id == ^id and c.duration_min > 10 and c.end_battery_level <= 95 and
            not is_nil(field(c, ^end_range)) and not is_nil(field(c, ^start_range)) and
            c.charge_energy_added > 0.0,
        group_by: 1,
        order_by: [desc: 2],
        limit: 1

    case Repo.one(query) do
      {factor, n} when n >= threshold and not is_nil(factor) and factor > 0 ->
        Logger.info("Derived efficiency factor: #{factor * 1000} Wh/km (#{n}x confirmed)",
          car_id: id
        )

        car
        |> Car.changeset(%{efficiency: factor})
        |> Repo.update()

      _ ->
        recalculate_efficiency(car, settings, opts)
    end
  end

  ## Update

  def start_update(%Car{id: id}, opts \\ []) do
    start_date = Keyword.get(opts, :date) || DateTime.utc_now()

    %Update{car_id: id}
    |> Update.changeset(%{start_date: start_date})
    |> Repo.insert()
  end

  def cancel_update(%Update{} = update) do
    Repo.delete(update)
  end

  def finish_update(%Update{} = update, version, opts \\ []) do
    end_date = Keyword.get(opts, :date) || DateTime.utc_now()

    update
    |> Update.changeset(%{end_date: end_date, version: version})
    |> Repo.update()
  end

  def csv_history_in_window?(%Car{id: id}, lo, hi) do
    Repo.exists?(from p in Position, where: p.car_id == ^id and p.date >= ^lo and p.date <= ^hi) or
      Repo.exists?(
        from c in Charge,
          join: s in ChargingProcess,
          on: s.id == c.charging_process_id,
          where: s.car_id == ^id and c.date >= ^lo and c.date <= ^hi
      ) or
      Enum.any?([Drive, ChargingProcess, Update], fn schema ->
        Repo.exists?(
          from s in schema,
            where:
              s.car_id == ^id and s.start_date <= ^hi and
                (is_nil(s.end_date) or s.end_date >= ^lo)
        )
      end) or
      Repo.exists?(
        from s in State, where: s.car_id == ^id and s.start_date >= ^lo and s.start_date <= ^hi
      )
  end

  def get_latest_update_at(%Car{id: id}, %DateTime{} = date) do
    from(u in Update,
      where: u.car_id == ^id and u.start_date <= ^date,
      order_by: [desc: u.start_date, desc: u.id],
      limit: 1
    )
    |> Repo.one()
  end

  def get_latest_update(%Car{id: id}) do
    from(u in Update, where: [car_id: ^id], order_by: [desc: :start_date], limit: 1)
    |> Repo.one()
  end

  def insert_missed_update(%Car{id: id}, version, opts \\ []) do
    date = Keyword.get(opts, :date) || DateTime.utc_now()

    %Update{car_id: id}
    |> Update.changeset(%{start_date: date, end_date: date, version: version})
    |> Repo.insert()
  end
end
