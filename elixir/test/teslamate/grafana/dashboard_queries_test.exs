defmodule TeslaMate.Grafana.DashboardQueriesTest do
  use ExUnit.Case, async: true

  @dashboard_directory Path.expand("../../../../grafana/dashboards", __DIR__)
  @query_keys ~w(definition query rawSql)

  # Keep #5438's indexed car/date lookup and require the measured value, not
  # an unrelated standardized range. Check blocks independently across CTEs.
  @latest_position_block ~r/from positions\b(?:(?!\bfrom\b).)*?order by (?:\w+\.)?date desc(?:(?!\bfrom\b).)*?limit 1\b/

  # The energy integration falls back to charger_power when phase detection
  # fails (#5558). Power expressions built on the determine_phases variable
  # replicate that integration and must carry the same fallback.
  @phases_power_without_fallback ~r/(?<!coalesce\()cast\(nullif\(\$\{determine_phases:sqlstring\}, ''\) as numeric\) \* charger_actual_current/

  # charger_actual_current and charger_voltage are smallint columns and
  # Postgres multiplies two smallints into a smallint — battery-side DC
  # readings (e.g. 155 A x 230 V) overflow the product. A chain that already
  # starts with a wider type is safe.
  @uncast_smallint_product ~r/(?<!\* )(?:\w+\.)?charger_actual_current \* (?:\w+\.)?charger_voltage/

  test "latest position queries select measured rows for one car" do
    queries = dashboard_directory_queries()

    assert queries != []

    offenders =
      queries
      |> Enum.flat_map(fn {path, query} ->
        query
        |> unfiltered_latest_position_blocks()
        |> Enum.map(&"#{path}: #{&1}")
      end)

    assert offenders == []
  end

  test "detector flags a positions block missing the filter even when it appears elsewhere" do
    query = """
    WITH metadata AS (SELECT 1 WHERE ideal_battery_range_km IS NOT NULL)
    SELECT date FROM positions WHERE car_id = 1 ORDER BY date DESC LIMIT 1
    """

    assert unfiltered_latest_position_blocks(query) != []
  end

  test "detector accepts a positions block with the filter" do
    query =
      "SELECT date FROM positions WHERE car_id = 1 AND ideal_battery_range_km IS NOT NULL " <>
        "ORDER BY date DESC LIMIT 1"

    assert unfiltered_latest_position_blocks(query) == []
  end

  test "detector handles EXTRACT expressions in a positions block" do
    query = """
    SELECT EXTRACT(EPOCH FROM date)
    FROM positions
    WHERE car_id = 1
    ORDER BY date DESC
    LIMIT 1
    """

    assert unfiltered_latest_position_blocks(query) != []
  end

  test "unscoped latest reading and missing required measurement remain invalid" do
    assert unfiltered_latest_position_blocks(
             "SELECT battery_level FROM positions WHERE battery_level IS NOT NULL ORDER BY date DESC LIMIT 1"
           ) != []

    path = Path.join(@dashboard_directory, "overview.json")
    panels = File.read!(path) |> Jason.decode!() |> Map.fetch!("panels")

    required = %{
      4 => ["battery_level"],
      25 => ["${preferred_range}_battery_range_km"],
      6 => ["odometer"],
      16 => ["driver_temp_setting", "inside_temp"],
      8 => ["outside_temp"]
    }

    for {id, columns} <- required do
      panel = Enum.find(panels, &(&1["id"] == id))
      query = hd(panel["targets"])["rawSql"] |> normalize()
      [block | _] = Regex.run(@latest_position_block, query)
      assert block =~ ~r/\bcar_id\s*=/
      assert measured_block?(block, columns)
      refute block =~ "ideal_battery_range_km is not null"
    end
  end

  test "battery health takes latest measured usable SOC, not an unrelated odometer" do
    raw = File.read!(Path.join(@dashboard_directory, "battery-health.json")) |> Jason.decode!()
    query = Enum.find(raw["panels"], &(&1["id"] == 25)) |> Map.fetch!("targets") |> hd() |> Map.fetch!("rawSql")
    [block | _] = Regex.run(@latest_position_block, normalize(query))
    assert block =~ ~r/\bcar_id\s*=/
    assert measured_block?(block, ["usable_battery_level"])
    refute measured_block?(String.replace(block, "usable_battery_level is not null", "odometer is not null"), ["usable_battery_level"])
    assert unfiltered_latest_position_blocks("SELECT date FROM positions p WHERE p.car_id = 1 ORDER BY p.date DESC, p.id DESC LIMIT 1") != []
  end

  test "detector ignores positions queries with a larger limit" do
    query = "SELECT date FROM positions WHERE car_id = 1 ORDER BY date DESC LIMIT 10"

    assert unfiltered_latest_position_blocks(query) == []
  end

  test "phases-based power expressions fall back to charger_power" do
    offenders =
      dashboard_directory_queries()
      |> Enum.filter(fn {_path, query} -> normalize(query) =~ @phases_power_without_fallback end)
      |> Enum.map(fn {path, _query} -> path end)

    assert offenders == []
  end

  test "detector flags a phases power expression without the fallback" do
    unfixed =
      "avg(case when charger_phases >= 1 then " <>
        "cast(nullif(${determine_phases:sqlstring}, '') as numeric) * charger_actual_current" <>
        " * charger_voltage / 1000.0 else charger_power end)"

    assert normalize(unfixed) =~ @phases_power_without_fallback

    fixed =
      "avg(case when charger_phases >= 1 then " <>
        "coalesce(cast(nullif(${determine_phases:sqlstring}, '') as numeric) * charger_actual_current" <>
        " * charger_voltage / 1000.0, charger_power) else charger_power end)"

    refute normalize(fixed) =~ @phases_power_without_fallback
  end

  test "phase detection queries never yield a phase count of zero" do
    tolerance_queries =
      dashboard_directory_queries()
      |> Enum.map(fn {path, query} -> {path, normalize(query)} end)
      |> Enum.filter(fn {_path, query} -> String.contains?(query, "abs(round(p) - p) <= 0.3") end)

    assert tolerance_queries != []

    offenders =
      tolerance_queries
      |> Enum.reject(fn {_path, query} ->
        String.contains?(query, "round(p) > 0 and abs(round(p) - p) <= 0.3")
      end)
      |> Enum.map(fn {path, _query} -> path end)

    assert offenders == []
  end

  test "smallint products in queries are cast before multiplying" do
    offenders =
      dashboard_directory_queries()
      |> Enum.filter(fn {_path, query} -> normalize(query) =~ @uncast_smallint_product end)
      |> Enum.map(fn {path, _query} -> path end)

    assert offenders == []
  end

  test "detector flags an uncast smallint product" do
    uncast = "nullif(c.charger_actual_current * c.charger_voltage, 0)"
    assert normalize(uncast) =~ @uncast_smallint_product

    cast = "nullif(c.charger_actual_current::int * c.charger_voltage, 0)"
    refute normalize(cast) =~ @uncast_smallint_product

    numeric_chain = "cast(x as numeric) * charger_actual_current * charger_voltage / 1000.0"
    refute normalize(numeric_chain) =~ @uncast_smallint_product
  end

  defp dashboard_directory_queries do
    @dashboard_directory
    |> Path.join("**/*.json")
    |> Path.wildcard()
    |> Enum.flat_map(&dashboard_queries/1)
  end

  defp dashboard_queries(path) do
    path
    |> File.read!()
    |> Jason.decode!()
    |> collect_queries()
    |> Enum.map(&{path, &1})
  end

  defp collect_queries(%{} = value) do
    own_queries =
      value
      |> Map.take(@query_keys)
      |> Map.values()
      |> Enum.filter(&is_binary/1)

    child_queries =
      value
      |> Map.values()
      |> Enum.flat_map(&collect_queries/1)

    own_queries ++ child_queries
  end

  defp collect_queries(values) when is_list(values), do: Enum.flat_map(values, &collect_queries/1)
  defp collect_queries(_value), do: []

  defp normalize(query) do
    query
    |> String.downcase()
    |> String.replace(~r/\s+/, " ")
  end

  defp measured_block?(block, columns) do
    block =~ ~r/\bcar_id\s*=/ and Enum.all?(columns, &String.contains?(block, "#{&1} is not null"))
  end

  defp unfiltered_latest_position_blocks(query) do
    normalized =
      query
      |> normalize()
      |> String.replace(~r/\bextract\s*\(\s*epoch\s+from\b/, "extract(epoch_from")

    @latest_position_block
    |> Regex.scan(normalized)
    |> List.flatten()
    |> Enum.reject(fn block ->
      Regex.match?(~r/\bcar_id\s*=/, block) and
        Regex.match?(
          ~r/(?:\b(?:ideal_battery_range_km|usable_battery_level|battery_level|odometer|inside_temp|outside_temp)|\$\{preferred_range\}_battery_range_km) is not null/,
          block
        )
    end)
  end
end
