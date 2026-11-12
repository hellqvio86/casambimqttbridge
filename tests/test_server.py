"""Unit tests for casambimqttbridge server.py."""

import json
import logging
import queue
import socket
import sys
import types
from unittest.mock import MagicMock, patch

import pytest
import yaml

# Provide lightweight module stubs before importing server.py
casambi_stub = types.ModuleType("casambi")


class ConfigException(Exception):
    pass


casambi_stub.ConfigException = ConfigException
casambi_stub.create_user_session = MagicMock(return_value="user-sess-1")
casambi_stub.create_network_session = MagicMock(return_value={"net-1": {}})
casambi_stub.get_network_information = MagicMock(return_value={"units": {}})
casambi_stub.ws_open_message = MagicMock()
casambi_stub.turn_unit_on = MagicMock()
casambi_stub.ws_close_message = MagicMock()
sys.modules["casambi"] = casambi_stub

websocket_stub = types.ModuleType("websocket")
ws_exceptions = types.ModuleType("websocket._exceptions")


class WebSocketConnectionClosedException(Exception):
    pass


class WebSocketTimeoutException(Exception):
    pass


ws_exceptions.WebSocketConnectionClosedException = WebSocketConnectionClosedException
ws_exceptions.WebSocketTimeoutException = WebSocketTimeoutException
websocket_stub._exceptions = ws_exceptions
sys.modules["websocket"] = websocket_stub
sys.modules["websocket._exceptions"] = ws_exceptions

paho_stub = types.ModuleType("paho")
paho_mqtt_stub = types.ModuleType("paho.mqtt")
paho_client_stub = types.ModuleType("paho.mqtt.client")
paho_client_stub.Client = MagicMock()
paho_mqtt_stub.client = paho_client_stub
paho_stub.mqtt = paho_mqtt_stub
sys.modules["paho"] = paho_stub
sys.modules["paho.mqtt"] = paho_mqtt_stub
sys.modules["paho.mqtt.client"] = paho_client_stub

setproctitle_stub = types.ModuleType("setproctitle")
setproctitle_stub.setproctitle = MagicMock()
sys.modules["setproctitle"] = setproctitle_stub

import server  # noqa: E402


class StopWorkerLoop(Exception):
    """Sentinel exception to break out of infinite worker loops in tests."""


def test_parse_config_valid(tmp_path):
    cfg_file = tmp_path / "casambi.yaml"
    data = {
        "api_key": "k",
        "email": "user@example.com",
        "network_password": "np",
        "user_password": "up",
    }
    cfg_file.write_text(yaml.dump(data), encoding="utf-8")
    assert server.parse_config(str(cfg_file)) == data


@pytest.mark.parametrize("missing_key", ["api_key", "email", "network_password", "user_password"])
def test_parse_config_missing_keys(tmp_path, missing_key):
    cfg_file = tmp_path / "casambi.yaml"
    data = {
        "api_key": "k",
        "email": "user@example.com",
        "network_password": "np",
        "user_password": "up",
    }
    del data[missing_key]
    cfg_file.write_text(yaml.dump(data), encoding="utf-8")
    with pytest.raises(ConfigException):
        server.parse_config(str(cfg_file))


def test_set_unit_value():
    mock_ws = MagicMock()
    casambi_stub.ws_open_message.return_value = mock_ws
    server.set_unit_value("api_k", "user@example.com", "net_pw", "usr_pw", 7)
    casambi_stub.create_user_session.assert_called_with(
        email="user@example.com", api_key="api_k", user_password="usr_pw"
    )
    casambi_stub.turn_unit_on.assert_called_with(unit_id=7, web_sock=mock_ws, wire_id=1)
    casambi_stub.ws_close_message.assert_called_with(web_sock=mock_ws, wire_id=1)


def test_casambi_worker_cycle():
    write_q = queue.Queue()
    cmd_q = queue.Queue()
    log_q = queue.Queue()

    cmd_q.put([{"id": "12", "value": 0.5}])

    mock_ws = MagicMock()
    recv_responses = [
        socket.timeout(),
        WebSocketTimeoutException(),
        "",
        "not-valid-json{",
        json.dumps(
            {
                "id": 12,
                "controls": [{"type": "Overheat", "status": "ok"}, {"type": "Dimmer", "value": 0.8}],
            }
        ),
        json.dumps({"id": 999, "controls": []}),
        WebSocketConnectionClosedException(),
        WebSocketConnectionClosedException(),
    ]
    mock_ws.recv.side_effect = recv_responses
    casambi_stub.ws_open_message.return_value = mock_ws

    call_count = 0

    def fake_get_net_info(**kwargs):
        nonlocal call_count
        call_count += 1
        if call_count > 2:
            raise StopWorkerLoop()
        return {"units": {"12": {"name": " Kitchen Spot "}}}

    casambi_stub.get_network_information.side_effect = fake_get_net_info

    with pytest.raises(StopWorkerLoop):
        server.casambi_worker(write_q, cmd_q, log_q, "api_k", "user@example.com", "net_pw", "usr_pw")

    assert mock_ws.send.called
    sent_payload = json.loads(mock_ws.send.call_args[0][0])
    assert sent_payload["method"] == "controlUnit"
    assert sent_payload["id"] == 12
    assert sent_payload["targetControls"] == {"Dimmer": {"value": 0.5}}

    last_units = None
    while not write_q.empty():
        last_units = write_q.get_nowait()
    assert last_units is not None
    assert last_units["12"]["name"] == "Kitchen Spot"
    assert last_units["12"]["value"] == 0.8


