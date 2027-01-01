defmodule TeslaMate.Settings.CarSettings do
  use Ecto.Schema
  import Ecto.Changeset

  alias TeslaMate.Log.Car

  schema "car_settings" do
    field :suspend_min, :integer, default: 21
    field :suspend_after_idle_min, :integer, default: 15
    field :req_not_unlocked, :boolean, default: false
    field :free_supercharging, :boolean, default: false
    field :use_streaming_api, :boolean, default: true
    field :enabled, :boolean, default: true
    field :lfp_battery, :boolean, default: false
    field :usable_kwh_new, :decimal

    has_one :car, Car, foreign_key: :settings_id
  end

  @all_fields [
    :suspend_min,
    :suspend_after_idle_min,
    :req_not_unlocked,
    :free_supercharging,
    :use_streaming_api,
    :enabled,
    :lfp_battery
  ]

  @doc false
  def changeset(settings, attrs) do
    key = if Map.has_key?(attrs, :usable_kwh_new), do: :usable_kwh_new, else: "usable_kwh_new"

    attrs =
      if Map.has_key?(attrs, key), do: Map.update!(attrs, key, &capacity_input/1), else: attrs

    settings
    |> cast(attrs, @all_fields ++ [:usable_kwh_new])
    |> validate_required(@all_fields)
    |> update_change(:usable_kwh_new, fn
      nil -> nil
      value -> Decimal.round(value, 2, :half_up)
    end)
    |> validate_number(:usable_kwh_new, greater_than: 0, less_than: 1000)
    |> check_constraint(:usable_kwh_new, name: :positive_usable_kwh_new)
  end

  # Bound the original value before rounding: 1e1000000 must not allocate
  # a million digits. A comma is accepted only as one decimal separator.
  defp capacity_input(nil), do: nil
  defp capacity_input(""), do: nil

  defp capacity_input(s) when is_binary(s) and byte_size(s) <= 64 do
    case Decimal.parse(String.replace(s, ",", ".")) do
      {d, ""} -> capacity_input(d)
      _ -> :invalid
    end
  end

  defp capacity_input(%Decimal{coef: c, exp: e} = d) when is_integer(c) and e in -64..64, do: d
  defp capacity_input(n) when is_integer(n) and n in -100_000..100_000, do: n
  defp capacity_input(n) when is_float(n), do: capacity_input(Decimal.from_float(n))
  defp capacity_input(_), do: :invalid
end
