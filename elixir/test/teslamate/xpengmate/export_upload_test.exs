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
      conn |> put_resp_content_type("application/json") |> send_resp(200, ~s({"ok":true,"started":false}))
    end
    defp drain(conn, size, reads) do
      case read_part_body(conn, length: 8192, read_length: 8192) do
        {:more, chunk, conn} -> drain(conn, size + byte_size(chunk), reads + 1)
        {:ok, chunk, conn} -> {size + byte_size(chunk), reads + 1, conn}
      end
    end
  end

  @tag :tmp_dir
  test "forwards a Plug temp file with the installed streaming adapter and preserves alias-only receipt", %{tmp_dir: dir} do
    unless Process.whereis(TeslaMate.HTTP), do: start_supervised!({Finch, name: TeslaMate.HTTP})
    ref = __MODULE__.HTTP
    start_supervised!({Plug.Cowboy, scheme: :http, plug: {Sink, self()}, ref: ref, options: [ip: {127,0,0,1}, port: 0]})
    port = :ranch.get_port(ref)
    old = System.get_env("XPENGMATE_HISTORY_URL")
    System.put_env("XPENGMATE_HISTORY_URL", "http://127.0.0.1:#{port}")
    on_exit(fn -> if old, do: System.put_env("XPENGMATE_HISTORY_URL", old), else: System.delete_env("XPENGMATE_HISTORY_URL") end)
    path = Path.join(dir, "payload")
    File.write!(path, :binary.copy("abc", 65_536))
    assert {:ok, %{"started" => false}} = TeslaMate.XpengMate.Client.upload_exports([%Plug.Upload{filename: "data.zip", path: path}])
    assert_received {:received, 196_608, reads}
    assert reads > 1
  end
end
