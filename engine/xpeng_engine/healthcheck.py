"""A working setup UI is healthy before a vehicle provider has been selected."""
import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def healthy(provider_port, admin_port, token):
    try:
        with urlopen(f"http://127.0.0.1:{provider_port}/healthz",timeout=2) as response:
            return response.status == 200
    except HTTPError as error:
        error.close()
    except OSError:
        pass
    try:
        headers={"Authorization":"Bearer "+token} if token else {}
        req=Request(f"http://127.0.0.1:{admin_port}/config",headers=headers)
        with urlopen(req,timeout=2) as response:
            config=json.load(response)
            # A configured provider that stopped must not be reported healthy just because admin is up.
            return isinstance(config,dict) and config.get("source")=="setup"
    except HTTPError as error:
        error.close()
        return False
    except (OSError,ValueError):
        return False


if __name__ == "__main__":
    raise SystemExit(0 if healthy(os.getenv("XPENG_PROVIDER_PORT","8201"),os.getenv("XPENG_ADMIN_PORT","8202"),
                                  os.getenv("XPENG_ADMIN_TOKEN") or os.getenv("XPENG_PROVIDER_TOKEN","")) else 1)
