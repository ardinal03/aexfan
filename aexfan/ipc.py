"""Unix Domain Socket NDJSON v1 IPC server & client (SO_PEERCRED verified, live subscribe stream)."""

from __future__ import annotations

import grp
import json
import os
import select
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

from . import DEFAULT_SOCKET_NAME, IPC_PROTOCOL_VERSION, SYSTEM_RUNTIME_DIR
from .state import secure_runtime_dir

MAX_LINE_BYTES = 8192
MAX_RESPONSE_BYTES = MAX_LINE_BYTES * 4
MAX_EVENT_BYTES = MAX_LINE_BYTES * 8
MAX_CLIENTS = 24
IDLE_CLIENT_TIMEOUT_SEC = 15.0
SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)


def _reject_nonfinite_json(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token!r}")


def _strict_json_loads(raw: str) -> Any:
    return json.loads(raw, parse_constant=_reject_nonfinite_json)


def default_socket_path(for_client: bool = True) -> Path:
    if for_client:
        sys_sock = SYSTEM_RUNTIME_DIR / DEFAULT_SOCKET_NAME
        if sys_sock.exists():
            return sys_sock
    return secure_runtime_dir(for_status_read=for_client) / DEFAULT_SOCKET_NAME


def get_peer_cred(conn: socket.socket) -> Optional[Tuple[int, int, int]]:
    """Return (pid, uid, gid) of Unix socket peer via SO_PEERCRED."""
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, SO_PEERCRED, struct.calcsize("3i"))
        pid, uid, gid = struct.unpack("3i", raw)
        return pid, uid, gid
    except OSError:
        return None


def peer_authorized(
    cred: Optional[Tuple[int, int, int]],
    allowed_gids: Set[int],
    owner_uid: int,
) -> bool:
    if cred is None:
        return False
    _, uid, gid = cred
    if uid == 0 or uid == owner_uid:
        return True
    if gid in allowed_gids:
        return True
    # Also check supplementary groups for the connecting UID
    try:
        import pwd

        pw = pwd.getpwuid(uid)
        for allowed_gid in allowed_gids:
            try:
                g = grp.getgrgid(allowed_gid)
                if pw.pw_name in g.gr_mem:
                    return True
            except KeyError:
                pass
    except KeyError:
        pass
    return False


class _ClientConn:
    def __init__(self, sock: socket.socket, cred: Tuple[int, int, int]) -> None:
        self.sock = sock
        self.cred = cred
        self.buf = bytearray()
        self.subscribed = False
        self.last_activity = time.monotonic()


class IpcServer:
    """Non-blocking Unix Domain Socket server speaking NDJSON v1 for CLI, Tray, and AEXDeck."""

    def __init__(
        self,
        socket_path: Path,
        handler: Callable[[Dict[str, Any], Tuple[int, int, int]], Dict[str, Any]],
        allowed_group_name: str = "aexdeck-fan",
        socket_mode: int = 0o660,
    ) -> None:
        self.socket_path = socket_path
        self._handler = handler
        self._socket_mode = socket_mode
        self._owner_uid = os.getuid()
        self._allowed_gids: Set[int] = {os.getgid()}
        self._group_gid: Optional[int] = None
        try:
            g = grp.getgrnam(allowed_group_name)
            self._allowed_gids.add(g.gr_gid)
            self._group_gid = g.gr_gid
        except KeyError:
            pass
        self._srv: Optional[socket.socket] = None
        self._clients: Dict[int, _ClientConn] = {}

    @property
    def server_fd(self) -> Optional[int]:
        return self._srv.fileno() if self._srv is not None else None

    def client_fds(self) -> List[int]:
        return list(self._clients.keys())

    def start(self) -> None:
        try:
            if self.socket_path.exists() or self.socket_path.is_symlink():
                self.socket_path.unlink()
        except OSError:
            pass

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_NONBLOCK | socket.SOCK_CLOEXEC)
        srv.bind(str(self.socket_path))
        if self._group_gid is not None:
            try:
                os.chown(self.socket_path, -1, self._group_gid)
            except OSError:
                pass
        os.chmod(self.socket_path, self._socket_mode)
        srv.listen(16)
        self._srv = srv

    def accept_pending(self) -> None:
        if self._srv is None:
            return
        while True:
            try:
                conn, _ = self._srv.accept()
            except BlockingIOError:
                return
            except OSError:
                return
            conn.setblocking(False)
            cred = get_peer_cred(conn)
            if len(self._clients) >= MAX_CLIENTS or not peer_authorized(cred, self._allowed_gids, self._owner_uid):
                try:
                    self._send_json(conn, {"v": IPC_PROTOCOL_VERSION, "ok": False, "error": "unauthorized"})
                except OSError:
                    pass
                conn.close()
                continue
            assert cred is not None
            self._clients[conn.fileno()] = _ClientConn(conn, cred)

    def prune_idle_clients(self, now_mono: Optional[float] = None) -> None:
        now = time.monotonic() if now_mono is None else now_mono
        stale = [
            fd
            for fd, client in list(self._clients.items())
            if not client.subscribed and (now - client.last_activity) > IDLE_CLIENT_TIMEOUT_SEC
        ]
        for fd in stale:
            self._drop_client(fd)

    def prune_dead_clients(self) -> None:
        dead = [fd for fd, client in list(self._clients.items()) if client.sock.fileno() < 0]
        for fd in dead:
            self._drop_client(fd)

    def handle_client_readable(self, fd: int, initial_status: Callable[[], Dict[str, Any]]) -> None:
        client = self._clients.get(fd)
        if client is None:
            return
        client.last_activity = time.monotonic()
        try:
            chunk = client.sock.recv(4096)
        except BlockingIOError:
            return
        except OSError:
            self._drop_client(fd)
            return

        if not chunk:
            self._drop_client(fd)
            return

        client.buf.extend(chunk)
        if len(client.buf) > MAX_LINE_BYTES:
            self._send_safe(fd, {"v": IPC_PROTOCOL_VERSION, "ok": False, "error": "request too large"})
            self._drop_client(fd)
            return

        while b"\n" in client.buf:
            idx = client.buf.index(b"\n")
            raw_line = bytes(client.buf[:idx]).strip()
            del client.buf[: idx + 1]
            if not raw_line:
                continue
            try:
                req = _strict_json_loads(raw_line.decode("utf-8"))
            except Exception:
                self._send_safe(fd, {"v": IPC_PROTOCOL_VERSION, "ok": False, "error": "invalid json"})
                continue
            if not isinstance(req, dict):
                self._send_safe(fd, {"v": IPC_PROTOCOL_VERSION, "ok": False, "error": "request must be object"})
                continue

            cmd = str(req.get("cmd", "")).strip()
            if cmd == "subscribe":
                client.subscribed = True
                snap = initial_status()
                self._send_safe(fd, {"v": IPC_PROTOCOL_VERSION, "ok": True, "event": "status", "data": snap})
                continue

            resp = self._handler(req, client.cred)
            resp.setdefault("v", IPC_PROTOCOL_VERSION)
            self._send_safe(fd, resp)

    def broadcast_status(self, snapshot: Dict[str, Any]) -> None:
        if not self._clients:
            return
        payload = {"v": IPC_PROTOCOL_VERSION, "event": "status", "data": snapshot}
        dead: List[int] = []
        for fd, client in list(self._clients.items()):
            if not client.subscribed:
                continue
            if not self._send_safe(fd, payload):
                dead.append(fd)
        for fd in dead:
            self._drop_client(fd)

    def _send_json(self, sock: socket.socket, obj: Dict[str, Any]) -> None:
        data = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        sock.sendall(data)

    def _send_safe(self, fd: int, obj: Dict[str, Any]) -> bool:
        client = self._clients.get(fd)
        if client is None:
            return False
        try:
            self._send_json(client.sock, obj)
            return True
        except OSError:
            self._drop_client(fd)
            return False

    def _drop_client(self, fd: int) -> None:
        client = self._clients.pop(fd, None)
        if client is not None:
            try:
                client.sock.close()
            except OSError:
                pass

    def close(self) -> None:
        for fd in list(self._clients.keys()):
            self._drop_client(fd)
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
            self._srv = None
        try:
            if self.socket_path.exists():
                self.socket_path.unlink()
        except OSError:
            pass


