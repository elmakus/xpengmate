defmodule TeslaMate.Characterization.Timers do
  @moduledoc """
  The timers of the vehicle's state machine: which ones are pending, read from
  one `:sys.get_status/1` snapshot, and the one of the next poll, which a replay
  can let elapse.
  """

  alias TeslaMate.Vehicles.Vehicle

  @doc "The state, the data and the pending timers as `{type, event}`."
  def snapshot(vehicle) do
    {:status, _pid, _module, [_pdict, _sys, _parent, _dbg, misc]} = :sys.get_status(vehicle)
    entries = misc |> Keyword.get_values(:data) |> List.flatten()

    {state, data} = entry!(entries, ~c"State", "state")
    {_count, timers} = entry!(entries, ~c"Time-outs", "timeouts")
    {state, data, timers}
  end

  defp entry!(entries, key, name) do
    case List.keyfind(entries, key, 0) do
      {^key, value} -> value
      nil -> raise "sys.get_status did not report the state machine's #{name}"
    end
  end

  @doc """
  Lets the timer of the next poll elapse that `Clock.hold_timers/0` holds. Nobody
  but the state machine can end its timer, so the vehicle handles the event here
  that the timer would send, in its own process and with the state and data it
  has now. The timer stays pending until the vehicle replaces it, which it does
  with the answer to the poll.
  """
  def elapse_fetch(vehicle) do
    :sys.replace_state(vehicle, fn {state, data} ->
      {:keep_state, data, {:next_event, :internal, event}} =
        Vehicle.handle_event(:state_timeout, :fetch, state, data)

      :keep_state_and_data = Vehicle.handle_event(:internal, event, state, data)
      {state, data}
    end)

    :ok
  end
end
