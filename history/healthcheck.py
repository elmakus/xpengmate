"""Probe the local HTTP process; liveness is not authenticated import readiness."""
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


def alive(opener=urlopen):
    try:
        with opener("http://127.0.0.1:8100/status", timeout=4) as response:
            return response.status == 200
    except HTTPError as error:
        try:
            return error.code == 401
        finally:
            error.close()
    except (URLError, OSError):
        return False


if __name__ == "__main__":
    raise SystemExit(0 if alive() else 1)
