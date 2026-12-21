"""Test the cloud.iot module."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

from aiohttp import WSMsgType
import pytest

from hass_nabucasa import iot, iot_base
from hass_nabucasa.client import RemoteActivationNotAllowed


@pytest.fixture
def cloud_mock_iot(auth_cloud_mock):
    """Mock cloud class."""
    auth_cloud_mock.subscription_expired = False
    return auth_cloud_mock


def mock_handler_message(conn, mock_iot_client, msg):
    """Send a message to a handler."""
    handler_respond_set = asyncio.Event()

    messages = [
        msg,
        MagicMock(
            type=WSMsgType.CLOSE,
        ),
    ]

    async def receive_mock(_timeout):
        if len(messages) == 1:
            await handler_respond_set.wait()

        return messages.pop(0)

    mock_iot_client.receive = receive_mock
    mock_iot_client.send_json = AsyncMock(
        side_effect=lambda _: handler_respond_set.set(),
    )


@pytest.mark.parametrize(
    "message",
    (
        {
            "msgid": "test-msg-id",
            "handler": "test-handler",
            "payload": "test-payload",
        },
        {
            "msgid": "test-msg-id",
            "handler": "test-handler",
        },
    ),
)
async def test_cloud_calling_handler(mock_iot_client, cloud_mock_iot, message):
    """Test we call handle message with correct info."""
    conn = iot.CloudIoT(cloud_mock_iot)
    mock_handler_message(
        conn,
        mock_iot_client,
        MagicMock(
            type=WSMsgType.text,
            json=MagicMock(return_value=message),
        ),
    )

    mock_handler = AsyncMock(return_value="response")

    with patch.dict(iot.HANDLERS, {"test-handler": mock_handler}, clear=True):
        await conn.connect()

    # Check that we sent message to handler correctly
    assert len(mock_handler.mock_calls) == 1
    cloud, payload = mock_handler.mock_calls[0][1]

    assert cloud is cloud_mock_iot
    assert payload == message.get("payload")

    # Check that we forwarded response from handler to cloud
    assert len(mock_iot_client.send_json.mock_calls) == 1
    assert mock_iot_client.send_json.mock_calls[0][1][0] == {
        "msgid": "test-msg-id",
        "payload": "response",
    }

    # Verify events were published (connected and disconnected)
    assert cloud_mock_iot.events.publish.call_count == 2
    # First call: RelayerConnectedEvent
    first_event = cloud_mock_iot.events.publish.call_args_list[0][1]["event"]
    assert first_event.type == "relayer_connected"
    # Second call: RelayerDisconnectedEvent
    second_event = cloud_mock_iot.events.publish.call_args_list[1][1]["event"]
    assert second_event.type == "relayer_disconnected"
    assert second_event.reason is not None
    assert second_event.reason.clean is True


async def test_connection_msg_for_unknown_handler(mock_iot_client, cloud_mock_iot):
    """Test a msg for an unknown handler."""
    conn = iot.CloudIoT(cloud_mock_iot)
    mock_handler_message(
        conn,
        mock_iot_client,
        MagicMock(
            type=WSMsgType.text,
            json=MagicMock(
                return_value={
                    "msgid": "test-msg-id",
                    "handler": "non-existing-test-handler",
                    "payload": "test-payload",
                },
            ),
        ),
    )

    await conn.connect()

    # Check that we sent the correct error
    assert len(mock_iot_client.send_json.mock_calls) == 1
    assert mock_iot_client.send_json.mock_calls[0][1][0] == {
        "msgid": "test-msg-id",
        "error": "unknown-handler",
    }


async def test_connection_msg_for_handler_raising_handler_error(
    mock_iot_client,
    cloud_mock_iot,
):
    """Test we sent error when handler raises HandlerError exception."""
    conn = iot.CloudIoT(cloud_mock_iot)
    mock_handler_message(
        conn,
        mock_iot_client,
        MagicMock(
            type=WSMsgType.text,
            json=MagicMock(
                return_value={
                    "msgid": "test-msg-id",
                    "handler": "test-handler",
                    "payload": "test-payload",
                },
            ),
        ),
    )

    with patch.dict(
        iot.HANDLERS,
        {"test-handler": Mock(side_effect=iot.HandlerError("specific_error"))},
    ):
        await conn.connect()

    # Check that we sent the correct error
    assert len(mock_iot_client.send_json.mock_calls) == 1
    assert mock_iot_client.send_json.mock_calls[0][1][0] == {
        "msgid": "test-msg-id",
        "error": "specific_error",
    }


async def test_connection_msg_for_handler_raising(mock_iot_client, cloud_mock_iot):
    """Test we sent error when handler raises exception."""
    conn = iot.CloudIoT(cloud_mock_iot)
    mock_handler_message(
        conn,
        mock_iot_client,
        MagicMock(
            type=WSMsgType.text,
            json=MagicMock(
                return_value={
                    "msgid": "test-msg-id",
                    "handler": "test-handler",
                    "payload": "test-payload",
                },
            ),
        ),
    )

    with patch.dict(
        iot.HANDLERS,
        {"test-handler": Mock(side_effect=Exception("Broken"))},
    ):
        await conn.connect()

    # Check that we sent the correct error
    assert len(mock_iot_client.send_json.mock_calls) == 1
    assert mock_iot_client.send_json.mock_calls[0][1][0] == {
        "msgid": "test-msg-id",
        "error": "exception",
    }


async def test_handling_core_messages_logout(cloud_mock_iot):
    """Test handling core messages."""
    cloud_mock_iot.logout = AsyncMock()
    await iot.async_handle_cloud(
        cloud_mock_iot,
        {"action": "logout", "reason": "Logged in at two places."},
    )
    assert len(cloud_mock_iot.logout.mock_calls) == 1


async def test_handler_alexa(cloud_mock):
    """Test handler Alexa."""
    cloud_mock.client.mock_return.append({"test": 5})
    resp = await iot.async_handle_alexa(cloud_mock, {"test-discovery": True})

    assert len(cloud_mock.client.mock_alexa) == 1
    assert resp == {"test": 5}


async def test_handler_google(cloud_mock):
    """Test handler Google."""
    cloud_mock.client.mock_return.append({"test": 5})
    resp = await iot.async_handle_google_actions(cloud_mock, {"test-discovery": True})

    assert len(cloud_mock.client.mock_google) == 1
    assert resp == {"test": 5}


async def test_handler_webhook(cloud_mock):
    """Test handler Webhook."""
    cloud_mock.client.mock_return.append({"test": 5})
    resp = await iot.async_handle_webhook(cloud_mock, {"test-discovery": True})

    assert len(cloud_mock.client.mock_webhooks) == 1
    assert resp == {"test": 5}


async def test_handler_system(cloud_mock):
    """Test handler system."""
    cloud_mock.client.mock_return.append({"test": 5})
    resp = await iot.async_handle_system(cloud_mock, {"test-discovery": True})

    assert len(cloud_mock.client.mock_system) == 1
    assert resp == {"test": 5}


@pytest.mark.parametrize(
    ("remote_autostart", "warned"),
    [(False, True), (True, False)],
)
async def test_handler_remote_sni(cloud_mock, caplog, remote_autostart, warned):
    """Test handler Webhook, warning when it turns remote access on."""
    cloud_mock.client.prop_remote_autostart = remote_autostart
    assert not cloud_mock.client.pref_should_connect
    cloud_mock.remote.snitun_server = "1.1.1.1"
    resp = await iot.async_handle_remote_sni(cloud_mock, {"ip_address": "8.8.8.8"})

    assert cloud_mock.client.pref_should_connect
    assert resp == {"server": "1.1.1.1"}
    assert (
        "Turning remote access on, as requested remotely through Home Assistant Link"
        in caplog.text
    ) is warned


async def test_handler_remote_sni_not_allowed(cloud_mock, caplog):
    """Test the request is logged even when remote activation is refused."""
    cloud_mock.client.prop_remote_autostart = False
    cloud_mock.client.async_cloud_connect_update = AsyncMock(
        side_effect=RemoteActivationNotAllowed
    )

    with pytest.raises(RemoteActivationNotAllowed):
        await iot.async_handle_remote_sni(cloud_mock, {"ip_address": "8.8.8.8"})

    assert (
        "Turning remote access on, as requested remotely through Home Assistant Link"
        in caplog.text
    )


async def test_handler_remote_sni_action(cloud_mock):
    """Test connection info."""
    cloud_mock.client.mock_return.append({"test": 5})
    resp = await iot.async_handle_connection_info(cloud_mock, {})
    assert resp == {"test": 5}


async def test_send_message_no_answer(cloud_mock_iot):
    """Test sending a message that expects no answer."""
    cloud_iot = iot.CloudIoT(cloud_mock_iot)
    cloud_iot.state = iot_base.STATE_CONNECTED
    cloud_iot.client = MagicMock(send_json=AsyncMock())

    await cloud_iot.async_send_message("webhook", {"msg": "yo"}, expect_answer=False)
    assert not cloud_iot._response_handler
    assert len(cloud_iot.client.send_json.mock_calls) == 1
    msg = cloud_iot.client.send_json.mock_calls[0][1][0]
    assert msg["handler"] == "webhook"
    assert msg["payload"] == {"msg": "yo"}


async def test_send_message_answer(cloud_mock_iot):
    """Test sending a message that expects an answer."""
    cloud_iot = iot.CloudIoT(cloud_mock_iot)
    cloud_iot.state = iot_base.STATE_CONNECTED
    cloud_iot.client = MagicMock(send_json=AsyncMock())

    uuid = 5

    with patch("hass_nabucasa.iot.uuid.uuid4", return_value=MagicMock(hex=uuid)):
        send_task = asyncio.create_task(
            cloud_iot.async_send_message("webhook", {"msg": "yo"}),
        )
        await asyncio.sleep(0)

    assert len(cloud_iot.client.send_json.mock_calls) == 1
    assert len(cloud_iot._response_handler) == 1
    msg = cloud_iot.client.send_json.mock_calls[0][1][0]
    assert msg["handler"] == "webhook"
    assert msg["payload"] == {"msg": "yo"}

    cloud_iot._response_handler[uuid].set_result({"response": True})
    response = await send_task
    assert response == {"response": True}


async def test_handling_core_messages_user_notifcation(cloud_mock_iot):
    """Test handling core messages."""
    cloud_mock_iot.client.user_message = MagicMock()

    await iot.async_handle_cloud(
        cloud_mock_iot,
        {"action": "user_notification", "title": "Test", "message": "My message"},
    )
    assert len(cloud_mock_iot.client.user_message.mock_calls) == 1


async def test_handling_core_messages_critical_user_notifcation(cloud_mock_iot):
    """Test handling core messages."""
    cloud_mock_iot.client.user_message = MagicMock()

    await iot.async_handle_cloud(
        cloud_mock_iot,
        {
            "action": "critical_user_notification",
            "title": "Test",
            "message": "My message",
        },
    )
    assert len(cloud_mock_iot.client.user_message.mock_calls) == 1


async def test_handling_core_messages_remote_disconnect(cloud_mock_iot):
    """Test handling core messages."""
    cloud_mock_iot.remote.disconnect = AsyncMock()

    await iot.async_handle_cloud(
        cloud_mock_iot,
        {"action": "disconnect_remote"},
    )
    assert len(cloud_mock_iot.remote.disconnect.mock_calls) == 1


@pytest.mark.parametrize(
    ("remote_autostart", "is_connected", "payload", "expected_calls", "warning"),
    [
        pytest.param(
            True,
            False,
            {},
            [call.connect()],
            "Connecting remote access",
            id="connect",
        ),
        pytest.param(True, True, {}, [], None, id="already_connected"),
        pytest.param(
            True,
            True,
            {"force_reconnect": True},
            [call.disconnect(clear_snitun_token=True), call.connect()],
            "Reconnecting remote access",
            id="force_reconnect",
        ),
        pytest.param(False, False, {}, [], None, id="remote_off"),
        pytest.param(
            False,
            True,
            {"force_reconnect": True},
            [],
            None,
            id="remote_off_force_reconnect",
        ),
    ],
)
async def test_handling_core_messages_connect_remote(
    cloud_mock_iot,
    caplog,
    remote_autostart,
    is_connected,
    payload,
    expected_calls,
    warning,
):
    """Test connecting remote only when the user has remote access enabled."""
    remote = Mock(
        connect=AsyncMock(), disconnect=AsyncMock(), is_connected=is_connected
    )
    cloud_mock_iot.remote = remote
    cloud_mock_iot.client.prop_remote_autostart = remote_autostart

    await iot.async_handle_cloud(
        cloud_mock_iot,
        {"action": "connect_remote", **payload},
    )
    assert remote.mock_calls == expected_calls
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
    ]
    assert warnings == (
        [f"{warning}, as requested remotely through Home Assistant Link"]
        if warning
        else []
    )


async def test_handling_core_messages_connect_remote_turned_off_disconnecting(
    cloud_mock_iot,
):
    """Test a forced reconnect is skipped if remote is turned off meanwhile."""
    cloud_mock_iot.client.prop_remote_autostart = True

    async def _turn_off(**kwargs):
        cloud_mock_iot.client.prop_remote_autostart = False

    remote = Mock(
        connect=AsyncMock(),
        disconnect=AsyncMock(side_effect=_turn_off),
        is_connected=True,
    )
    cloud_mock_iot.remote = remote

    await iot.async_handle_cloud(
        cloud_mock_iot,
        {"action": "connect_remote", "force_reconnect": True},
    )

    assert remote.mock_calls == [call.disconnect(clear_snitun_token=True)]


@pytest.mark.parametrize(
    ("extra_payload", "expected_severity", "unknown_severity_logged"),
    [
        ({}, "warning", False),
        ({"severity": "critical"}, "critical", False),
        ({"severity": "error"}, "error", False),
        ({"severity": "warning"}, "warning", False),
        ({"severity": "urgent"}, "warning", True),
    ],
)
async def test_handling_core_messages_create_repair_issue(
    cloud_mock_iot,
    caplog: pytest.LogCaptureFixture,
    extra_payload: dict[str, str],
    expected_severity: str,
    unknown_severity_logged: bool,
):
    """Test creating a repair issue with the text and severity from the cloud."""
    cloud_mock_iot.client.async_create_repair_issue = AsyncMock()
    cloud_mock_iot.client.prop_remote_autostart = True

    await iot.async_handle_cloud(
        cloud_mock_iot,
        {
            "action": "create_repair_issue",
            "identifier": "insecure_version",
            "title": "Update Home Assistant",
            "body": "This version is insecure.",
            **extra_payload,
        },
    )
    cloud_mock_iot.client.async_create_repair_issue.assert_awaited_once_with(
        identifier="insecure_version",
        translation_key="cloud_message",
        placeholders={
            "title": "Update Home Assistant",
            "body": "This version is insecure.",
        },
        severity=expected_severity,
    )
    assert (
        "Received unknown repair issue severity: urgent" in caplog.text
    ) is unknown_severity_logged


async def test_handling_core_messages_create_repair_issue_remote_disabled(
    cloud_mock_iot,
):
    """Test that no repair issue is created when remote access is turned off."""
    cloud_mock_iot.client.async_create_repair_issue = AsyncMock()
    cloud_mock_iot.client.prop_remote_autostart = False

    await iot.async_handle_cloud(
        cloud_mock_iot,
        {
            "action": "create_repair_issue",
            "identifier": "insecure_version",
            "title": "Update Home Assistant",
            "body": "This version is insecure.",
        },
    )
    cloud_mock_iot.client.async_create_repair_issue.assert_not_awaited()


async def test_handling_core_messages_delete_repair_issue(cloud_mock_iot):
    """Test deleting a repair issue."""
    cloud_mock_iot.client.async_delete_repair_issue = AsyncMock()

    await iot.async_handle_cloud(
        cloud_mock_iot,
        {"action": "delete_repair_issue", "identifier": "insecure_version"},
    )
    cloud_mock_iot.client.async_delete_repair_issue.assert_awaited_once_with(
        "insecure_version"
    )


async def test_handling_core_messages_reboot_host(cloud_mock_iot):
    """Test handling the reboot host message."""
    cloud_mock_iot.client.async_reboot_host = AsyncMock(
        return_value={"result": "requested"}
    )

    response = await iot.async_handle_cloud(
        cloud_mock_iot,
        {"action": "reboot_host"},
    )
    assert len(cloud_mock_iot.client.async_reboot_host.mock_calls) == 1
    assert response == {"result": "requested"}


@pytest.mark.parametrize(
    ("payload", "backup"),
    [({}, True), ({"backup": True}, True), ({"backup": False}, False)],
)
async def test_handling_core_messages_update_core(cloud_mock_iot, payload, backup):
    """Test handling the update core message."""
    cloud_mock_iot.client.async_update_core = AsyncMock(
        return_value={"result": "updating"}
    )

    response = await iot.async_handle_cloud(
        cloud_mock_iot,
        {"action": "update_core", **payload},
    )
    cloud_mock_iot.client.async_update_core.assert_awaited_once_with(backup=backup)
    assert response == {"result": "updating"}


async def test_handling_core_messages_evaluate_remote_security(cloud_mock_iot, caplog):
    """Test handling core messages."""
    cloud_mock_iot.remote.connect = AsyncMock()
    cloud_mock_iot.remote.disconnect = AsyncMock()

    with patch("hass_nabucasa.iot.random.randint", return_value=0):
        await iot.async_handle_cloud(
            cloud_mock_iot,
            {"action": "evaluate_remote_security"},
        )
        await asyncio.sleep(0.1)

    assert cloud_mock_iot.remote.disconnect.call_count == 1
    assert cloud_mock_iot.remote.disconnect.call_args == call(clear_snitun_token=True)
    assert cloud_mock_iot.remote.connect.call_count == 1
    assert (
        "Reconnecting remote access, as requested remotely through Home Assistant Link"
        in caplog.text
    )


async def test_handling_core_messages_evaluate_remote_security_remote_off(
    cloud_mock_iot, caplog
):
    """Test the remote security evaluation does not turn remote access on."""
    cloud_mock_iot.client.prop_remote_autostart = False
    cloud_mock_iot.remote.connect = AsyncMock()
    cloud_mock_iot.remote.disconnect = AsyncMock()

    with patch("hass_nabucasa.iot.random.randint", return_value=0):
        await iot.async_handle_cloud(
            cloud_mock_iot,
            {"action": "evaluate_remote_security"},
        )
        await asyncio.sleep(0.1)

    cloud_mock_iot.remote.disconnect.assert_not_called()
    cloud_mock_iot.remote.connect.assert_not_called()
    assert "Reconnecting remote access" not in caplog.text


async def test_handling_core_messages_evaluate_remote_security_turned_off(
    cloud_mock_iot, caplog
):
    """Test the reconnect is skipped when remote access is turned off meanwhile."""
    cloud_mock_iot.client.prop_remote_autostart = True
    cloud_mock_iot.remote.connect = AsyncMock()
    cloud_mock_iot.remote.disconnect = AsyncMock()

    with patch("hass_nabucasa.iot.random.randint", return_value=0):
        await iot.async_handle_cloud(
            cloud_mock_iot,
            {"action": "evaluate_remote_security"},
        )
        # The reconnect task has not started yet, so this happens during the wait.
        cloud_mock_iot.client.prop_remote_autostart = False
        await asyncio.sleep(0.1)

    cloud_mock_iot.remote.disconnect.assert_not_called()
    cloud_mock_iot.remote.connect.assert_not_called()
    assert "Reconnecting remote access" not in caplog.text


async def test_handling_core_messages_evaluate_remote_security_turned_off_disconnecting(
    cloud_mock_iot,
):
    """Test the reconnect is skipped if remote is turned off while disconnecting."""
    cloud_mock_iot.client.prop_remote_autostart = True

    async def _turn_off(**kwargs):
        cloud_mock_iot.client.prop_remote_autostart = False

    cloud_mock_iot.remote.connect = AsyncMock()
    cloud_mock_iot.remote.disconnect = AsyncMock(side_effect=_turn_off)

    with patch("hass_nabucasa.iot.random.randint", return_value=0):
        await iot.async_handle_cloud(
            cloud_mock_iot,
            {"action": "evaluate_remote_security"},
        )
        await asyncio.sleep(0.1)

    cloud_mock_iot.remote.disconnect.assert_awaited_once_with(clear_snitun_token=True)
    cloud_mock_iot.remote.connect.assert_not_called()
