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
        (is_nil(d.start_address_id) and not is_nil(sp.latitude) and not is_nil(sp.longitude)) or
          (is_nil(d.end_address_id) and not is_nil(ep.latitude) and not is_nil(ep.longitude)),
      order_by: [desc: :id],
      preload: [start_position: sp, end_position: ep],
      limit: ^limit
    )
    |> Repo.all()
    |> repair()

    from(c in ChargingProcess,
      join: p in assoc(c, :position),
      select: [:id, :car_id, :start_date, {:position, [:id, :latitude, :longitude]}],
      where: is_nil(c.address_id) and not is_nil(p.latitude) and not is_nil(p.longitude),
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

  # Private

  defp repair(records) do
    Enum.each(records, fn
      %Drive{} = drive ->
        if is_nil(drive.start_address_id),
          do:
            fill_address(
              Drive,
              drive.id,
              :start_address_id,
              :start_position_id,
              drive.start_position
            )

        if is_nil(drive.end_address_id),
          do: fill_address(Drive, drive.id, :end_address_id, :end_position_id, drive.end_position)

      %ChargingProcess{} = charge ->
        fill_address(ChargingProcess, charge.id, :address_id, :position_id, charge.position)
    end)
  end

  defp fill_address(
         module,
         id,
         attr,
         pos_attr,
         %Position{id: pid, latitude: lat, longitude: lon} = p
       )
       when not is_nil(lat) and not is_nil(lon) do
    if address_id = get_address_id(p) do
      from(r in module,
        where: r.id == ^id and field(r, ^pos_attr) == ^pid and is_nil(field(r, ^attr))
      )
      |> Repo.update_all(set: [{attr, address_id}])
    end
  end

  defp fill_address(_, _, _, _, _), do: :ok

  defp get_address_id(%Position{} = position) do
    case :fuse.ask(:addr_fuse, :sync) do
      :ok ->
        Process.sleep(1500)

        case Locations.find_address(position) do
          {:error, {:geocoding_failed, reason}} ->
            Logger.warning("Geocoding failed: #{reason}")
            nil

          {:error, reason} ->
            :fuse.melt(:addr_fuse)
            Logger.warning("Address not found: #{inspect(reason)}")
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
