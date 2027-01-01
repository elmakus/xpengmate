defmodule TeslaMate.Terrain.LocalCacheTest do
  use ExUnit.Case, async: true

  @tag :tmp_dir
  test "cached zero, cached void, missing tile and corrupt tile are different from measured height",
       %{tmp_dir: dir} do
    opts = [sources: [], in_memory_cache_enabled: false, disk_cache_path: dir]
    path = Path.join(dir, "N00E000.hgt")
    assert {:error, %SRTM.Error{reason: :missing_sources}} = SRTM.get_elevation(0.5, 0.5, opts)
    File.write!(path, "not a tile")
    assert {:error, %SRTM.Error{reason: :missing_sources}} = SRTM.get_elevation(0.5, 0.5, opts)
    File.write!(path, :binary.copy(<<0::signed-16>>, 1201 * 1201))
    assert {:ok, 0} = SRTM.get_elevation(0.5, 0.5, opts)
    File.write!(path, :binary.copy(<<-32768::signed-16>>, 1201 * 1201))
    assert {:ok, nil} = SRTM.get_elevation(0.5, 0.5, opts)
  end
end
