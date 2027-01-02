defmodule TeslaMate.Characterization.Clock do
  @moduledoc """
  The replay's clock: scenario time instead of wall-clock time.

  Real in distance, scaled in interval — `diff_seconds/2` measures real
  seconds of scenario time (three idle minutes are three minutes of payload
  time), `fetch_timeout/2` collapses intervals to milliseconds like
  `Vehicle.Clock.Scaled` so polls stay fast. `utc_now/0` strictly
  increases with every API serve — at least one millisecond, or the
  payload's own time when that lies further ahead — advanced at the serve
  boundary before the vehicle processes the payload; an explicit
  `{"clock": <epoch ms>}` event sets it forward. The interval as the vehicle
  asked for it is kept until the poll that follows (`take_interval/0`), so that
  a golden tells seconds from minutes. One replay runs at a time, so one ETS
  table holds it.

  The collapsed intervals run on wall-clock time, and so does an answer of the
  API mock. Which of the two comes first is up to the scenario, not to the load
  of the machine: a timer set while the timers are held (`hold_timers/0`) does
  not elapse, but it is pending, as in production. An interval of zero is no
  waiting time and elapses at once.
  """

  @behaviour TeslaMate.Vehicles.Vehicle.Clock

  @table :characterization_clock
  # Longer than any replay. With :infinity, no timer would be pending.
  @held :timer.hours(1)
  # Scenarios without any payload timestamp (asleep/offline only) start here.
  @epoch 1_704_067_200_000

  def epoch, do: @epoch

  @doc "Starts a replay's clock."
  def reset(initial_ms) when is_integer(initial_ms) do
    if :ets.whereis(@table) == :undefined do
      :ets.new(@table, [:named_table, :public, :set, read_concurrency: true])
    end

    :ets.insert(@table,
      now: initial_ms,
      interval: nil,
      interval_end: initial_ms,
      timers_held?: false
    )

    :ok
  end

  @doc """
  The interval set last and the replay time at which it was set, such as
  `{{10, :minutes}, 1704067210000}`, or nil if none was set since the last call.
  """
  def take_interval do
    [{:interval, interval}] = :ets.lookup(@table, :interval)
    :ets.insert(@table, {:interval, nil})
    interval
  end

  @doc "Sets the interval that leads to the next poll."
  def put_interval({{_n, _unit}, _set_at} = interval) do
    :ets.insert(@table, {:interval, interval})
    :ok
  end

  @doc "Takes the interval that led to the poll that starts now: it is over."
  def start_poll do
    interval = take_interval()

    with {{n, :minutes}, set_at} <- interval do
      :ets.insert(@table, {:interval_end, set_at + :timer.minutes(n)})
    end

    interval
  end

  @doc """
  The end of the last interval of minutes that led to a poll if `ms`, the next
  time of the scenario, lies before it, otherwise nil. A time the replay has
  already reached is no next one, but that of stale data.
  """
  def interval_end_after(ms) do
    [{:interval_end, interval_end}] = :ets.lookup(@table, :interval_end)
    if ms > now_ms() and ms < interval_end, do: interval_end
  end

  @doc "From now on, a timer the vehicle sets does not elapse."
  def hold_timers do
    :ets.insert(@table, {:timers_held?, true})
    :ok
  end

  @doc """
  From now on, a timer the vehicle sets elapses. One set while the timers were
  held stays as it is, until the vehicle replaces it.
  """
  def release_timers do
    :ets.insert(@table, {:timers_held?, false})
    :ok
  end

  def timers_held? do
    [{:timers_held?, held?}] = :ets.lookup(@table, :timers_held?)
    held?
  end

  @doc "Advances to a payload time; older payloads never move the clock back."
  def advance(ms) when is_integer(ms) do
    :ets.insert(@table, {:now, max(now_ms(), ms)})
    :ok
  end

  @doc """
  Every API serve is a new instant: the clock strictly increases by at least
  one millisecond per serve, and jumps to the payload's time when that lies
  further ahead. A serve without a payload time (asleep, offline, errors)
  still ticks — in production time always passes between two fetches, and
  a state row that starts and ends at the same instant would swallow a
  `since` transition.
  """
  def serve(payload_ms) when is_integer(payload_ms) or is_nil(payload_ms) do
    :ets.insert(@table, {:now, max(now_ms() + 1, payload_ms || 0)})
    :ok
  end

  @doc "Sets the clock from an explicit clock event; a backward step raises."
  def set!(ms) when is_integer(ms) do
    now = now_ms()

    if ms < now do
      raise "clock event #{ms} lies before the replay's current time #{now} — " <>
              "the clock only moves forward"
    end

    :ets.insert(@table, {:now, ms})
    :ok
  end

  def now_ms do
    [{:now, ms}] = :ets.lookup(@table, :now)
    ms
  end

  @impl true
  def utc_now, do: DateTime.from_unix!(now_ms(), :millisecond)

  @impl true
  def diff_seconds(a, b), do: DateTime.diff(a, b, :second)

  @impl true
  def fetch_timeout(n, unit) do
    :ok = put_interval({{n, unit}, now_ms()})
    if n > 0 and timers_held?(), do: @held, else: round(n)
  end
end
