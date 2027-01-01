defmodule TeslaMate.Locations.Geocoder do
  alias TeslaMate.Locations.Address

  @default_host "https://nominatim.openstreetmap.org"

  @doc """
  The Nominatim server addresses are looked up on: `NOMINATIM_API_HOST`, or the public
  server of OpenStreetMap when it is unset or empty.

  Raises an `ArgumentError` naming the variable when the value is not an `http` or
  `https` URL with a host, so a wrong value stops TeslaMate with a readable message.
  """
  def host do
    case System.get_env("NOMINATIM_API_HOST", "") |> String.trim() do
      "" -> @default_host
      value -> validate_host!(value)
    end
  end

  defp validate_host!(value) do
    valid =
      with {:ok, uri} <- URI.new(value) do
        uri.scheme in ["http", "https"] and is_binary(uri.host) and uri.host != "" and
          uri.port in 1..65535 and is_nil(uri.userinfo) and is_nil(uri.query) and
          is_nil(uri.fragment) and uri.path in [nil, "", "/"] and
          not String.match?(value, ~r/[\s\\]/u) and
          not String.ends_with?(String.trim_trailing(value, "/"), ":")
      end

    if valid == true do
      String.trim_trailing(value, "/")
    else
      raise ArgumentError,
            "NOMINATIM_API_HOST must be an HTTP(S) origin with no credentials, path, query or fragment"
    end
  end

  defp client do
    Tesla.client(
      [
        {Tesla.Middleware.BaseUrl, host()},
        {Tesla.Middleware.Headers, [{"user-agent", "TeslaMate/#{TeslaMate.Version.version()}"}]},
        Tesla.Middleware.JSON
      ],
      {Tesla.Adapter.Finch, name: TeslaMate.HTTP, receive_timeout: 30_000}
    )
  end

  defp get(url, opts), do: Tesla.get(client(), url, opts)

  # Spaces the requests, see Nominatim's usage policy
  def now, do: System.monotonic_time(:millisecond)
  def pause(ms), do: Process.sleep(ms)

  def reverse_lookup(lat, lon, lang \\ "en") do
    opts = [
      format: :jsonv2,
      addressdetails: 1,
      extratags: 1,
      namedetails: 1,
      zoom: 19,
      lat: lat,
      lon: lon
    ]

    with {:ok, address_raw} <- query("/reverse", lang, opts),
         {:ok, address} <- into_address(address_raw) do
      {:ok, address}
    end
  end

  def details(addresses, lang) when is_list(addresses) do
    osm_ids =
      addresses
      |> Enum.reject(fn %Address{} = a -> a.osm_id == nil or a.osm_type in [nil, "unknown"] end)
      |> Enum.map(fn %Address{} = a ->
        "#{String.upcase(String.at(a.osm_type, 0))}#{a.osm_id}"
      end)
      |> Enum.join(",")

    params = [
      osm_ids: osm_ids,
      format: :jsonv2,
      addressdetails: 1,
      extratags: 1,
      namedetails: 1,
      zoom: 19
    ]

    with {:ok, raw_addresses} <- query("/lookup", lang, params) do
      addresses =
        Enum.flat_map(raw_addresses, fn attrs ->
          case into_address(attrs) do
            {:ok, address} -> [address]
            {:error, :no_osm_identity} -> []
            {:error, reason} -> throw({:invalid_address, reason})
          end
        end)

      {:ok, addresses}
    end
  catch
    {:invalid_address, reason} ->
      {:error, reason}
  end

  defp query(url, lang, params) do
    case get(url, query: params, headers: [{"Accept-Language", lang}]) do
      {:ok, %Tesla.Env{status: 200, body: body}} -> {:ok, body}
      {:ok, %Tesla.Env{body: %{"error" => reason}}} -> {:error, reason}
      {:ok, %Tesla.Env{status: status}} -> {:error, {:unexpected_response, status}}
      {:error, reason} -> {:error, reason}
    end
  end

  # Address fields from Nominatim's address labels
  #
  # A label fills the field whose rank range holds the label's address rank,
  # the way Nominatim assigns ranks to GeocodeJSON fields (GEOCODEJSON_RANKS).
  # The ranks come from settings/address-levels.json, and from ADMIN_LABELS for
  # administrative boundaries. A label with two sources takes the rank seen in
  # real responses (city_block: boundaries of rank 24 in Paris and Jakarta),
  # otherwise the rank of the source used more often in OSM. Within a field the
  # more specific label goes first, and place and boundary labels go before
  # landuse labels, which describe how land is used rather than a locality.
  #
  # Beyond the documentation: a street area below rank 26 carries its highway
  # type as label (pedestrian: Red Square). A boundary's place value is its
  # label at the boundary's rank; for the undocumented ones the rank follows
  # the admin_level their boundaries carry in OSM: territory 4, department 6,
  # subdistrict mostly 7, township and subcounty 8, ward 9. region is left out:
  # its level varies by country, from a municipal district in Ireland to a
  # federal district in Russia.
  # Sources: https://github.com/osm-search/Nominatim (docs/api/Output.md,
  # settings/address-levels.json, src/nominatim_api/v1/)

  # street: ranks 25-27
  @road_labels ~w(road pedestrian footway path isolated_dwelling farm mountain_pass square locality)

  # district and locality: ranks 17-24
  @neighbourhood_labels ~w(neighbourhood city_block subdivision quarter suburb hamlet croft borough city_district ward) ++
                          ~w(residential farmyard industrial commercial allotments retail)

  # city: ranks 13-16
  @city_labels ~w(city town village township subcounty municipality subdistrict)

  # county: ranks 10-12
  @county_labels ~w(county district department)

  # state: ranks 5-9
  @state_labels ~w(state province territory)

  defp into_address(%{"error" => "Unable to geocode"}) do
    {:error, :no_osm_identity}
  end

  defp into_address(%{"error" => reason}) do
    {:error, {:geocoding_failed, reason}}
  end

  # A server that holds only an extract (one country, say) answers a point
  # outside it with the country alone, without osm_id and osm_type. Without
  # them the result cannot be stored as an address, so it counts as unknown.
  defp into_address(%{"osm_id" => id, "osm_type" => type})
       when not is_integer(id) or id < 1 or type not in ["node", "way", "relation"] do
    {:error, :no_osm_identity}
  end

  defp into_address(raw) when not is_map_key(raw, "osm_id") or not is_map_key(raw, "osm_type") do
    {:error, :no_osm_identity}
  end

  defp into_address(raw) do
    address = %{
      display_name: Map.get(raw, "display_name"),
      osm_id: Map.get(raw, "osm_id"),
      osm_type: Map.get(raw, "osm_type"),
      latitude: Map.get(raw, "lat"),
      longitude: Map.get(raw, "lon"),
      name:
        Map.get(raw, "name") || get_in(raw, ["namedetails", "name"]) ||
          get_in(raw, ["namedetails", "alt_name"]),
      house_number: get_in(raw, ["address", "house_number"]),
      road: raw["address"] |> get_first(@road_labels),
      neighbourhood: raw["address"] |> get_first(@neighbourhood_labels),
      city: raw["address"] |> get_first(@city_labels),
      county: raw["address"] |> get_first(@county_labels),
      postcode: get_in(raw, ["address", "postcode"]),
      state: raw["address"] |> get_first(@state_labels),
      state_district: get_in(raw, ["address", "state_district"]),
      country: get_in(raw, ["address", "country"]),
      raw: raw
    }

    {:ok, address}
  end

  defp get_first(nil, _labels), do: nil
  defp get_first(_address, []), do: nil

  defp get_first(address, [label | labels]) do
    with nil <- Map.get(address, label), do: get_first(address, labels)
  end
end
