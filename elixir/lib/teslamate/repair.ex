defmodule TeslaMate.Repair do
  use GenServer

  require Logger
  import Ecto.Query

  alias TeslaMate.Log.{Drive, Position, ChargingProcess}
  alias TeslaMate.Locations.Address
  alias TeslaMate.{Repo, Locations}

  defmodule State do
    defstruct [:limit]
  end

  # API

  def start_link(opts) do
    GenServer.start_link(__MODULE__, opts, name: __MODULE__)
  end

  def trigger_run do
    GenServer.cast(__MODULE__, :repair)
  end

  @impl true
  def init(opts) do
    {:ok, _ref} =
      opts
      |> Keyword.get_lazy(:interval, fn -> :timer.hours(1) end)
      |> :timer.send_interval(self(), :repair)

    :ok = trigger_run()

    {:ok, %State{limit: Keyword.get(opts, :limit, 5000)}}
  end

  ## Repair

  @impl true
  def handle_cast(:repair, %State{limit: limit} = state) do
    if Locations.external_geocoding?(), do: repair_missing(limit)
    {:noreply, state}
  end

  # An endpoint must have a source acquisition inside this session. Whole-second
  # clocks from the vehicle can precede the first row by a fraction of a second.
  defmacrop in_session(position, session) do
    quote do
      not is_nil(unquote(position).gps_as_of) and
        unquote(position).gps_as_of <= unquote(position).date and
        unquote(position).gps_as_of >=
          fragment("date_trunc('second', ?)", unquote(session).start_date) and
        (is_nil(unquote(session).end_date) or unquote(position).date <= unquote(session).end_date) and
        unquote(position).car_id == unquote(session).car_id
    end
  end

  defp repair_missing(limit) do
    from(d in Drive,
      left_join: sp in assoc(d, :start_position),
      left_join: ep in assoc(d, :end_position),
      select: [
        :id,
        :car_id,
        :start_date,
        :start_address_id,
        :end_address_id,
        {:start_position, [:id, :latitude, :longitude]},
        {:end_position, [:id, :latitude, :longitude]}
      ],
      where:
        (is_nil(d.start_address_id) and not is_nil(sp.latitude) and not is_nil(sp.longitude) and
           in_session(sp, d)) or
          (is_nil(d.end_address_id) and not is_nil(ep.latitude) and not is_nil(ep.longitude) and
             in_session(ep, d)),
      order_by: [desc: :id],
      preload: [start_position: sp, end_position: ep],
      limit: ^limit
    )
    |> Repo.all()
    |> repair()

    from(c in ChargingProcess,
      join: p in assoc(c, :position),
      select: [:id, :car_id, :start_date, {:position, [:id, :latitude, :longitude]}],
      where:
        is_nil(c.address_id) and not is_nil(p.latitude) and not is_nil(p.longitude) and
          in_session(p, c),
      order_by: [desc: :id],
      preload: [position: p],
      limit: ^limit
    )
    |> Repo.all()
    |> repair()
  end

  @impl true
  def handle_info(:repair, state) do
    :ok = trigger_run()
    {:noreply, state}
  end

  def handle_info(msg, state) do
    Logger.warning("Unexpected message: #{inspect(msg, pretty: true)}")
    {:noreply, state}
  end

  # Called after the outer observation transaction. A nested caller must
  # defer to its caller; the normal opt-in repair pass remains a fallback.
  def after_commit(record, lookup?) do
    if lookup? and Locations.external_geocoding?() and not Repo.in_transaction?() and
         record.__meta__.state == :loaded do
      module = record.__struct__

      case Repo.get(module, record.id) do
        nil ->
          record

        current ->
          associations =
            if module == Drive, do: [:start_position, :end_position], else: [:position]

          repair([Repo.preload(current, associations)])

          case Repo.get(module, record.id) do
            nil ->
              record

            refreshed when module == ChargingProcess ->
              Repo.preload(refreshed, [:address, :geofence, :position])

            refreshed ->
              Repo.preload(refreshed, [:start_position, :end_position])
          end
      end
    else
      record
    end
  end

  # Private

  defp repair(records) do
    Enum.each(records, fn
      %Drive{} = drive ->
        if is_nil(drive.start_address_id),
          do:
            fill_address(
              Drive,
              drive.id,
              drive.car_id,
              :start_address_id,
              :start_position_id,
              drive.start_position
            )

        if is_nil(drive.end_address_id),
          do:
            fill_address(
              Drive,
              drive.id,
              drive.car_id,
              :end_address_id,
              :end_position_id,
              drive.end_position
            )

      %ChargingProcess{} = charge ->
        fill_address(
          ChargingProcess,
          charge.id,
          charge.car_id,
          :address_id,
          :position_id,
          charge.position
        )
    end)
  end

  defp fill_address(
         module,
         id,
         car_id,
         attr,
         pos_attr,
         %Position{id: pid, latitude: lat, longitude: lon} = p
       )
       when not is_nil(lat) and not is_nil(lon) do
    # Recheck the identity before lookup and in the conditional write. The
    # lookup itself holds neither a transaction nor a DB connection.
    eligible =
      from r in module,
        join: actual in Position,
        on: field(r, ^pos_attr) == actual.id,
        where:
          r.id == ^id and is_nil(field(r, ^attr)) and
            r.car_id == ^car_id and actual.car_id == ^car_id and actual.id == ^pid and
            actual.latitude == ^lat and actual.longitude == ^lon and in_session(actual, r)

    with true <- Repo.exists?(eligible), id when is_integer(id) <- get_address_id(p) do
      Repo.update_all(eligible, set: [{attr, id}])
    end
  end

  defp fill_address(_, _, _, _, _, _), do: :ok

  defp get_address_id(%Position{} = position) do
    case :fuse.ask(:addr_fuse, :sync) do
      :ok ->
        case Locations.find_address(position) do
          {:error, :no_osm_identity} ->
            nil

          {:error, {:geocoding_failed, _reason}} ->
            Logger.warning("Geocoding failed")
            nil

          {:error, _reason} ->
            :fuse.melt(:addr_fuse)
            Logger.warning("Address lookup unavailable")
            nil

          {:ok, %Address{display_name: _name, id: id}} ->
            id
        end

      :blown ->
        nil

      {:error, :not_found} ->
        Logger.debug("Installing circuit-breaker :addr_fuse ...")

        :fuse.install(
          :addr_fuse,
          {{:standard, 5, :timer.minutes(3)}, {:reset, :timer.minutes(15)}}
        )

        get_address_id(position)
    end
  end
end
