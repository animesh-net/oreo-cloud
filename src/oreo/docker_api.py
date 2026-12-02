"""Minimal Docker Engine API client over the Unix socket."""

import http.client
import json
import os
import socket

DEFAULT_SOCKET = "/var/run/docker.sock"


class DockerError(Exception):
    pass


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


def _request(
    method: str, path: str, socket_path: str | None, timeout: float, ok: tuple[int, ...] = (200,)
) -> bytes:
    socket_path = socket_path or os.environ.get("OREO_DOCKER_SOCKET", DEFAULT_SOCKET)
    connection = _UnixHTTPConnection(socket_path, timeout)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        body = response.read()
    except OSError as error:
        raise DockerError(f"cannot reach Docker at {socket_path}: {error}") from error
    finally:
        connection.close()
    if response.status not in ok:
        raise DockerError(f"Docker API returned HTTP {response.status}")
    return body


def list_containers(socket_path: str | None = None, timeout: float = 10) -> list[dict]:
    return json.loads(_request("GET", "/containers/json?all=1", socket_path, timeout))


def stop_container(container: str, socket_path: str | None = None, timeout: float = 60) -> None:
    """Stop a container, giving it 30 seconds before it is killed; stopped already is fine."""
    _request("POST", f"/containers/{container}/stop?t=30", socket_path, timeout, (204, 304))


def start_container(container: str, socket_path: str | None = None, timeout: float = 60) -> None:
    """Start a container; running already is fine."""
    _request("POST", f"/containers/{container}/start", socket_path, timeout, (204, 304))
