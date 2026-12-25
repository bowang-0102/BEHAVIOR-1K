from unittest.mock import Mock

import numpy as np
import pytest

from memory_bench.eval.policies import LocalPolicy, WebsocketPolicy
from memory_bench.eval.utils.eval_utils import ACTION_DIM, CAMERA_IMAGE_SIZES
from memory_bench.eval.utils.network_utils import ACTION_CHUNK_REQUEST_KEY, packb


def test_batched_chunk_replay_order_reset_and_single_action_fallback(monkeypatch):
    socket = Mock()
    socket.recv.return_value = packb({})
    monkeypatch.setattr("memory_bench.eval.utils.network_utils.connect", Mock(return_value=socket))

    policy = WebsocketPolicy("localhost", 8000, action_chunk_size=3)
    chunk = np.arange(2 * 3 * ACTION_DIM, dtype=np.float32).reshape(2, 3, ACTION_DIM)
    request = Mock(
        side_effect=[
            {"reset": True},
            {"action": chunk[:, 0, :], "action_chunk": chunk},
            {"reset": True},
            {"action": chunk[:, 0, :], "action_chunk": chunk},
            {"action": chunk[:, 1, :]},
            {"action": chunk[:, 2, :]},
        ]
    )
    monkeypatch.setattr(policy.client, "_request", request)

    policy.reset(seed=0, num_envs=2)
    np.testing.assert_array_equal(policy.act({}, "first batch"), chunk[:, 0, :])
    policy.close()

    policy.reset(seed=1, num_envs=2)
    np.testing.assert_array_equal(policy.act({}, "next batch"), chunk[:, 0, :])
    np.testing.assert_array_equal(policy.act({}), chunk[:, 1, :])
    np.testing.assert_array_equal(policy.act({}), chunk[:, 2, :])
    assert request.call_count == 4

    # Fallback when server omits action_chunk.
    np.testing.assert_array_equal(policy.act({}), chunk[:, 1, :])
    request.assert_called_with("act", obs={ACTION_CHUNK_REQUEST_KEY: 3}, instruction=None)
    np.testing.assert_array_equal(policy.act({}), chunk[:, 2, :])
    request.assert_called_with("act", obs={}, instruction=None)


@pytest.mark.parametrize(
    "shape,value",
    [
        ((2, 2, ACTION_DIM), 0.0),
        ((2, 3, ACTION_DIM), 1.0),
        ((2, 3, ACTION_DIM), np.nan),
    ],
)
def test_invalid_chunk_rejected_before_first_action(monkeypatch, shape, value):
    monkeypatch.setattr("memory_bench.eval.utils.network_utils.WebsocketPolicyClient._connect", lambda self: None)
    policy = WebsocketPolicy("localhost", 8000, action_chunk_size=3)
    policy.client._num_envs = 2
    response = {"action": np.zeros((2, ACTION_DIM), dtype=np.float32), "action_chunk": np.full(shape, value)}
    monkeypatch.setattr(policy.client, "_request", Mock(return_value=response))

    with pytest.raises(ValueError):
        policy.act({})


def test_local_policy_validates_batched_histories_and_returns_zero_batch(tmp_path):
    state_file = tmp_path / "states.parquet"
    video_file = tmp_path / "cam.mp4"
    state_file.touch()
    video_file.touch()
    history = {
        "num_frames": 1,
        "fps": 30,
        "observations": state_file.name,
        "videos": {cam: {"path": video_file.name} for cam in CAMERA_IMAGE_SIZES},
    }

    policy = LocalPolicy(tmp_path)
    policy.reset(seed=0, num_envs=2)
    policy.prepare_history([history, None])
    actions = policy.act({})

    assert actions.shape == (2, ACTION_DIM)
    assert actions.dtype == np.float32
    assert np.all(actions == 0.0)
    assert policy.histories[0] is not None and policy.histories[1] is None


def test_websocket_server_healthz_and_protocol_helpers():
    from types import SimpleNamespace
    import http

    from memory_bench.eval.utils.network_utils import _health_check, unpackb

    conn = Mock()
    conn.respond.return_value = "ok_response"
    assert _health_check(conn, SimpleNamespace(path="/healthz")) == "ok_response"
    conn.respond.assert_called_once_with(http.HTTPStatus.OK, "OK\n")
    assert _health_check(conn, SimpleNamespace(path="/ws")) is None

    arr = np.arange(ACTION_DIM, dtype=np.float32)
    decoded = unpackb(packb({"action": arr, "step": np.int64(3)}))
    np.testing.assert_array_equal(decoded["action"], arr)
    assert decoded["step"] == 3

    arr64 = np.linspace(0.0, 1.0, ACTION_DIM, dtype=np.float64)
    decoded64 = unpackb(packb({"action": arr64}))
    np.testing.assert_array_equal(decoded64["action"], arr64)


def test_websocket_client_waits_for_healthz_and_handles_string_errors(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    socket = Mock()
    socket.recv.side_effect = [packb({}), "server crashed"]
    connect_mock = Mock(side_effect=[ConnectionRefusedError("starting"), socket])
    urlopen_mock = Mock(return_value=nullcontext(SimpleNamespace(status=200)))
    monkeypatch.setattr("memory_bench.eval.utils.network_utils.connect", connect_mock)
    monkeypatch.setattr("memory_bench.eval.utils.network_utils._NO_PROXY_OPENER.open", urlopen_mock)

    policy = WebsocketPolicy("localhost", 8000, action_chunk_size=1)
    assert connect_mock.call_count == 2
    urlopen_mock.assert_called_once_with("http://localhost:8000/healthz", timeout=2)

    with pytest.raises(RuntimeError, match="Policy reset: server crashed"):
        policy.reset(seed=0, num_envs=1)



def test_websocket_policy_has_pending_action_transitions(monkeypatch):
    monkeypatch.setattr("memory_bench.eval.utils.network_utils.WebsocketPolicyClient._connect", lambda self: None)
    policy = WebsocketPolicy("localhost", 8000, action_chunk_size=3)
    chunk = np.zeros((1, 3, ACTION_DIM), dtype=np.float32)
    monkeypatch.setattr(
        policy.client,
        "_request",
        Mock(side_effect=[{"reset": True}, {"action": chunk[:, 0, :], "action_chunk": chunk}, {"reset": True}]),
    )

    assert not policy.has_pending_action
    policy.reset(seed=0, num_envs=1)
    assert not policy.has_pending_action
    policy.act({})
    assert policy.has_pending_action
    policy.act({})
    assert policy.has_pending_action
    policy.act({})
    assert not policy.has_pending_action
    policy.reset(seed=1, num_envs=1)
    assert not policy.has_pending_action
