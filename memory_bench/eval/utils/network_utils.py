import functools
import http
import logging
import threading
import time
import urllib.request
from collections import deque
from collections.abc import Callable, Sequence
from typing import Any

import msgpack
import numpy as np
from websockets.exceptions import ConnectionClosed, InvalidHandshake
from websockets.sync.client import connect
from websockets.sync.server import ServerConnection, serve

from memory_bench.eval.utils.eval_utils import as_action, seed_process

logger = logging.getLogger(__name__)

ACTION_CHUNK_REQUEST_KEY = "__action_chunk_size__"
DEFAULT_HANDSHAKE_TIMEOUT_S = 30.0
DEFAULT_CONNECT_RETRY_S = 5.0
DEFAULT_PING_INTERVAL = 60
DEFAULT_PING_TIMEOUT = 300
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def pack_data(obj: Any) -> Any:
    """Encode NumPy arrays and scalars using OmniGibson's MessagePack wire representation."""
    if isinstance(obj, np.ndarray):
        if obj.dtype.kind not in "biuf":
            raise TypeError(f"Unsupported ndarray dtype {obj.dtype}")
        return {
            b"__ndarray__": True,
            b"data": obj.tobytes(),
            b"dtype": obj.dtype.str,
            b"shape": obj.shape,
        }
    if isinstance(obj, np.generic):
        if obj.dtype.kind not in "biuf":
            raise TypeError(f"Unsupported scalar dtype {obj.dtype}")
        return {
            b"__npgeneric__": True,
            b"data": obj.item(),
            b"dtype": obj.dtype.str,
        }
    return obj


def unpack_data(obj: Any) -> Any:
    """Decode OmniGibson's MessagePack wire representation back into NumPy values."""
    if not isinstance(obj, dict):
        return obj
    if b"__ndarray__" in obj:
        dtype = np.dtype(obj[b"dtype"])
        if dtype.kind not in "biuf":
            raise ValueError(f"Unexpected wire dtype {dtype}")
        return np.frombuffer(obj[b"data"], dtype=dtype).reshape(obj[b"shape"])
    if b"__npgeneric__" in obj:
        dtype = np.dtype(obj[b"dtype"])
        if dtype.kind not in "biuf":
            raise ValueError(f"Unexpected wire dtype {dtype}")
        return dtype.type(obj[b"data"])
    return obj


packb = functools.partial(msgpack.packb, default=pack_data)
unpackb = functools.partial(msgpack.unpackb, object_hook=unpack_data)


def _health_check(connection: Any, request: Any) -> Any:
    if hasattr(request, "path") and request.path == "/healthz":
        if hasattr(connection, "respond"):
            return connection.respond(http.HTTPStatus.OK, "OK\n")
        return http.HTTPStatus.OK, {"Content-Type": "text/plain"}, b"OK\n"
    return None


