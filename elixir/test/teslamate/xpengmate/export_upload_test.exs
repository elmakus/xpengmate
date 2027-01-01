defmodule TeslaMate.XpengMate.ExportUploadTest do
  use ExUnit.Case, async: false

  defmodule Sink do
    import Plug.Conn
    def init(opts), do: opts

    def call(conn, owner) do
      {:ok, _, conn} = read_part_headers(conn)
      {size, reads, conn} = drain(conn, 0, 0)
      {:done, conn} = read_part_headers(conn)
      send(owner, {:received, size, reads})

      conn
      |> put_resp_content_type("application/json")
      |> send_resp(200, ~s({"ok":true,"started":false}))
    end

    defp drain(conn, size, reads) do
      case read_part_body(conn, length: 8192, read_length: 8192) do
        {:more, chunk, conn} -> drain(conn, size + byte_size(chunk), reads + 1)
        {:ok, chunk, conn} -> {size + byte_size(chunk), reads + 1, conn}
      end
    end
  end

  @tag :tmp_dir
  test "forwards a Plug temp file with the installed streaming adapter and preserves alias-only receipt",
       %{tmp_dir: dir} do
    unless Process.whereis(TeslaMate.HTTP), do: start_supervised!({Finch, name: TeslaMate.HTTP})
    ref = __MODULE__.HTTP

    start_supervised!(
      {Plug.Cowboy,
       scheme: :http, plug: {Sink, self()}, ref: ref, options: [ip: {127, 0, 0, 1}, port: 0]}
    )

    port = :ranch.get_port(ref)
    old = System.get_env("XPENGMATE_HISTORY_URL")
    System.put_env("XPENGMATE_HISTORY_URL", "http://127.0.0.1:#{port}")

    on_exit(fn ->
      if old,
        do: System.put_env("XPENGMATE_HISTORY_URL", old),
        else: System.delete_env("XPENGMATE_HISTORY_URL")
    end)

    path = Path.join(dir, "payload")
    File.write!(path, :binary.copy("abc", 65_536))

    assert {:ok, %{"started" => false}} =
             TeslaMate.XpengMate.Client.upload_exports([
               %Plug.Upload{filename: "data.zip", path: path}
             ])

    assert_received {:received, 196_608, reads}
    assert reads > 1
  end
end

