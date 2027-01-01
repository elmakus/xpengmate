defmodule TeslaMateWeb.ChargeLive.Cost do
  use TeslaMateWeb, :live_view

  import TeslaMateWeb.MapComponents

  alias TeslaMate.Locations.{GeoFence, Address}
  alias TeslaMate.Log.ChargingProcess
  alias TeslaMate.Log
  alias TeslaMateWeb.CarTitle

  use Gettext, backend: TeslaMateWeb.Gettext

  on_mount {TeslaMateWeb.InitAssigns, :locale}

  @impl true
  def mount(%{"id" => id}, _session, socket) do
    charging_process = Log.get_charging_process!(id)

    socket =
      socket
      |> assign(notification: nil, page_title: gettext("Charge Cost"))
      |> assign_charging_process(charging_process)

    {:ok, socket}
  end

  @impl true
  def handle_params(_params, uri, socket) do
    referrer =
      case {get_connect_params(socket)["referrer"], uri} do
        {uri, uri} -> nil
        {"", _uri} -> nil
        {referrer, _} when is_binary(referrer) -> referrer
        _ -> nil
      end

    {:noreply, assign(socket, redirect_to: referrer || Routes.car_path(socket, :index))}
  end

  @impl true
  def handle_event("save", %{"charging_process" => params}, socket) do
    c = Log.get_charging_process!(socket.assigns.charging_process.id)

    result =
      with {:ok, cost} <- submitted_total(params, c) do
        Log.update_charging_process(c, %{cost: cost})
      end

    case result do
      {:error, :no_quantity} ->
        changeset =
          c
          |> ChargingProcess.changeset(%{})
          |> Ecto.Changeset.add_error(
            :cost,
            gettext(
              "A recorded quantity is required for this rate. Use Total to enter an invoice amount."
            )
          )

        {:noreply, assign(socket, changeset: %{changeset | action: :update})}

      {:ok, charging_process} ->
        notification = create_notification(:success, gettext("Saved!"))

        socket =
          socket
          |> assign(notification: notification)
          |> assign_charging_process(charging_process)

        {:noreply, socket}

      {:error, %Ecto.Changeset{} = changeset} ->
        {:noreply, assign(socket, changeset: changeset)}
    end
  end

  @impl true
  def handle_info({:remove_notification, id}, %{assigns: %{notification: %{id: id}}} = socket) do
    socket =
      socket
      |> assign(notification: nil)
      |> assign_charging_process(socket.assigns.charging_process, nil)

    {:noreply, socket}
  end

  def handle_info({:remove_notification, _id}, socket) do
    {:noreply, socket}
  end

  # Private

  defp submitted_total(%{"mode" => mode, "cost" => cost}, cp)
       when mode in ["per_kwh", "per_minute"] do
    quantity = if mode == "per_kwh", do: cp.charge_energy_used, else: cp.duration_min

    with true <- is_binary(cost),
         {%Decimal{coef: n} = rate, ""} when is_integer(n) <- Decimal.parse(cost),
         %Decimal{} = total <- ChargingProcess.rate_total(rate, quantity) do
      {:ok, total}
    else
      _ -> {:error, :no_quantity}
    end
  end

  defp submitted_total(%{"mode" => mode}, _) when mode != "total", do: {:error, :no_quantity}
  defp submitted_total(%{"cost" => total}, _), do: {:ok, total}
  defp submitted_total(_, _), do: {:error, :no_quantity}

  defp assign_charging_process(socket, %ChargingProcess{} = c, mode \\ "total") do
    assign(socket, charging_process: c, changeset: ChargingProcess.changeset(c, %{mode: mode}))
  end

  defp create_notification(key, msg) do
    id = make_ref()
    Process.send_after(self(), {:remove_notification, id}, 2500)
    %{id: id, message: msg, key: key}
  end
end