def ipc_request(
    req: Dict[str, Any],
    socket_path: Optional[Path] = None,
    timeout: float = 2.0,
) -> Dict[str, Any]:
    """Send one NDJSON v1 request to the running daemon and return the parsed JSON reply."""
    path = socket_path or default_socket_path(for_client=True)
    req_out = dict(req)
    req_out.setdefault("v", IPC_PROTOCOL_VERSION)
    line = (json.dumps(req_out, separators=(",", ":")) + "\n").encode("utf-8")
    if len(line) > MAX_LINE_BYTES:
        raise ValueError(f"IPC request exceeds {MAX_LINE_BYTES} bytes")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall(line)
        buf = bytearray()
        while b"\n" not in buf and len(buf) < MAX_RESPONSE_BYTES:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
        if b"\n" not in buf and len(buf) >= MAX_RESPONSE_BYTES:
            raise OSError("IPC response exceeded maximum allowed size")
    raw = bytes(buf).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
    if not raw:
        raise OSError("empty response from daemon")
    try:
        parsed = _strict_json_loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        raise OSError(f"invalid JSON response from daemon: {exc}") from exc
    if not isinstance(parsed, dict):
        raise OSError("daemon response must be a JSON object")
    return parsed


def ipc_subscribe(
    socket_path: Optional[Path] = None,
    timeout: Optional[float] = None,
    stop_event: Optional[threading.Event] = None,
) -> Iterator[Dict[str, Any]]:
    """Yield live NDJSON v1 status events from the daemon subscribe stream."""
    path = socket_path or default_socket_path(for_client=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC) as sock:
        if timeout is not None:
            sock.settimeout(timeout)
        sock.connect(str(path))
        req = (json.dumps({"v": IPC_PROTOCOL_VERSION, "cmd": "subscribe"}, separators=(",", ":")) + "\n").encode("utf-8")
        sock.sendall(req)
        buf = bytearray()
        last_rx = time.monotonic()
        while True:
            if stop_event is not None and stop_event.is_set():
                return
            if stop_event is not None:
                wait_slice = 0.5
                if timeout is not None:
                    remaining = timeout - (time.monotonic() - last_rx)
                    if remaining <= 0:
                        raise TimeoutError("timed out waiting for daemon event")
                    wait_slice = min(wait_slice, remaining)
                readable, _, _ = select.select([sock], [], [], wait_slice)
                if not readable:
                    continue
            chunk = sock.recv(4096)
            if not chunk:
                break
            last_rx = time.monotonic()
            buf.extend(chunk)
            if len(buf) > MAX_EVENT_BYTES:
                raise OSError(f"IPC event buffer exceeded {MAX_EVENT_BYTES} bytes")
            while b"\n" in buf:
                idx = buf.index(b"\n")
                raw = bytes(buf[:idx]).decode("utf-8", errors="replace").strip()
                del buf[: idx + 1]
                if not raw:
                    continue
                try:
                    ev = _strict_json_loads(raw)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(ev, dict):
                    yield ev