defmodule TeslaMate.XpengMate.ExportFormTransportTest do
  use TeslaMateWeb.ConnCase

  test "export results describe verified receipts and never invent missing row counters" do
    component = &TeslaMateWeb.XpengMateLive.Index.export_summary/1

    states =
      ~w(committed committed committed committed committed duplicate pending_correction held)

    receipt = %{"files" => Enum.map(states, &%{"state" => &1}), "groups_committed" => 3}

    current = render_component(component, summary: receipt)
    assert current =~ "New files imported: 5"
    assert current =~ "Duplicate uploads skipped: 1"
    assert current =~ "Files not confirmed: 2"
    assert current =~ "Import groups committed: 3"
    refute current =~ "Drives added"
    refute current =~ "No new rows"

    legacy = render_component(component, summary: %{"files_imported" => 2, "added_drives" => 0})
    assert legacy =~ "New files imported: 2"
    assert legacy =~ "Drives added: 0"
    refute legacy =~ "Charges added"
    refute legacy =~ "No new rows"

    unknown = render_component(component, summary: %{"ok" => false, "retry" => true})
    refute unknown =~ "export-result-summary"
  end

  defmodule HistorySink do
    import Plug.Conn
    def init(state), do: state

    def call(%{method: "GET", request_path: "/exports"} = conn, _),
      do: json(conn, 200, %{"imports" => [], "running" => false})

    def call(%{method: "GET"} = conn, _), do: json(conn, 200, %{})

    def call(%{method: "POST", request_path: "/exports"} = conn, {owner, response}) do
      {files, conn} = parts(conn, [])
      send(owner, {:upload, files})
      {status, receipt} = Agent.get(response, & &1)
      json(conn, status, receipt)
    end

    defp json(conn, code, body),
      do:
        conn |> put_resp_content_type("application/json") |> send_resp(code, Jason.encode!(body))

    defp parts(conn, acc) do
      case read_part_headers(conn) do
        {:done, conn} ->
          {Enum.reverse(acc), conn}

        {:ok, headers, conn} ->
          {"content-disposition", value} = List.keyfind(headers, "content-disposition", 0)
          [_, name] = Regex.run(~r/filename="([^"]+)"/, value)
          {digest, conn} = read_file(conn, :crypto.hash_init(:sha256))
          parts(conn, [{name, digest} | acc])
      end
    end

    defp read_file(conn, hash) do
      case read_part_body(conn, length: 8192, read_length: 8192) do
        {:more, chunk, conn} -> read_file(conn, :crypto.hash_update(hash, chunk))
        {:ok, chunk, conn} -> {:crypto.hash_final(:crypto.hash_update(hash, chunk)), conn}
      end
    end
  end

  @tag :tmp_dir
  test "native form round-trip preserves all selected bytes and distinguishes receipts", %{
    tmp_dir: dir
  } do
    unless Process.whereis(TeslaMate.HTTP), do: start_supervised!({Finch, name: TeslaMate.HTTP})
    state = start_supervised!({Agent, fn -> {200, %{"ok" => true, "started" => true}} end})
    ref = __MODULE__.History

    start_supervised!(
      Supervisor.child_spec(
        {Plug.Cowboy,
         scheme: :http,
         plug: {HistorySink, {self(), state}},
         ref: ref,
         options: [ip: {127, 0, 0, 1}, port: 0]},
        id: :sink
      )
    )

    url = "http://127.0.0.1:#{:ranch.get_port(ref)}"

    for key <- ["XPENGMATE_HISTORY_URL", "XPENGMATE_ENGINE_ADMIN_URL"] do
      old = System.get_env(key)
      System.put_env(key, url)
      on_exit(fn -> if old, do: System.put_env(key, old), else: System.delete_env(key) end)
    end

    web = __MODULE__.Form

    start_supervised!(
      Supervisor.child_spec(
        {Plug.Cowboy,
         scheme: :http,
         plug: TeslaMateWeb.Endpoint,
         ref: web,
         options: [ip: {127, 0, 0, 1}, port: 0]},
        id: :web
      )
    )

    root = "http://127.0.0.1:#{:ranch.get_port(web)}"
    client = Tesla.client([], {Tesla.Adapter.Finch, name: TeslaMate.HTTP})
    {:ok, initial} = Tesla.get(client, root <> "/xpengmate")
    assert initial.status == 200
    form = Floki.parse_document!(initial.body)
    assert ["ExportSelection"] == Floki.attribute(form, "#exports-form", "phx-hook")
    assert ["polite"] == Floki.attribute(form, "#export-selection", "aria-live")
    assert ["ignore"] == Floki.attribute(form, "#exports-form", "phx-update")
    assert ["files[]"] == Floki.attribute(form, "#export-zips[multiple]", "name")
    [token] = Floki.attribute(form, "#exports-form input[name=_csrf_token]", "value")
    cookie = Tesla.get_header(initial, "set-cookie") |> String.split(";", parts: 2) |> hd()

    files =
      for {name, pattern, n} <- [{"early.zip", "early", 8192}, {"latest.ZIP", "last", 16001}] do
        content = :binary.copy(pattern, n)
        path = Path.join(dir, name)
        File.write!(path, content)
        {path, {name, :crypto.hash(:sha256, content)}}
      end

    for {status, reply, message} <- [
          {200, %{"ok" => true, "started" => true}, "The import is running"},
          {200, %{"ok" => true, "started" => false}, "already present"},
          {200, %{"ok" => true, "started" => "yes"}, "Could not confirm"},
          {503, %{"error" => "not ready"}, "503"}
        ] do
      Agent.update(state, fn _ -> {status, reply} end)
      parts = Tesla.Multipart.new() |> Tesla.Multipart.add_field("_csrf_token", token)

      parts =
        Enum.reduce(files, parts, fn {path, {name, _}}, p ->
          Tesla.Multipart.add_file(p, path, name: "files[]", filename: name)
        end)

      {:ok, res} =
        Tesla.post(client, root <> "/xpengmate/exports", parts, headers: [{"cookie", cookie}])

      assert res.status == 302
      assert "/xpengmate" == Tesla.get_header(res, "location")
      expected = Enum.map(files, &elem(&1, 1))
      assert_received {:upload, ^expected}
      fresh = Tesla.get_header(res, "set-cookie") |> String.split(";", parts: 2) |> hd()

      {:ok, page} =
        Tesla.get(client, root <> "/xpengmate", headers: [{"cookie", fresh}])

      assert page.status == 200
      assert String.contains?(page.body, message), "expected upload receipt message: #{message}"
    end
  end
end