def test_mqtt_worker():
    reader_q = queue.Queue()
    req_q = queue.Queue()
    log_q = queue.Queue()

    reader_q.put(
        {
            "1": {"name": "Hallway", "value": 0},
            "2": {"name": "Living Room", "value": 0.5},
        }
    )

    mock_client = MagicMock()
    loop_calls = 0

    def fake_loop(timeout):
        nonlocal loop_calls
        loop_calls += 1
        if loop_calls > 2:
            raise StopWorkerLoop()

    mock_client.loop.side_effect = fake_loop
    paho_client_stub.Client.return_value = mock_client

    with pytest.raises(StopWorkerLoop):
        server.mqtt_worker(reader_q, req_q, log_q, "127.0.0.1", 1883, "mqtt_u", "mqtt_p")

    mock_client.connect.assert_called_once_with("127.0.0.1", 1883, 60)
    mock_client.publish.assert_any_call(topic="casambi/light/1/status", payload="OFF")
    mock_client.publish.assert_any_call(topic="casambi/light/2/status", payload="ON")
    mock_client.publish.assert_any_call(topic="casambi/light/2/brightness", payload=128)
    mock_client.subscribe.assert_any_call("casambi/light/1/switch", qos=0)
    mock_client.subscribe.assert_any_call("casambi/light/1/brightness/set", qos=0)


@pytest.mark.parametrize(
    "topic,payload,expected_val",
    [
        ("casambi/light/7/switch", b"255", 1.0),
        ("casambi/light/7/switch", b"0", 0.0),
        ("casambi/light/7/switch", b"OFF", 0),
        ("casambi/light/7/switch", b"ON", 1),
        ("casambi/light/7/brightness/set", b"255", 1),
        ("casambi/light/7/brightness/set", b"0", 0),
        ("casambi/light/7/brightness/set", b"128", 0.5),
    ],
)
def test_on_message_handled(topic, payload, expected_val):
    req_q = queue.Queue()
    logger = logging.getLogger("test_worker")
    userdata = ([], req_q, logger)

    msg = MagicMock()
    msg.topic = topic
    msg.payload = payload
    msg.qos = 0

    server.on_message(MagicMock(), userdata, msg)
    queued = req_q.get_nowait()
    assert queued == [{"id": "7", "value": expected_val}]


def test_on_message_unhandled():
    req_q = queue.Queue()
    logger = logging.getLogger("test_worker")
    userdata = ([], req_q, logger)

    msg = MagicMock()
    msg.topic = "casambi/light/7/unknown"
    msg.payload = b"INVALID"
    msg.qos = 0

    server.on_message(MagicMock(), userdata, msg)
    assert req_q.empty()


def test_on_connect():
    mock_client = MagicMock()
    req_q = queue.Queue()
    logger = logging.getLogger("test_worker")
    userdata = (["casambi/light/1/switch", "casambi/light/1/brightness/set"], req_q, logger)

    server.on_connect(mock_client, userdata, None, 0)
    mock_client.subscribe.assert_any_call("casambi", qos=0)
    mock_client.subscribe.assert_any_call("casambi/light/1/switch", qos=0)
    mock_client.subscribe.assert_any_call("casambi/light/1/brightness/set", qos=0)


def test_listener_configurer_and_logger_worker():
    server.listener_configurer(verbose=True)
    assert logging.getLogger().level == logging.DEBUG
    server.listener_configurer(verbose=False)
    assert logging.getLogger().level == logging.INFO

    log_q = queue.Queue()
    record = logging.LogRecord(
        name="worker",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello",
        args=(),
        exc_info=None,
    )
    log_q.put(record)

    with patch.object(server, "sleep", side_effect=StopWorkerLoop):
        with pytest.raises(StopWorkerLoop):
            server.logger_worker(log_q, verbose=True)


def test_main():
    fake_cfg = {
        "api_key": "k",
        "email": "user@example.com",
        "network_password": "np",
        "user_password": "up",
        "mqtt_password": "mp",
        "mqtt_server": "127.0.0.1",
        "mqtt_server_port": 1883,
        "mqtt_user": "mu",
        "verbose": True,
    }
    with (
        patch.object(server, "parse_config", return_value=fake_cfg),
        patch.object(server.multiprocessing, "Queue", return_value=MagicMock()),
        patch.object(server.multiprocessing, "Process") as mock_proc,
    ):
        server.main()
        assert mock_proc.call_count == 3
        assert mock_proc.return_value.start.call_count == 3
