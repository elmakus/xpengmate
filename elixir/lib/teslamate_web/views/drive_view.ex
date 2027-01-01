defmodule TeslaMateWeb.DriveView do
  use TeslaMateWeb, :view

  def track_segments(positions) do
    positions
    |> Enum.chunk_by(&located?/1)
    |> Enum.filter(fn [first | _] -> located?(first) end)
  end

  defp located?(p), do: not is_nil(p.latitude) and not is_nil(p.longitude)
end