class WebsocketPolicyClient:
    """Client for a stateful Memory Bench policy served over WebSocket.

    Supports batched observations/actions with leading dimension ``num_envs`` and optional
    open-loop replay of server-returned action chunks of shape ``(num_envs, chunk_size, 23)``.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8000,
        action_chunk_size: int = 1,
    ) -> None:
        if action_chunk_size < 1:
            raise ValueError(f"action_chunk_size must be >= 1, got {action_chunk_size}")
        self.host = host
        self.port = port
        self.uri = f"ws://{host}:{port}"
        self.action_chunk_size = int(action_chunk_size)
        self._chunk_requests_supported = self.action_chunk_size > 1
        self._num_envs = 1
        self._pending_actions: deque[np.ndarray] = deque()
        self.socket = None
        self.server_metadata: dict | None = None
        self._connect()

    def _wait_for_healthz(self) -> None:
        health_url = f"http://{self.host}:{self.port}/healthz"
        while True:
            try:
                with _NO_PROXY_OPENER.open(health_url, timeout=2) as response:
                    if 200 <= response.status < 300:
                        logger.info("Policy server health check passed at %s", health_url)
                        return
            except Exception:
                pass
            logger.info("Waiting for policy server at %s...", health_url)
            time.sleep(DEFAULT_CONNECT_RETRY_S)

    def _connect(self) -> None:
        while True:
            try:
                self.socket = connect(
                    self.uri,
                    compression=None,
                    max_size=None,
                    ping_interval=DEFAULT_PING_INTERVAL,
                    ping_timeout=DEFAULT_PING_TIMEOUT,
                )
            except (ConnectionRefusedError, OSError, InvalidHandshake, EOFError) as error:
                logger.info("Policy server at %s not ready (%s); waiting for /healthz...", self.uri, error)
                self._wait_for_healthz()
                continue

            try:
                raw = self.socket.recv(timeout=DEFAULT_HANDSHAKE_TIMEOUT_S)
                if isinstance(raw, str):
                    raise ValueError(f"Unexpected policy handshake: {raw}")
                metadata = unpackb(raw)
                if not isinstance(metadata, dict) or "error" in metadata:
                    raise ValueError(f"Unexpected policy handshake: {metadata}")
                self.server_metadata = metadata
                return
            except Exception:
                self.close()
                raise

    @property
    def has_pending_action(self) -> bool:
        """Whether the next act() call will be served from the cached action chunk without needing obs."""
        return bool(self._pending_actions)

    def close(self) -> None:
        if self.socket is not None:
            self.socket.close()
            self.socket = None

    def _request(self, operation: str, **payload: Any) -> dict:
        request = {"op": operation, **payload}
        self.socket.send(packb(request))
        raw = self.socket.recv()
        if isinstance(raw, str):
            raise RuntimeError(f"Policy {operation}: {raw}")
        response = unpackb(raw)
        if "error" in response:
            raise RuntimeError(f"Policy {operation}: {response['error']}")
        return response

    def reset(self, seed: int = 0, num_envs: int = 1) -> None:
        if num_envs < 1:
            raise ValueError(f"num_envs must be >= 1, got {num_envs}")
        self._num_envs = int(num_envs)
        self._pending_actions.clear()
        if self.socket is None:
            self._connect()
        if self._request("reset", seed=int(seed), num_envs=self._num_envs).get("reset") is not True:
            raise RuntimeError("Policy reset failed")

    def prepare_history(self, histories: Sequence[dict | None]) -> None:
        histories_list = list(histories)
        if len(histories_list) != self._num_envs:
            raise ValueError(f"Expected {self._num_envs} history entries, got {len(histories_list)}")
        if self._request("prepare_history", histories=histories_list).get("ready") is not True:
            raise RuntimeError("Policy did not acknowledge history")

    def act(self, obs: dict, instruction: str | None = None) -> np.ndarray:
        if self._pending_actions:
            return self._pending_actions.popleft()

        request_obs = obs
        if self._chunk_requests_supported:
            request_obs = {**obs, ACTION_CHUNK_REQUEST_KEY: self.action_chunk_size}

        response = self._request("act", obs=request_obs, instruction=instruction)
        action = as_action(response["action"], batch_size=self._num_envs)
        if not self._chunk_requests_supported:
            return action

        if "action_chunk" not in response:
            logger.warning("Policy returned one action; falling back to one request per step.")
            self._chunk_requests_supported = False
            return action

        # Replay remaining steps in the returned chunk before requesting a new action.
        action_chunk = as_action(
            response["action_chunk"],
            batch_size=self._num_envs,
            chunk_size=self.action_chunk_size,
        )
        if not np.array_equal(action_chunk[:, 0, :], action):
            raise ValueError("action_chunk[:, 0, :] must exactly match action")
        for step_idx in range(1, self.action_chunk_size):
            self._pending_actions.append(action_chunk[:, step_idx, :].copy())
        return action


class WebsocketPolicyServer:
    """Serve a Memory Bench policy over WebSocket with a strict reset -> prepare_history -> act lifecycle."""

    def __init__(
        self,
        policy: Any | None = None,
        host: str = "127.0.0.1",
        port: int = 8000,
        *,
        new_session: Callable[[], Any] | None = None,
        metadata: dict | None = None,
    ) -> None:
        if (policy is None) == (new_session is None):
            raise ValueError("Provide either one policy instance or a new_session factory")
        self._policy = policy
        self._new_session = new_session
        self._host = host
        self._port = port
        self._metadata = metadata or {}
        self._connection_lock = threading.Lock()

    def _handle_connection(self, socket: ServerConnection) -> None:
        if self._new_session is None and not self._connection_lock.acquire(blocking=False):
            socket.close(code=1013, reason="Policy is already serving an evaluator")
            return

        logger.info("Client connected from %s", socket.remote_address)
        try:
            session = self._new_session() if self._new_session is not None else self._policy
            socket.send(packb(self._metadata))
            phase = "reset"
            num_envs = 1

            for message in socket:
                request = unpackb(message)
                operation = request["op"]

                if operation == "reset":
                    seed = int(request.get("seed", 0))
                    num_envs = int(request.get("num_envs", 1))
                    if num_envs < 1:
                        raise ValueError(f"num_envs must be >= 1, got {num_envs}")
                    if self._new_session is None:
                        seed_process(seed)
                    session.reset(seed=seed, num_envs=num_envs)
                    phase = "history"
                    response = {"reset": True}
                elif operation == "prepare_history" and phase == "history":
                    histories = request["histories"]
                    if len(histories) != num_envs:
                        raise ValueError(f"Expected {num_envs} history entries, got {len(histories)}")
                    session.prepare_history(histories)
                    phase = "act"
                    response = {"ready": True}
                elif operation == "act" and phase == "act":
                    obs = request["obs"]
                    chunk_size = int(obs.get(ACTION_CHUNK_REQUEST_KEY, 1))
                    action = session.act(obs, request.get("instruction"))
                    if chunk_size > 1 and np.ndim(action) == 3:
                        action_chunk = as_action(action, batch_size=num_envs, chunk_size=chunk_size)
                        response = {"action": action_chunk[:, 0, :], "action_chunk": action_chunk}
                    else:
                        response = {"action": as_action(action, batch_size=num_envs)}
                else:
                    raise ValueError(f"Unexpected operation {operation!r} during phase {phase!r}")

                socket.send(packb(response))
        except ConnectionClosed:
            logger.info("Client disconnected from %s", socket.remote_address)
        except Exception as error:
            logger.exception("Error handling client %s", socket.remote_address)
            try:
                socket.send(packb({"error": f"{type(error).__name__}: {error}"}))
            except ConnectionClosed:
                pass
        finally:
            if self._new_session is None:
                self._connection_lock.release()

    def serve_forever(self) -> None:
        logger.info("Starting Memory Bench policy server on ws://%s:%d", self._host, self._port)
        with serve(
            self._handle_connection,
            self._host,
            self._port,
            compression=None,
            max_size=None,
            process_request=_health_check,
        ) as server:
            server.serve_forever()


def serve_policy(
    policy: Any | None = None,
    host: str = "127.0.0.1",
    port: int = 8000,
    *,
    new_session: Callable[[], Any] | None = None,
    metadata: dict | None = None,
) -> None:
    """Serve one policy or create private episode memory per connection with shared model weights.

    Concurrent sessions must keep their RNG local and seed it in ``reset(seed, num_envs)``.
    """
    server = WebsocketPolicyServer(
        policy=policy,
        host=host,
        port=port,
        new_session=new_session,
        metadata=metadata,
    )
    server.serve_forever()


__all__ = [
    "ACTION_CHUNK_REQUEST_KEY",
    "WebsocketPolicyClient",
    "WebsocketPolicyServer",
    "pack_data",
    "packb",
    "serve_policy",
    "unpack_data",
    "unpackb",
]
