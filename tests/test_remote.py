"""Test remote sni handler."""

import asyncio
from collections.abc import AsyncGenerator, Generator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from socket import gaierror
from ssl import CERT_NONE, CERT_REQUIRED, PROTOCOL_TLS_CLIENT, SSLContext, SSLError
from typing import Any
from unittest.mock import Mock, patch

from acme import client, messages
import aiohttp
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import pytest
from requests.exceptions import RequestException
from snitun.utils import DEFAULT_PROTOCOL_VERSION
from syrupy import SnapshotAssertion

from hass_nabucasa import Cloud, const, utils
from hass_nabucasa.accounts_api import AccountsApiError
from hass_nabucasa.acme import (
    AcmeChallengeError,
    AcmeClientError,
    AcmeHandler,
    AcmeJWSVerificationError,
    AcmeNabuCasaError,
)
from hass_nabucasa.api import CloudApiNonRetryableError
from hass_nabucasa.const import (
    DISPATCH_CERTIFICATE_STATUS,
    DISPATCH_REMOTE_BACKEND_DOWN,
    DISPATCH_REMOTE_BACKEND_UP,
    DISPATCH_REMOTE_CONNECT,
    DISPATCH_REMOTE_DISCONNECT,
    CertificateStatus,
)
from hass_nabucasa.remote import (
    CertificateRenewalStatus,
    RemoteCertificateError,
    RemoteClientCertificateError,
    RemoteUI,
    SubscriptionExpired,
    default_renewal_time,
    is_cloud_request,
    renewal_escalation_time,
)
from hass_nabucasa.utils import utcnow
from tests.common import extract_log_messages
from tests.utils.aiohttp import AiohttpClientMocker

from .common import MockAcme, MockSnitun

# pylint: disable=protected-access

# Captured before the autouse ignore_context fixture patches it.
CREATE_CONTEXT = RemoteUI._create_context


@pytest.fixture
def mock_timing() -> Generator[None]:
    """Mock timing functions for remote tests."""
    original_sleep = asyncio.sleep

    async def mock_sleep(seconds: float) -> None:
        """Mock sleep that only sleeps for very short time."""
        await original_sleep(0.001)

    with (
        patch("hass_nabucasa.utils.next_midnight", return_value=0),
        patch("random.randint", return_value=0),
        patch("hass_nabucasa.remote.random.randint", return_value=0),
        patch("hass_nabucasa.remote.asyncio.sleep", side_effect=mock_sleep),
    ):
        yield


@pytest.fixture(autouse=True)
def ignore_context() -> Generator[Mock]:
    """Ignore ssl context."""
    with patch(
        "hass_nabucasa.remote.RemoteUI._create_context",
        return_value=None,
    ) as context:
        yield context


@pytest.fixture
def acme_mock() -> Generator[MockAcme]:
    """Mock ACME client."""
    with patch("hass_nabucasa.remote.AcmeHandler", new_callable=MockAcme) as acme:
        yield acme


@pytest.fixture
def valid_acme_mock(acme_mock: MockAcme) -> MockAcme:
    """Mock ACME client with valid cert."""
    acme_mock.common_name = "test.dui.nabu.casa"
    acme_mock.alternative_names = ["test.dui.nabu.casa"]
    acme_mock.expire_date = utcnow() + timedelta(days=60)
    return acme_mock


@pytest.fixture
async def snitun_mock() -> AsyncGenerator[MockSnitun]:
    """Mock ACME client."""
    with patch("hass_nabucasa.remote.SniTunClientAioHttp", MockSnitun()) as snitun:
        yield snitun


@pytest.fixture(autouse=True)
def mock_ping_targets(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
) -> None:
    """Mock ping targets endpoint to return no targets by default."""
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/remote_ping_targets",
        json={"targets": [], "timeout": 5000, "count": 1},
    )


@pytest.fixture(autouse=True)
def mock_resolve_ping_privileges() -> Generator[Mock]:
    """Resolve ping privileges without touching the socket layer."""
    with patch(
        "hass_nabucasa.remote.utils.async_resolve_ping_privileges",
        side_effect=lambda *, privileged: privileged,
    ) as resolve:
        yield resolve


async def test_load_backend_exists_cert(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
) -> None:
    """Initialize backend."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    assert cloud.remote.certificate_status is None

    assert not cloud.remote.is_connected
    await cloud.remote.start()
    await cloud.remote._info_loaded.wait()
    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    assert cloud.remote.instance_domain == "test.dui.nabu.casa"

    assert not valid_acme_mock.call_issue
    assert valid_acme_mock.init_args == (
        cloud,
        "test.dui.nabu.casa",
        [],
        "test@nabucasa.inc",
    )
    assert valid_acme_mock.call_hardening
    assert snitun_mock.call_start
    assert snitun_mock.init_args == (cloud.client.aiohttp_runner, None)
    assert snitun_mock.init_kwarg == {
        "snitun_server": "rest-remote.nabu.casa",
        "snitun_port": 443,
    }

    assert snitun_mock.start_access_list is None

    await asyncio.sleep(0.1)
    assert snitun_mock.call_connect
    assert snitun_mock.connect_args[0] == b"test-token"
    assert snitun_mock.connect_args[3] == 400
    # No protocol_version in the token response -> library default
    assert snitun_mock.connect_kwargs["protocol_version"] == DEFAULT_PROTOCOL_VERSION
    assert cloud.remote.is_connected

    assert cloud.remote._acme_task
    assert cloud.remote._reconnect_task

    # Check that certificate status updates were dispatched
    certificate_dispatches = [
        call
        for call in cloud.client.mock_dispatcher
        if call[0] == DISPATCH_CERTIFICATE_STATUS
    ]
    # Should have certificate status updates
    assert len(certificate_dispatches) >= 1

    # Check that backend and connection dispatches happened
    backend_dispatches = [
        call
        for call in cloud.client.mock_dispatcher
        if call[0] in (DISPATCH_REMOTE_BACKEND_UP, DISPATCH_REMOTE_CONNECT)
    ]
    assert any(call[0] == DISPATCH_REMOTE_BACKEND_UP for call in backend_dispatches)
    assert any(call[0] == DISPATCH_REMOTE_CONNECT for call in backend_dispatches)

    await cloud.remote.stop()
    await asyncio.sleep(0.1)

    assert not cloud.remote._acme_task
    assert cloud.remote.certificate_status == CertificateStatus.READY


async def test_load_backend_with_protocol_version(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
) -> None:
    """Connect uses the protocol_version provided by the token response."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
            "protocol_version": 2,
        },
    )

    await cloud.remote.start()
    await cloud.remote._info_loaded.wait()
    await asyncio.sleep(0.1)

    assert snitun_mock.call_connect
    assert snitun_mock.connect_kwargs["protocol_version"] == 2

    await cloud.remote.stop()
    await asyncio.sleep(0.1)


async def test_load_backend_not_exists_cert(
    cloud: Cloud,
    acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
) -> None:
    """Initialize backend."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    acme_mock.set_false()
    await cloud.remote.start()
    await asyncio.sleep(0.1)

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    assert acme_mock.call_issue
    assert acme_mock.init_args == (
        cloud,
        "test.dui.nabu.casa",
        [],
        "test@nabucasa.inc",
    )
    assert acme_mock.call_hardening
    assert snitun_mock.call_start
    assert snitun_mock.init_args == (cloud.client.aiohttp_runner, None)
    assert snitun_mock.init_kwarg == {
        "snitun_server": "rest-remote.nabu.casa",
        "snitun_port": 443,
    }

    assert snitun_mock.call_connect
    assert snitun_mock.connect_args[0] == b"test-token"
    assert snitun_mock.connect_args[3] == 400

    assert cloud.remote._acme_task
    assert cloud.remote._reconnect_task

    await cloud.remote.stop()
    await asyncio.sleep(0.1)

    assert not cloud.remote._acme_task


async def test_load_and_unload_backend(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Initialize backend."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    await cloud.remote.start()
    await asyncio.sleep(0.1)

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    assert not valid_acme_mock.call_issue
    assert valid_acme_mock.init_args == (
        cloud,
        "test.dui.nabu.casa",
        [],
        "test@nabucasa.inc",
    )
    assert valid_acme_mock.call_hardening
    assert snitun_mock.call_start
    assert not snitun_mock.call_stop
    assert snitun_mock.init_args == (cloud.client.aiohttp_runner, None)
    assert snitun_mock.init_kwarg == {
        "snitun_server": "rest-remote.nabu.casa",
        "snitun_port": 443,
    }

    assert cloud.remote._acme_task
    assert cloud.remote._reconnect_task

    await cloud.remote.stop()
    await asyncio.sleep(0.1)

    assert snitun_mock.call_stop

    assert not cloud.remote._acme_task
    assert not cloud.remote._reconnect_task

    assert cloud.client.mock_dispatcher[-1][0] == DISPATCH_REMOTE_BACKEND_DOWN


async def test_load_backend_exists_wrong_cert(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Initialize backend."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
            "alias": ["example.com"],
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    aioclient_mock.post(
        f"https://{cloud.api_server}/account/instance/resolve_dns_cname",
        json=[
            "test.dui.nabu.casa",
            "_acme-challenge.test.dui.nabu.casa",
        ],
    )

    valid_acme_mock.common_name = "test.dui.nabu.casa"
    valid_acme_mock.alternative_names = ["test.dui.nabu.casa"]
    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    assert valid_acme_mock.call_reset
    assert valid_acme_mock.init_args == (
        cloud,
        "test.dui.nabu.casa",
        ["example.com"],
        "test@nabucasa.inc",
    )
    assert valid_acme_mock.call_hardening
    assert snitun_mock.call_start
    assert snitun_mock.init_args == (cloud.client.aiohttp_runner, None)
    assert snitun_mock.init_kwarg == {
        "snitun_server": "rest-remote.nabu.casa",
        "snitun_port": 443,
    }

    assert snitun_mock.call_connect
    assert snitun_mock.connect_args[0] == b"test-token"
    assert snitun_mock.connect_args[3] == 400

    await cloud.remote.disconnect()
    await asyncio.sleep(0.1)

    assert snitun_mock.call_disconnect


async def test_call_disconnect(
    cloud: Cloud,
    acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Initialize backend."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    assert not cloud.remote.is_connected
    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)
    assert cloud.remote.is_connected

    await cloud.remote.disconnect()
    assert snitun_mock.call_disconnect
    assert not cloud.remote.is_connected
    assert cloud.remote._token
    assert cloud.client.mock_dispatcher[-1][0] == DISPATCH_REMOTE_DISCONNECT


async def test_load_backend_no_autostart(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Initialize backend."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    cloud.client.prop_remote_autostart = False
    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    assert not valid_acme_mock.call_issue
    assert valid_acme_mock.call_hardening
    assert snitun_mock.call_start

    assert not snitun_mock.call_connect

    await cloud.remote.connect()

    assert snitun_mock.call_connect
    assert snitun_mock.connect_args[0] == b"test-token"
    assert snitun_mock.connect_args[3] == 400
    assert cloud.client.mock_dispatcher[-1][0] == DISPATCH_REMOTE_CONNECT

    await cloud.remote.disconnect()
    await asyncio.sleep(0.1)

    assert snitun_mock.call_disconnect


async def test_connect_marks_tunnel_tasks_as_cloud_requests(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Test tunnel tasks are cloud requests when connecting outside the backend."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    cloud.client.prop_remote_autostart = False
    await asyncio.create_task(cloud.remote.load_backend())
    await asyncio.sleep(0.1)
    assert not snitun_mock.call_connect

    tunnel_task_flags: list[bool] = []
    original_connect = snitun_mock.connect

    async def connect_spawning_tunnel_task(*args: Any, **kwargs: Any) -> None:
        async def tunnel_task() -> None:
            tunnel_task_flags.append(is_cloud_request.get())

        await asyncio.create_task(tunnel_task())
        await original_connect(*args, **kwargs)

    snitun_mock.connect = connect_spawning_tunnel_task

    assert not is_cloud_request.get()
    await cloud.remote.connect()

    assert snitun_mock.call_connect
    assert tunnel_task_flags == [True]
    assert not is_cloud_request.get()

    await cloud.remote.disconnect()
    await asyncio.sleep(0.1)


async def test_get_certificate_details(
    cloud: Cloud,
    acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Initialize backend."""
    valid = utcnow() + timedelta(days=1)

    assert cloud.remote.certificate is None

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    cloud.client.prop_remote_autostart = False
    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)
    assert cloud.remote.certificate is None

    acme_mock.common_name = "test"
    acme_mock.alternative_names = ["test"]
    acme_mock.expire_date = valid
    acme_mock.fingerprint = "ffff"

    certificate = cloud.remote.certificate
    assert certificate.common_name == "test"
    assert certificate.alternative_names == ["test"]
    assert certificate.expire_date == valid
    assert certificate.fingerprint == "ffff"


async def test_certificate_task_no_backend(
    cloud: Cloud,
    acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Initialize backend."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    acme_mock.expire_date = valid

    with (
        patch("hass_nabucasa.utils.next_midnight", return_value=0),
        patch("random.randint", return_value=0),
    ):
        acme_task = cloud.remote._acme_task = asyncio.create_task(
            cloud.remote._certificate_handler(),
        )
        await asyncio.sleep(0.1)
        assert acme_mock.call_issue
        assert snitun_mock.call_start

        await cloud.remote.stop()
        await asyncio.sleep(0.1)

        assert acme_task.done()


async def test_certificate_task_renew_cert(
    cloud: Cloud,
    acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Initialize backend."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    acme_mock.expire_date = utcnow() + timedelta(days=-40)

    with (
        patch("hass_nabucasa.utils.next_midnight", return_value=0),
        patch("random.randint", return_value=0),
    ):
        acme_task = cloud.remote._acme_task = asyncio.create_task(
            cloud.remote._certificate_handler(),
        )

        await cloud.remote.load_backend()
        await asyncio.sleep(0.1)
        assert acme_mock.call_issue

        await cloud.remote.stop()
        await asyncio.sleep(0.1)

        assert acme_task.done()


async def test_refresh_token_no_sub(cloud: Cloud, mock_timing: None) -> None:
    """Test that we rais SubscriptionExpired if expired sub."""
    with (
        patch.object(
            type(cloud),
            "subscription_expired",
            new_callable=lambda: property(lambda _: True),
        ),
        pytest.raises(SubscriptionExpired),
    ):
        await cloud.remote._refresh_snitun_token()


async def test_load_connect_insecure(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
    mock_timing: None,
) -> None:
    """Initialize backend."""
    valid = utcnow() + timedelta(days=1)

    # Mock the error response via aioclient_mock instead

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
        status=409,
    )

    cloud.client.prop_remote_autostart = True
    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    assert not valid_acme_mock.call_issue
    assert valid_acme_mock.call_hardening
    assert snitun_mock.call_start

    assert not snitun_mock.call_connect

    assert not snitun_mock.call_connect
    assert cloud.client.mock_dispatcher[-1][0] == DISPATCH_REMOTE_BACKEND_UP

    assert snapshot == extract_log_messages(caplog)


async def test_load_connect_forbidden(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
    mock_timing: None,
) -> None:
    """Initialize backend."""
    # Mock the error response via aioclient_mock instead

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "message": "lorem_ipsum",
        },
        status=403,
        headers={"content-type": "application/json; charset=utf-8"},
    )

    cloud.client.prop_remote_autostart = True
    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    assert not valid_acme_mock.call_issue
    assert valid_acme_mock.call_hardening
    assert snitun_mock.call_start
    assert not snitun_mock.call_connect

    assert snapshot == extract_log_messages(caplog)


async def test_call_disconnect_clean_token(
    cloud: Cloud,
    acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Initialize backend."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    assert not cloud.remote.is_connected
    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)
    assert cloud.remote.is_connected
    assert cloud.remote._token

    await cloud.remote.disconnect(clear_snitun_token=True)
    assert snitun_mock.call_disconnect
    assert not cloud.remote.is_connected
    assert cloud.remote._token is None
    assert cloud.client.mock_dispatcher[-1][0] == DISPATCH_REMOTE_DISCONNECT


async def test_recreating_old_certificate_with_bad_dns_config(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
    mock_timing: None,
) -> None:
    """Test recreating old certificate with bad DNS config for alias."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
            "alias": ["example.com"],
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/account/instance/resolve_dns_cname",
        json=["test.dui.nabu.casa"],
    )

    valid_acme_mock.common_name = "test.dui.nabu.casa"
    valid_acme_mock.alternative_names = ["test.dui.nabu.casa", "example.com"]
    valid_acme_mock.expire_date = utils.utcnow() + timedelta(days=17)
    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    assert valid_acme_mock.call_reset
    assert valid_acme_mock.init_args == (
        cloud,
        "test.dui.nabu.casa",
        [],
        "test@nabucasa.inc",
    )
    assert valid_acme_mock.call_hardening
    assert snitun_mock.call_start
    assert snitun_mock.init_args == (cloud.client.aiohttp_runner, None)
    assert snitun_mock.init_kwarg == {
        "snitun_server": "rest-remote.nabu.casa",
        "snitun_port": 443,
    }

    assert snapshot == cloud.client.mock_repairs

    assert snitun_mock.call_connect
    assert snitun_mock.connect_args[0] == b"test-token"
    assert snitun_mock.connect_args[3] == 400

    await cloud.remote.disconnect()
    await asyncio.sleep(0.1)

    assert snitun_mock.call_disconnect


@pytest.mark.parametrize(
    "exception",
    (
        AccountsApiError("DNS resolution failed"),
        aiohttp.ClientError("DNS resolution failed"),
        TimeoutError(),
    ),
)
async def test_warn_about_bad_dns_config_for_old_certificate(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
    mock_timing: None,
    exception: Exception,
) -> None:
    """Test warn about old certificate with bad DNS config for alias."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
            "alias": ["example.com"],
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/account/instance/resolve_dns_cname",
        exc=exception,
    )

    valid_acme_mock.common_name = "test.dui.nabu.casa"
    valid_acme_mock.alternative_names = ["test.dui.nabu.casa", "example.com"]
    valid_acme_mock.expire_date = utils.utcnow() + timedelta(days=25)
    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    assert not valid_acme_mock.call_reset
    assert snitun_mock.call_start
    assert snitun_mock.init_args == (cloud.client.aiohttp_runner, None)
    assert snitun_mock.init_kwarg == {
        "snitun_server": "rest-remote.nabu.casa",
        "snitun_port": 443,
    }

    assert snapshot == cloud.client.mock_repairs

    assert snitun_mock.call_connect
    assert snitun_mock.connect_args[0] == b"test-token"
    assert snitun_mock.connect_args[3] == 400

    await cloud.remote.disconnect()
    await asyncio.sleep(0.1)

    assert snitun_mock.call_disconnect


async def test_regeneration_without_warning_for_good_dns_config(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    snapshot: SnapshotAssertion,
    mock_timing: None,
) -> None:
    """Test no warning for good dns config."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
            "alias": ["example.com"],
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/account/instance/resolve_dns_cname",
        json=[
            "test.dui.nabu.casa",
            "_acme-challenge.test.dui.nabu.casa",
        ],
    )

    valid_acme_mock.common_name = "test.dui.nabu.casa"
    valid_acme_mock.alternative_names = ["test.dui.nabu.casa", "example.com"]
    valid_acme_mock.expire_date = utils.utcnow() + timedelta(days=25)
    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    assert not valid_acme_mock.call_reset
    assert not valid_acme_mock.call_issue
    assert snitun_mock.call_start
    assert snitun_mock.init_args == (cloud.client.aiohttp_runner, None)
    assert snitun_mock.init_kwarg == {
        "snitun_server": "rest-remote.nabu.casa",
        "snitun_port": 443,
    }

    assert snapshot == cloud.client.mock_repairs

    assert snitun_mock.call_connect
    assert snitun_mock.connect_args[0] == b"test-token"
    assert snitun_mock.connect_args[3] == 400

    await cloud.remote.disconnect()
    await asyncio.sleep(0.1)

    assert snitun_mock.call_disconnect


@pytest.mark.parametrize(
    ("json_error", "should_reset"),
    (
        (
            {
                "type": "urn:ietf:params:acme:error:malformed",
                "detail": "JWS verification error",
            },
            True,
        ),
        (
            {
                "type": "urn:ietf:params:acme:error:malformed",
                "detail": "Unable to validate JWS",
            },
            True,
        ),
        (
            {
                "type": "urn:ietf:params:acme:error:malformed",
                "detail": "Unable to validate JWS :: Invalid Content-Type header on",
            },
            True,
        ),
        (
            {
                "type": "urn:ietf:params:acme:error:malformed",
                "detail": "Some other malformed reason",
            },
            False,
        ),
        (
            {
                "type": "about:blank",
                "detail": "Boom",
            },
            False,
        ),
    ),
)
async def test_acme_client_new_order_errors(
    cloud: Cloud,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    json_error: dict[str, str],
    should_reset: bool,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
    mock_timing: None,
) -> None:
    """Initialize backend."""

    class _MockAcmeClient(client.ClientV2):
        def __init__(self) -> None:
            pass

        def new_order(self, _: Any) -> None:
            raise messages.Error.from_json(json_error)

    class _MockAcme(AcmeHandler):
        call_reset: bool = False
        # cloud instance passed via constructor

        @property
        def certificate_available(self) -> bool:
            return True

        @property
        def alternative_names(self) -> list[str]:
            return ["test.dui.nabu.casa"]

        def _generate_csr(self) -> bytes:
            return b""

        def _create_client(self) -> None:
            self._acme_client = _MockAcmeClient()

        async def reset_acme(self) -> None:
            self.call_reset = True

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )

    with patch(
        "hass_nabucasa.remote.AcmeHandler",
        return_value=_MockAcme(
            cloud,
            "test.dui.nabu.casa",
            [],
            "test@nabucasa.inc",
            Mock(),
            additional_domains=[],
        ),
    ):
        assert cloud.remote._certificate_status is None
        with pytest.raises(RemoteCertificateError):
            await cloud.remote.load_backend()

    await asyncio.sleep(0.1)
    assert cloud.remote._acme.call_reset == should_reset
    assert cloud.remote._certificate_status is CertificateStatus.INITIAL_CERT_ERROR

    assert snapshot == extract_log_messages(caplog)

    await cloud.remote.stop()


@pytest.mark.parametrize(
    ("json_error", "should_reset"),
    (
        (
            {
                "type": "urn:ietf:params:acme:error:malformed",
                "detail": "JWS verification error",
            },
            True,
        ),
        (
            {
                "type": "urn:ietf:params:acme:error:malformed",
                "detail": "Unable to validate JWS",
            },
            True,
        ),
        (
            {
                "type": "urn:ietf:params:acme:error:malformed",
                "detail": "Unable to validate JWS :: Invalid Content-Type header on",
            },
            True,
        ),
        (
            {
                "type": "urn:ietf:params:acme:error:malformed",
                "detail": "Some other malformed reason",
            },
            False,
        ),
        (
            {
                "type": "about:blank",
                "detail": "Boom",
            },
            False,
        ),
    ),
)
async def test_acme_client_create_client_jws_errors(
    cloud: Cloud,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    json_error: dict[str, str],
    should_reset: bool,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
    mock_timing: None,
) -> None:
    """Test ACME client creation JWS error handling."""

    class _MockAcmeClient(client.ClientV2):
        def __init__(self) -> None:
            pass

        @classmethod
        def get_directory(cls, *_: Any, **_kwargs: Any) -> None:
            raise messages.Error.from_json(json_error)

    class _MockAcme(AcmeHandler):
        call_reset: bool = False
        # cloud instance passed via constructor

        @property
        def certificate_available(self) -> bool:
            return True

        @property
        def alternative_names(self) -> list[str]:
            return ["test.dui.nabu.casa"]

        def _load_account_key(self) -> None:
            self._account_jwk = Mock()

        def _create_client(self) -> None:
            with patch("hass_nabucasa.acme.client.ClientV2", _MockAcmeClient):
                super()._create_client()

        async def reset_acme(self) -> None:
            self.call_reset = True

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )

    with patch(
        "hass_nabucasa.remote.AcmeHandler",
        return_value=_MockAcme(
            cloud,
            "test.dui.nabu.casa",
            [],
            "test@nabucasa.inc",
            Mock(),
            additional_domains=[],
        ),
    ):
        assert cloud.remote._certificate_status is None
        with pytest.raises(RemoteCertificateError):
            await cloud.remote.load_backend()

    await asyncio.sleep(0.1)
    assert cloud.remote._acme.call_reset == should_reset
    assert cloud.remote._certificate_status is CertificateStatus.INITIAL_CERT_ERROR

    assert snapshot == extract_log_messages(caplog)

    await cloud.remote.stop()


def _ssl_error(reason: str) -> SSLError:
    err = SSLError()
    err.reason = reason
    return err


@pytest.mark.parametrize(
    ("error", "should_reset"),
    (
        (_ssl_error("KEY_VALUES_MISMATCH"), True),
        (_ssl_error("Boom"), False),
        (FileNotFoundError(2, "No such file or directory"), True),
    ),
    ids=("ssl_key_values_mismatch", "ssl_other", "file_not_found"),
)
async def test_context_error_handling(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    error: Exception,
    should_reset: bool,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
    mock_timing: None,
) -> None:
    """Test that we reset if we hit an error that requires resetting."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )

    # Patch _create_context to raise the error directly
    with patch.object(cloud.remote, "_create_context", side_effect=error):
        assert cloud.remote._certificate_status is None
        await cloud.remote.load_backend()

        await asyncio.sleep(0.1)
        assert cloud.remote._acme.call_reset == should_reset
        assert cloud.remote._certificate_status is CertificateStatus.SSL_CONTEXT_ERROR

        assert snapshot == extract_log_messages(caplog)

    await cloud.remote.stop()


async def test_certificate_status_dispatcher(cloud: Cloud) -> None:
    """Test certificate status dispatcher functionality."""
    # Test status update dispatching
    cloud.remote._update_certificate_status(CertificateStatus.LOADING)

    # Check that dispatcher was called
    assert len(cloud.client.mock_dispatcher) == 1
    assert cloud.client.mock_dispatcher[0] == (
        DISPATCH_CERTIFICATE_STATUS,
        CertificateStatus.LOADING,
    )

    # Test second status update
    cloud.remote._update_certificate_status(CertificateStatus.ERROR)

    assert len(cloud.client.mock_dispatcher) == 2
    assert cloud.client.mock_dispatcher[1] == (
        DISPATCH_CERTIFICATE_STATUS,
        CertificateStatus.ERROR,
    )

    # Test duplicate status update (should be ignored)
    cloud.remote._update_certificate_status(CertificateStatus.ERROR)

    # Should still be 2 calls since status didn't change
    assert len(cloud.client.mock_dispatcher) == 2


async def test_recreate_acme_calls_reset_when_acme_exists(cloud: Cloud) -> None:
    """Test that _recreate_acme calls reset_acme when _acme exists."""
    mock_acme = MockAcme()
    cloud.remote._acme = mock_acme

    await cloud.remote._recreate_acme("new.example.com", [], "new@example.com", [])

    assert mock_acme.call_reset is True
    assert cloud.remote._acme is not mock_acme


async def test_recreate_acme_with_certificate_available(cloud: Cloud) -> None:
    """Test _recreate_acme behavior when certificate is available."""
    mock_acme = MockAcme()
    cloud.remote._acme = mock_acme

    await cloud.remote._recreate_acme("new.example.com", [], "new@example.com", [])

    assert mock_acme.call_reset is True
    assert cloud.remote._acme is not mock_acme


async def test_recreate_acme_without_certificate_available(cloud: Cloud) -> None:
    """Test _recreate_acme behavior when certificate is not available."""
    mock_acme = MockAcme()
    mock_acme.common_name = None
    cloud.remote._acme = mock_acme

    await cloud.remote._recreate_acme("new.example.com", [], "new@example.com", [])

    assert mock_acme.call_reset is True
    assert cloud.remote._acme is not mock_acme


async def test_recreate_acme_with_error_status(cloud: Cloud) -> None:
    """Test _recreate_acme behavior when certificate status is ERROR."""
    mock_acme = MockAcme()
    cloud.remote._acme = mock_acme
    cloud.remote._certificate_status = CertificateStatus.ERROR

    await cloud.remote._recreate_acme("new.example.com", [], "new@example.com", [])

    assert mock_acme.call_reset is True
    assert cloud.remote._acme is not mock_acme


async def test_recreate_acme_when_no_acme_exists(cloud: Cloud) -> None:
    """Test _recreate_acme behavior when no ACME handler exists."""
    cloud.remote._acme = None

    await cloud.remote._recreate_acme("test.example.com", [], "test@example.com", [])

    assert cloud.remote._acme is not None


async def test_recreate_acme_integration_during_load_backend(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Test _recreate_acme integration during load_backend with domain changes."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
            "alias": ["new-alias.com"],
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/account/instance/resolve_dns_cname",
        json=[
            "test.dui.nabu.casa",
            "_acme-challenge.test.dui.nabu.casa",
        ],
    )

    valid_acme_mock.common_name = "test.dui.nabu.casa"
    valid_acme_mock.alternative_names = ["test.dui.nabu.casa", "old-alias.com"]

    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)

    assert valid_acme_mock.call_reset is True

    assert valid_acme_mock.init_args == (
        cloud,
        "test.dui.nabu.casa",
        ["new-alias.com"],
        "test@nabucasa.inc",
    )


@pytest.mark.parametrize(
    ("common_name", "alternative_names", "recreated"),
    [
        ("test.dui.nabu.casa", ["test.dui.nabu.casa"], False),
        (
            "test.dui.nabu.casa",
            ["test.dui.nabu.casa", "*.test.dui.nabu.casa"],
            False,
        ),
        (
            "*.test.dui.nabu.casa",
            ["test.dui.nabu.casa", "*.test.dui.nabu.casa"],
            False,
        ),
        (
            "test.dui.nabu.casa",
            ["test.dui.nabu.casa", "*.old.dui.nabu.casa"],
            True,
        ),
    ],
)
async def test_load_backend_wildcard_does_not_force_new_order(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    common_name: str,
    alternative_names: list[str],
    recreated: bool,
) -> None:
    """Test the primary domain wildcard is ignored when validating the certificate."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": (utcnow() + timedelta(days=1)).timestamp(),
            "throttling": 400,
        },
    )

    valid_acme_mock.common_name = common_name
    valid_acme_mock.alternative_names = alternative_names

    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)

    assert valid_acme_mock.call_reset is recreated


@pytest.mark.parametrize(
    ("alternative_names", "recreated"),
    [
        (["test.dui.nabu.casa", "example.com"], False),
        (
            [
                "test.dui.nabu.casa",
                "*.test.dui.nabu.casa",
                "example.com",
            ],
            False,
        ),
        (["test.dui.nabu.casa", "example.com", "*.example.com"], True),
        (["test.dui.nabu.casa", "*.example.com"], True),
    ],
)
async def test_load_backend_custom_domain_wildcard_forces_new_order(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    alternative_names: list[str],
    recreated: bool,
) -> None:
    """Test only the primary domain wildcard is ignored for custom domains."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
            "alias": ["example.com"],
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": (utcnow() + timedelta(days=1)).timestamp(),
            "throttling": 400,
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/account/instance/resolve_dns_cname",
        json=[
            "test.dui.nabu.casa",
            "_acme-challenge.test.dui.nabu.casa",
        ],
    )

    valid_acme_mock.common_name = "test.dui.nabu.casa"
    valid_acme_mock.alternative_names = alternative_names

    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)

    assert valid_acme_mock.call_reset is recreated


@pytest.mark.parametrize(
    ("registration", "expected"),
    [
        ({}, []),
        ({"additional_domains": None}, []),
        ({"additional_domains": []}, []),
        (
            {"additional_domains": ["new.ui.nabu.casa"]},
            ["new.ui.nabu.casa"],
        ),
    ],
)
async def test_load_backend_additional_domains(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    registration: dict[str, Any],
    expected: list[str],
) -> None:
    """Test additional domains from the registration reach the ACME handler."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
            **registration,
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": (utcnow() + timedelta(days=1)).timestamp(),
            "throttling": 400,
        },
    )

    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)

    assert cloud.remote.additional_domains == expected
    assert valid_acme_mock.init_kwargs["additional_domains"] == expected

    await cloud.remote.close_backend()

    assert cloud.remote.additional_domains is None


@pytest.mark.parametrize(
    ("alternative_names", "recreated"),
    [
        (["test.dui.nabu.casa", "new.ui.nabu.casa", "*.new.ui.nabu.casa"], False),
        (
            [
                "test.dui.nabu.casa",
                "*.test.dui.nabu.casa",
                "new.ui.nabu.casa",
                "*.new.ui.nabu.casa",
            ],
            False,
        ),
        (["test.dui.nabu.casa"], False),
        (["test.dui.nabu.casa", "new.ui.nabu.casa"], False),
        (["test.dui.nabu.casa", "*.new.ui.nabu.casa"], False),
        (
            [
                "test.dui.nabu.casa",
                "new.ui.nabu.casa",
                "*.new.ui.nabu.casa",
                "old.ui.nabu.casa",
            ],
            True,
        ),
    ],
)
async def test_load_backend_additional_domains_certificate(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    alternative_names: list[str],
    recreated: bool,
) -> None:
    """Test missing additional domains don't recreate the ACME account."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
            "additional_domains": ["new.ui.nabu.casa"],
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": (utcnow() + timedelta(days=1)).timestamp(),
            "throttling": 400,
        },
    )

    valid_acme_mock.common_name = "test.dui.nabu.casa"
    valid_acme_mock.alternative_names = alternative_names

    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)

    assert valid_acme_mock.call_reset is recreated
    assert valid_acme_mock.init_kwargs["additional_domains"] == ["new.ui.nabu.casa"]
    assert not any(
        "resolve_dns_cname" in str(url) for _, url, _, _ in aioclient_mock.mock_calls
    )


@pytest.mark.parametrize(
    ("exception_type", "exception_message"),
    [
        (gaierror, "DNS resolution failed"),
        (RequestException, "Connection timeout"),
    ],
)
async def test_certificate_network_error_handling(
    cloud: Cloud,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
    exception_type: type[Exception],
    exception_message: str,
) -> None:
    """Test network errors are handled properly during certificate issuance."""

    class _MockAcmeClient(client.ClientV2):
        def __init__(self) -> None:
            pass

        def new_order(self, _: Any) -> None:
            raise exception_type(exception_message)

    class _MockAcme(AcmeHandler):
        @property
        def certificate_available(self) -> bool:
            return False

        @property
        def alternative_names(self) -> list[str]:
            return ["test.dui.nabu.casa"]

        def _generate_csr(self) -> bytes:
            return b""

        def _create_client(self) -> None:
            self._acme_client = _MockAcmeClient()

    valid = utcnow() + timedelta(days=1)

    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    with (
        patch(
            "hass_nabucasa.remote.AcmeHandler",
            return_value=_MockAcme(
                cloud,
                "test.dui.nabu.casa",
                [],
                "test@nabucasa.inc",
                Mock(),
                additional_domains=[],
            ),
        ),
        patch("hass_nabucasa.utils.jitter", return_value=0),
    ):
        cloud.client.prop_remote_autostart = True
        await cloud.remote.start()
        await asyncio.sleep(0.1)

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    assert cloud.remote.certificate_status == CertificateStatus.INITIAL_CERT_ERROR

    # Verify the log messages with snapshot
    assert snapshot == extract_log_messages(caplog)


async def test_load_backend_with_ping_targets(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Test load_backend fetches ping targets and sends results with register."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/remote_ping_targets",
        json={
            "targets": [
                {"ip": "1.2.3.4", "location": "us-east"},
                {"ip": "5.6.7.8", "location": "eu-west"},
            ],
            "timeout": 3000,
            "count": 2,
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    with patch(
        "hass_nabucasa.remote.utils.async_check_latency",
        return_value=[
            {
                "address": "1.2.3.4",
                "is_alive": True,
                "avg_rtt": 10.5,
                "max_rtt": 15.0,
                "min_rtt": 8.0,
                "reachable": True,
            },
            {
                "address": "5.6.7.8",
                "is_alive": True,
                "avg_rtt": 20.3,
                "max_rtt": 25.0,
                "min_rtt": 18.0,
                "reachable": True,
            },
        ],
    ) as mock_latency:
        await cloud.remote.load_backend()
        await asyncio.sleep(0.1)

        mock_latency.assert_called_once_with(
            ["1.2.3.4", "5.6.7.8"],
            count=2,
            ping_timeout=3,
            privileged=True,
        )

    # Verify register was called with ping_result
    register_calls = [
        call for call in aioclient_mock.mock_calls if "register" in str(call[1])
    ]
    assert len(register_calls) == 1
    assert register_calls[0][2] == {
        "ping_result": [
            {"ip": "1.2.3.4", "avg": 10.5, "max": 15.0, "min": 8.0, "reachable": True},
            {"ip": "5.6.7.8", "avg": 20.3, "max": 25.0, "min": 18.0, "reachable": True},
        ],
    }

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    await cloud.remote.stop()
    await asyncio.sleep(0.1)


async def test_load_backend_with_ping_targets_unreachable(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Test that avg is None when a ping target is not alive."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/remote_ping_targets",
        json={
            "targets": [
                {"ip": "1.2.3.4", "location": "us-east"},
                {"ip": "5.6.7.8", "location": "eu-west"},
            ],
            "timeout": 3000,
            "count": 2,
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    with patch(
        "hass_nabucasa.remote.utils.async_check_latency",
        return_value=[
            {
                "address": "1.2.3.4",
                "is_alive": True,
                "avg_rtt": 10.5,
                "max_rtt": 15.0,
                "min_rtt": 8.0,
                "reachable": True,
            },
            {
                "address": "5.6.7.8",
                "is_alive": False,
                "avg_rtt": 0.0,
                "max_rtt": 0.0,
                "min_rtt": 0.0,
                "reachable": False,
            },
        ],
    ):
        await cloud.remote.load_backend()
        await asyncio.sleep(0.1)

    assert cloud.remote.latency_by_location == {
        "us-east": {"avg": 10.5},
        "eu-west": {"avg": None},
    }

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    await cloud.remote.stop()
    await asyncio.sleep(0.1)


async def test_load_backend_ping_targets_empty(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Test load_backend skips ping when no targets returned."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/remote_ping_targets",
        json={"targets": [], "timeout": 5000, "count": 1},
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    with patch(
        "hass_nabucasa.remote.utils.async_check_latency",
    ) as mock_latency:
        await cloud.remote.load_backend()
        await asyncio.sleep(0.1)

        mock_latency.assert_not_called()

    # Verify register was called without ping_result (no jsondata)
    register_calls = [
        call for call in aioclient_mock.mock_calls if "register" in str(call[1])
    ]
    assert len(register_calls) == 1
    assert register_calls[0][2] is None

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    await cloud.remote.stop()
    await asyncio.sleep(0.1)


async def test_load_backend_ping_targets_api_error(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Test load_backend still works when ping targets API fails."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/remote_ping_targets",
        status=500,
        json={"message": "Internal Server Error"},
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    await cloud.remote.load_backend()
    await asyncio.sleep(0.1)

    # Register should still succeed without ping_result
    register_calls = [
        call for call in aioclient_mock.mock_calls if "register" in str(call[1])
    ]
    assert len(register_calls) == 1
    assert register_calls[0][2] is None

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    await cloud.remote.stop()
    await asyncio.sleep(0.1)


async def test_load_backend_ping_latency_check_fails(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Test load_backend still works when latency check fails."""
    valid = utcnow() + timedelta(days=1)

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/remote_ping_targets",
        json={
            "targets": [{"ip": "1.2.3.4", "location": "us-east"}],
            "timeout": 5000,
            "count": 1,
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    with patch(
        "hass_nabucasa.remote.utils.async_check_latency",
        side_effect=utils.CheckLatencyError("All hosts are unreachable"),
    ):
        await cloud.remote.load_backend()
        await asyncio.sleep(0.1)

    # Register should still succeed without ping_result
    register_calls = [
        call for call in aioclient_mock.mock_calls if "register" in str(call[1])
    ]
    assert len(register_calls) == 1
    assert register_calls[0][2] is None

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    await cloud.remote.stop()
    await asyncio.sleep(0.1)


async def test_load_backend_ping_privileged_passed(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Test that privileged_ping is passed through to async_check_latency."""
    valid = utcnow() + timedelta(days=1)

    cloud.privileged_ping = True

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/remote_ping_targets",
        json={
            "targets": [{"ip": "1.2.3.4", "location": "us-east"}],
            "timeout": 5000,
            "count": 1,
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    with patch(
        "hass_nabucasa.remote.utils.async_check_latency",
        return_value=[
            {
                "address": "1.2.3.4",
                "is_alive": True,
                "avg_rtt": 15.0,
                "max_rtt": 20.0,
                "min_rtt": 10.0,
            },
        ],
    ) as mock_latency:
        await cloud.remote.load_backend()
        await asyncio.sleep(0.1)

        mock_latency.assert_called_once_with(
            ["1.2.3.4"],
            count=1,
            ping_timeout=5,
            privileged=True,
        )

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    await cloud.remote.stop()
    await asyncio.sleep(0.1)


async def test_load_backend_ping_unprivileged_passed(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Test that privileged_ping=False is passed through to async_check_latency."""
    valid = utcnow() + timedelta(days=1)

    cloud.privileged_ping = False

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/remote_ping_targets",
        json={
            "targets": [{"ip": "1.2.3.4", "location": "us-east"}],
            "timeout": 5000,
            "count": 1,
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": valid.timestamp(),
            "throttling": 400,
        },
    )

    with patch(
        "hass_nabucasa.remote.utils.async_check_latency",
        return_value=[
            {
                "address": "1.2.3.4",
                "is_alive": True,
                "avg_rtt": 15.0,
                "max_rtt": 20.0,
                "min_rtt": 10.0,
            },
        ],
    ) as mock_latency:
        await cloud.remote.load_backend()
        await asyncio.sleep(0.1)

        mock_latency.assert_called_once_with(
            ["1.2.3.4"],
            count=1,
            ping_timeout=5,
            privileged=False,
        )

    assert cloud.remote.snitun_server == "rest-remote.nabu.casa"
    await cloud.remote.stop()
    await asyncio.sleep(0.1)


async def test_ping_privileges_resolved_once(
    cloud: Cloud,
    aioclient_mock: AiohttpClientMocker,
    mock_resolve_ping_privileges: Mock,
) -> None:
    """Test that ping privileges are only resolved once."""
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/remote_ping_targets",
        json={
            "targets": [{"ip": "192.0.2.1", "location": "Hogwarts"}],
            "timeout": 5000,
            "count": 1,
        },
    )

    with patch(
        "hass_nabucasa.remote.utils.async_check_latency",
        return_value=[
            {
                "address": "192.0.2.1",
                "is_alive": True,
                "avg_rtt": 15.0,
                "max_rtt": 20.0,
                "min_rtt": 10.0,
            },
        ],
    ) as mock_latency:
        await cloud.remote._fetch_ping_results()
        await cloud.remote._fetch_ping_results()

    mock_resolve_ping_privileges.assert_called_once_with(privileged=True)
    assert mock_latency.call_count == 2
    assert all(call[1]["privileged"] is True for call in mock_latency.call_args_list)


async def test_ping_privileges_fallback_passed_to_latency_check(
    cloud: Cloud,
    aioclient_mock: AiohttpClientMocker,
    mock_resolve_ping_privileges: Mock,
) -> None:
    """Test that a resolved unprivileged mode is used for the latency check."""
    mock_resolve_ping_privileges.side_effect = None
    mock_resolve_ping_privileges.return_value = False

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/remote_ping_targets",
        json={
            "targets": [{"ip": "192.0.2.1", "location": "Hogwarts"}],
            "timeout": 5000,
            "count": 1,
        },
    )

    with patch(
        "hass_nabucasa.remote.utils.async_check_latency",
        return_value=[
            {
                "address": "192.0.2.1",
                "is_alive": True,
                "avg_rtt": 15.0,
                "max_rtt": 20.0,
                "min_rtt": 10.0,
            },
        ],
    ) as mock_latency:
        await cloud.remote._fetch_ping_results()

    mock_resolve_ping_privileges.assert_called_once_with(privileged=True)
    mock_latency.assert_called_once_with(
        ["192.0.2.1"],
        count=1,
        ping_timeout=5,
        privileged=False,
    )
    assert cloud.remote._ping_privileged is False


async def test_ping_privileges_resolution_failure_retried(
    cloud: Cloud,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
    mock_resolve_ping_privileges: Mock,
) -> None:
    """Test that a failed privilege resolution is not cached."""
    mock_resolve_ping_privileges.side_effect = utils.CheckLatencyInsufficientPrivileges(
        "Insufficient privileges to perform ICMP ping.",
    )

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/remote_ping_targets",
        json={
            "targets": [{"ip": "192.0.2.1", "location": "Hogwarts"}],
            "timeout": 5000,
            "count": 1,
        },
    )

    with patch("hass_nabucasa.remote.utils.async_check_latency") as mock_latency:
        assert await cloud.remote._fetch_ping_results() is None
        assert cloud.remote._ping_privileged is None
        assert await cloud.remote._fetch_ping_results() is None

    assert mock_latency.call_count == 0
    assert mock_resolve_ping_privileges.call_count == 2
    assert (
        "Ping latency check failed: Insufficient privileges to perform ICMP ping."
        in extract_log_messages(caplog)
    )


@pytest.mark.parametrize(
    ("expire_in", "renewal_in", "should_renew"),
    [
        (timedelta(days=60), timedelta(days=-1), True),
        (timedelta(days=24), timedelta(days=1), False),
        (timedelta(days=6), timedelta(days=1), True),
        (timedelta(days=60), None, False),
        (timedelta(days=24), None, True),
        (timedelta(days=60), AcmeClientError("boom"), False),
        (timedelta(days=24), AcmeClientError("boom"), True),
    ],
    ids=[
        "ari_due",
        "ari_not_due",
        "ari_capped",
        "no_ari_not_due",
        "no_ari_due",
        "ari_error_not_due",
        "ari_error_due",
    ],
)
async def test_should_renew_certificates_uses_suggested_renewal_time(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    expire_in: timedelta,
    renewal_in: timedelta | Exception | None,
    should_renew: bool,
) -> None:
    """Test renewal follows the ACME suggested time with a lifetime fallback."""
    now = utcnow()
    valid_acme_mock.expire_date = now + expire_in
    valid_acme_mock.renewal_time = (
        now + renewal_in if isinstance(renewal_in, timedelta) else renewal_in
    )
    cloud.remote._acme = valid_acme_mock
    cloud.remote._instance_domain = "test.dui.nabu.casa"

    status = await cloud.remote._certificate_renewal_status()
    assert (status is not CertificateRenewalStatus.VALID) is should_renew


@pytest.mark.parametrize(
    ("expire_in", "renewal_in", "should_renew", "repair"),
    [
        (timedelta(days=14), timedelta(days=-1), False, "warn"),
        (timedelta(days=10), timedelta(days=-5), True, "reset"),
        (timedelta(days=22), None, False, "warn"),
        (timedelta(days=20), None, True, "reset"),
        (timedelta(days=8), timedelta(days=-1), False, "warn"),
        (timedelta(days=6.5), timedelta(days=-2.5), True, "reset"),
    ],
    ids=[
        "ari_grace",
        "ari_grace_expired",
        "no_ari_grace",
        "no_ari_grace_expired",
        "min_days_grace",
        "min_days_grace_expired",
    ],
)
async def test_bad_custom_domain_grace_follows_renewal_time(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    expire_in: timedelta,
    renewal_in: timedelta | None,
    should_renew: bool,
    repair: str,
) -> None:
    """Test the custom domain grace period is relative to the renewal time."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/account/instance/resolve_dns_cname",
        json=["test.dui.nabu.casa"],
    )
    now = utcnow()
    valid_acme_mock.aliases = ["example.com"]
    valid_acme_mock.expire_date = now + expire_in
    valid_acme_mock.renewal_time = now + renewal_in if renewal_in else None
    cloud.remote._acme = valid_acme_mock
    cloud.remote._instance_domain = "test.dui.nabu.casa"

    with patch.object(cloud.remote, "_recreate_acme") as mock_recreate:
        status = await cloud.remote._certificate_renewal_status()

    assert (status is not CertificateRenewalStatus.VALID) is should_renew
    assert mock_recreate.called is should_renew
    assert [issue["translation_key"] for issue in cloud.client.mock_repairs] == [
        f"{repair}_bad_custom_domain_configuration"
    ]


@pytest.mark.parametrize(
    ("renewal_status", "level"),
    [
        (CertificateRenewalStatus.PENDING_RENEWAL, "DEBUG"),
        (CertificateRenewalStatus.RENEWAL_OVERDUE, "WARNING"),
    ],
)
async def test_renewal_failure_log_level_follows_grace(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    caplog: pytest.LogCaptureFixture,
    mock_timing: None,
    renewal_status: CertificateRenewalStatus,
    level: str,
) -> None:
    """Test renewal failures are only logged as warning after the grace period."""
    caplog.set_level("DEBUG")
    cloud.remote._acme = valid_acme_mock
    cloud.remote._snitun = Mock()

    second_check = asyncio.Event()
    checks = 0

    async def _renewal_status() -> CertificateRenewalStatus:
        nonlocal checks
        checks += 1
        if checks > 1:
            second_check.set()
        return renewal_status

    async def _issue() -> None:
        raise AcmeClientError("boom")

    valid_acme_mock.issue_certificate = _issue

    with (
        patch.object(
            cloud.remote,
            "_certificate_renewal_status",
            side_effect=_renewal_status,
        ),
        patch.object(cloud.remote, "_refresh_certificate_domains"),
    ):
        task = asyncio.create_task(cloud.remote._certificate_handler())
        await asyncio.wait_for(second_check.wait(), timeout=1)
        task.cancel()
        with patch.object(cloud.remote, "close_backend"):
            await asyncio.gather(task, return_exceptions=True)

    records = [
        record
        for record in caplog.records
        if record.getMessage().startswith("Renewal of ACME certificate failed")
    ]
    assert records
    assert {record.levelname for record in records} == {level}


@pytest.mark.parametrize(
    ("renewal_before_expiry", "escalation_before_expiry"),
    [
        (timedelta(days=25), timedelta(days=17.5)),
        (timedelta(days=15), timedelta(days=10.5)),
        (timedelta(days=10), timedelta(days=7)),
        (timedelta(days=5), timedelta(days=7)),
    ],
)
def test_renewal_escalation_time(
    renewal_before_expiry: timedelta,
    escalation_before_expiry: timedelta,
) -> None:
    """Test escalation is relative to renewal with a minimum before expiry."""
    expire_date = utcnow()
    assert (
        renewal_escalation_time(expire_date - renewal_before_expiry, expire_date)
        == expire_date - escalation_before_expiry
    )


@pytest.mark.parametrize(
    ("lifetime", "renewal_before_expiry"),
    [
        (timedelta(days=90), timedelta(days=30)),
        (timedelta(days=45), timedelta(days=15)),
    ],
)
def test_default_renewal_time(
    lifetime: timedelta,
    renewal_before_expiry: timedelta,
) -> None:
    """Test the fallback renewal time is a share of the certificate lifetime."""
    expire_date = utcnow()
    assert (
        default_renewal_time(expire_date - lifetime, expire_date)
        == expire_date - renewal_before_expiry
    )


def _register_instance(
    cloud: Cloud,
    aioclient_mock: AiohttpClientMocker,
    registration: dict[str, Any] | None = None,
) -> None:
    """Mock the instance registration, domain and SniTun token endpoints."""
    details = {
        "domain": "test.dui.nabu.casa",
        "email": "test@nabucasa.inc",
        "server": "rest-remote.nabu.casa",
        **(registration or {}),
    }
    aioclient_mock.post(f"https://{cloud.api_server}/instance/register", json=details)
    aioclient_mock.get(f"https://{cloud.api_server}/instance/domain", json=details)
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": (utcnow() + timedelta(days=1)).timestamp(),
            "throttling": 400,
        },
    )


async def test_load_backend_recreates_valid_certificate_on_jws_error(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Test a JWS error renewing a valid certificate recreates ACME after starting."""
    _register_instance(cloud, aioclient_mock)
    cloud.client.prop_remote_autostart = False
    valid_acme_mock.expire_date = utcnow() + timedelta(days=24)

    async def _issue() -> None:
        raise AcmeJWSVerificationError("boom")

    valid_acme_mock.issue_certificate = _issue
    recreate_backend = cloud.remote._recreate_backend

    async def _recreate_backend_and_stop() -> bool:
        await recreate_backend()
        raise asyncio.CancelledError

    with patch.object(
        cloud.remote, "_recreate_backend", side_effect=_recreate_backend_and_stop
    ):
        await cloud.remote._certificate_handler()

    assert snitun_mock.call_start
    assert valid_acme_mock.call_reset
    assert cloud.remote.certificate_status is CertificateStatus.INITIAL_CERT_ERROR
    assert [message for *_, message in cloud.client.mock_user] == [
        const.MESSAGE_REMOTE_SETUP
    ]


async def test_load_backend_recreates_expired_certificate_on_jws_error(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
) -> None:
    """Test a JWS error recreates ACME when the loaded certificate has expired."""
    _register_instance(cloud, aioclient_mock)
    valid_acme_mock.expire_date = utcnow() - timedelta(days=1)

    async def _issue() -> None:
        raise AcmeJWSVerificationError("boom")

    valid_acme_mock.issue_certificate = _issue

    with pytest.raises(RemoteCertificateError):
        await cloud.remote.load_backend()

    assert not snitun_mock.call_start
    assert valid_acme_mock.call_reset
    assert cloud.remote.certificate_status is CertificateStatus.INITIAL_CERT_ERROR
    assert [message for *_, message in cloud.client.mock_user] == [
        const.MESSAGE_REMOTE_SETUP
    ]


async def test_certificate_handler_backs_off_certificate_retries(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
) -> None:
    """Test certificate failures back off while other failures retry quickly."""
    cloud.remote._acme = valid_acme_mock
    sleeps: list[float] = []

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)

    with (
        patch.object(
            cloud.remote,
            "load_backend",
            side_effect=[
                RemoteCertificateError,
                RemoteCertificateError,
                False,
                True,
                RemoteCertificateError,
                asyncio.CancelledError,
            ],
        ),
        patch.object(cloud.remote, "close_backend"),
        patch("hass_nabucasa.remote.asyncio.sleep", side_effect=_sleep),
        patch("hass_nabucasa.utils.jitter", return_value=0),
    ):
        await cloud.remote._certificate_handler()

    assert sleeps == [300, 600, 10, 300]


@pytest.mark.parametrize(
    ("load_result", "expected"),
    [(True, True), (False, False), (RemoteCertificateError, False)],
)
async def test_recreate_backend_reports_load_result(
    cloud: Cloud,
    mock_timing: None,
    load_result: bool | type[Exception],
    expected: bool,
) -> None:
    """Test recreating the backend reports if it loaded, without raising."""
    with (
        patch.object(
            cloud.remote,
            "load_backend",
            **(
                {"side_effect": load_result}
                if isinstance(load_result, type)
                else {"return_value": load_result}
            ),
        ) as mock_load,
        patch.object(cloud.remote, "close_backend") as mock_close,
    ):
        assert await cloud.remote._recreate_backend() is expected

    mock_close.assert_called_once()
    mock_load.assert_called_once()


async def test_certificate_handler_keeps_error_status_when_reload_fails(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    mock_timing: None,
) -> None:
    """Test a failed reload after renewal does not report the certificate ready."""
    cloud.remote._acme = valid_acme_mock
    cloud.remote._snitun = Mock()
    reloaded = asyncio.Event()

    async def _recreate_backend() -> bool:
        cloud.remote._update_certificate_status(CertificateStatus.INITIAL_CERT_ERROR)
        reloaded.set()
        return False

    with (
        patch.object(
            cloud.remote,
            "_certificate_renewal_status",
            return_value=CertificateRenewalStatus.RENEWAL_OVERDUE,
        ),
        patch.object(cloud.remote, "_create_context", side_effect=SSLError),
        patch.object(cloud.remote, "_recreate_backend", side_effect=_recreate_backend),
        patch.object(cloud.remote, "_refresh_certificate_domains"),
        patch.object(cloud.remote, "close_backend"),
    ):
        task = asyncio.create_task(cloud.remote._certificate_handler())
        await asyncio.wait_for(reloaded.wait(), timeout=1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert valid_acme_mock.call_issue
    assert cloud.remote.certificate_status is CertificateStatus.INITIAL_CERT_ERROR


async def test_load_backend_starts_tunnel_with_certificate_due_for_renewal(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
) -> None:
    """Test a valid certificate due for renewal does not block the tunnel."""
    _register_instance(cloud, aioclient_mock)
    valid_acme_mock.expire_date = utcnow() + timedelta(days=25)

    assert await cloud.remote.load_backend()

    assert snitun_mock.call_start
    assert not valid_acme_mock.call_issue
    assert cloud.remote.certificate_status is CertificateStatus.READY
    assert cloud.client.mock_user == []


async def test_load_backend_does_not_mark_valid_certificate_due(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
) -> None:
    """Test a certificate that isn't due for renewal is used as is."""
    _register_instance(cloud, aioclient_mock)

    assert await cloud.remote.load_backend()

    assert snitun_mock.call_start
    assert not valid_acme_mock.call_issue
    assert cloud.client.mock_user == []


async def test_certificate_handler_renews_due_certificate_after_start(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
) -> None:
    """Test a certificate due at startup renews after the tunnel starts."""
    _register_instance(cloud, aioclient_mock)
    cloud.client.prop_remote_autostart = False
    valid_acme_mock.expire_date = utcnow() + timedelta(days=25)
    tunnel_started_before_issue: list[bool] = []
    sleeps: list[float] = []

    async def _issue() -> None:
        tunnel_started_before_issue.append(snitun_mock.call_start)

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)

    valid_acme_mock.issue_certificate = _issue

    with (
        patch.object(
            cloud.remote, "_reload_certificate", side_effect=asyncio.CancelledError
        ),
        patch("hass_nabucasa.remote.asyncio.sleep", side_effect=_sleep),
    ):
        await cloud.remote._certificate_handler()

    assert tunnel_started_before_issue == [True]
    assert sleeps == []
    assert cloud.client.mock_user == []


async def test_certificate_handler_reloads_renewed_certificate_without_restart(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    ignore_context: Mock,
) -> None:
    """Test a renewed certificate is served without restarting the tunnel."""
    _register_instance(cloud, aioclient_mock)
    cloud.client.prop_remote_autostart = False
    valid_acme_mock.expire_date = utcnow() + timedelta(days=25)
    context = Mock()
    ignore_context.return_value = context
    status_after_renewal: list[CertificateStatus | None] = []

    async def _sleep(_seconds: float) -> None:
        status_after_renewal.append(cloud.remote.certificate_status)
        raise asyncio.CancelledError

    with patch("hass_nabucasa.remote.asyncio.sleep", side_effect=_sleep):
        await cloud.remote._certificate_handler()

    assert valid_acme_mock.call_issue
    assert snitun_mock.ssl_contexts == [context]
    assert status_after_renewal == [CertificateStatus.READY]
    register_calls = [
        call for call in aioclient_mock.mock_calls if "register" in str(call[1])
    ]
    assert len(register_calls) == 1


async def test_reload_certificate_updates_running_tunnel(
    cloud: Cloud,
    ignore_context: Mock,
) -> None:
    """Test reloading the certificate swaps the context of the running tunnel."""
    context = Mock()
    ignore_context.return_value = context
    cloud.remote._snitun = Mock()

    with patch.object(cloud.remote, "_recreate_backend") as recreate_backend:
        assert await cloud.remote._reload_certificate()

    cloud.remote._snitun.update_ssl_context.assert_called_once_with(context)
    recreate_backend.assert_not_called()


@pytest.mark.parametrize("recreated", [True, False])
@pytest.mark.parametrize(
    "error", [SSLError("KEY_VALUES_MISMATCH"), FileNotFoundError("fullchain")]
)
async def test_reload_certificate_recreates_backend_on_context_error(
    cloud: Cloud,
    ignore_context: Mock,
    error: Exception,
    recreated: bool,
) -> None:
    """Test the backend is recreated if the certificate can't be loaded."""
    ignore_context.side_effect = error
    snitun = Mock()
    cloud.remote._snitun = snitun

    with patch.object(
        cloud.remote, "_recreate_backend", return_value=recreated
    ) as recreate_backend:
        assert await cloud.remote._reload_certificate() is recreated

    recreate_backend.assert_awaited_once()
    snitun.update_ssl_context.assert_not_called()


async def test_reload_certificate_raises_client_certificate_error(
    cloud: Cloud,
    ignore_context: Mock,
) -> None:
    """Test a client CA error is reported and raised without recreating."""
    ignore_context.side_effect = RemoteClientCertificateError("No client CA")
    snitun = Mock()
    cloud.remote._snitun = snitun

    with (
        patch.object(cloud.remote, "_recreate_backend") as recreate_backend,
        pytest.raises(RemoteClientCertificateError),
    ):
        await cloud.remote._reload_certificate()

    recreate_backend.assert_not_called()
    snitun.update_ssl_context.assert_not_called()
    assert cloud.remote.certificate_status is CertificateStatus.SSL_CLIENT_CONTEXT_ERROR
    assert [issue["identifier"] for issue in cloud.client.mock_repairs] == [
        "remote_client_certificate_error"
    ]


async def test_reload_certificate_without_tunnel_recreates_backend(
    cloud: Cloud,
    ignore_context: Mock,
) -> None:
    """Test the backend is recreated if there is no tunnel to reload."""
    with patch.object(
        cloud.remote, "_recreate_backend", return_value=True
    ) as recreate_backend:
        assert await cloud.remote._reload_certificate()

    recreate_backend.assert_awaited_once()
    ignore_context.assert_not_called()


async def test_load_backend_keeps_certificate_missing_additional_domain(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
) -> None:
    """Test a certificate missing a new additional domain is kept until renewal."""
    _register_instance(
        cloud, aioclient_mock, {"additional_domains": ["new.ui.nabu.casa"]}
    )

    assert await cloud.remote.load_backend()

    assert snitun_mock.call_start
    assert (
        await cloud.remote._certificate_renewal_status()
        is CertificateRenewalStatus.VALID
    )
    assert not valid_acme_mock.call_issue
    assert not valid_acme_mock.call_reset


async def test_certificate_handler_renews_with_additional_domain_when_due(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
) -> None:
    """Test a due renewal adds the new additional domain without an ACME reset."""
    _register_instance(
        cloud, aioclient_mock, {"additional_domains": ["new.ui.nabu.casa"]}
    )
    cloud.client.prop_remote_autostart = False
    valid_acme_mock.expire_date = utcnow() + timedelta(days=25)
    issued_domains: list[list[str]] = []

    async def _issue() -> None:
        issued_domains.append(valid_acme_mock.domains)

    async def _sleep(seconds: float) -> None:
        """Skip sleeping."""

    valid_acme_mock.issue_certificate = _issue

    with (
        patch.object(
            cloud.remote, "_reload_certificate", side_effect=asyncio.CancelledError
        ),
        patch("hass_nabucasa.remote.asyncio.sleep", side_effect=_sleep),
    ):
        await cloud.remote._certificate_handler()

    assert issued_domains == [
        ["test.dui.nabu.casa", "new.ui.nabu.casa", "*.new.ui.nabu.casa"]
    ]
    assert not valid_acme_mock.call_reset


async def test_certificate_handler_refreshes_domains_before_renewal(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
) -> None:
    """Test a renewal orders the domains the domain endpoint returns."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/domain",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
            "alias": ["example.com"],
            "additional_domains": ["new.ui.nabu.casa"],
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/snitun_token",
        json={
            "token": "test-token",
            "server": "rest-remote.nabu.casa",
            "valid": (utcnow() + timedelta(days=1)).timestamp(),
            "throttling": 400,
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/account/instance/resolve_dns_cname",
        json=["test.dui.nabu.casa", "_acme-challenge.test.dui.nabu.casa"],
    )
    cloud.client.prop_remote_autostart = False
    valid_acme_mock.expire_date = utcnow() + timedelta(days=25)
    issued_domains: list[list[str]] = []

    async def _issue() -> None:
        issued_domains.append(valid_acme_mock.domains)

    async def _sleep(seconds: float) -> None:
        """Skip sleeping."""

    valid_acme_mock.issue_certificate = _issue

    with (
        patch.object(
            cloud.remote, "_reload_certificate", side_effect=asyncio.CancelledError
        ),
        patch("hass_nabucasa.remote.asyncio.sleep", side_effect=_sleep),
    ):
        await cloud.remote._certificate_handler()

    assert issued_domains == [
        [
            "test.dui.nabu.casa",
            "new.ui.nabu.casa",
            "*.new.ui.nabu.casa",
            "example.com",
        ]
    ]
    assert not valid_acme_mock.call_reset


@pytest.mark.parametrize(
    "mockargs",
    [
        {"status": 404, "json": {"message": "Instance is not registered"}},
        {"exc": TimeoutError()},
        {"json": {"alias": ["new.example.com"]}},
        {
            "json": {
                "domain": "test.dui.nabu.casa",
                "additional_domains": "new.ui.nabu.casa",
            }
        },
    ],
    ids=["not_registered", "timeout", "missing_domain", "invalid_additional_domains"],
)
async def test_refresh_certificate_domains_keeps_current_names(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    mockargs: dict[str, Any],
) -> None:
    """Test the current names are kept when the domains can't be refreshed."""
    aioclient_mock.get(f"https://{cloud.api_server}/instance/domain", **mockargs)
    valid_acme_mock.domain = "test.dui.nabu.casa"
    valid_acme_mock.aliases = ["example.com"]
    cloud.remote._acme = valid_acme_mock

    await cloud.remote._refresh_certificate_domains()

    assert valid_acme_mock.aliases == ["example.com"]
    assert valid_acme_mock.additional_domains == []


async def test_refresh_certificate_domains_keeps_names_on_non_retryable_error(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
) -> None:
    """Test a non-retryable API error doesn't escape the refresh."""
    valid_acme_mock.domain = "test.dui.nabu.casa"
    valid_acme_mock.aliases = ["example.com"]
    cloud.remote._acme = valid_acme_mock

    with patch.object(
        cloud.instance,
        "domain",
        side_effect=CloudApiNonRetryableError("Subscription expired", code="expired"),
    ):
        await cloud.remote._refresh_certificate_domains()

    assert valid_acme_mock.aliases == ["example.com"]
    assert valid_acme_mock.additional_domains == []


async def test_refresh_certificate_domains_keeps_names_on_unexpected_error(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test an unexpected error doesn't escape the refresh."""
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/domain",
        json={
            "domain": "test.dui.nabu.casa",
            "alias": ["new.example.com"],
            "additional_domains": ["new.ui.nabu.casa"],
        },
    )
    valid_acme_mock.domain = "test.dui.nabu.casa"
    valid_acme_mock.aliases = ["example.com"]
    cloud.remote._acme = valid_acme_mock

    with patch.object(
        cloud.remote,
        "_custom_domain_dns_configuration_is_valid",
        side_effect=RuntimeError("boom"),
    ):
        await cloud.remote._refresh_certificate_domains()

    assert valid_acme_mock.aliases == ["example.com"]
    assert valid_acme_mock.additional_domains == []
    assert "Unexpected error refreshing the domains before renewal" in caplog.text


async def test_refresh_certificate_domains_accepts_null_lists(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Test null alias and additional domains clear the names."""
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/domain",
        json={
            "domain": "test.dui.nabu.casa",
            "alias": None,
            "additional_domains": None,
        },
    )
    valid_acme_mock.domain = "test.dui.nabu.casa"
    valid_acme_mock.aliases = ["example.com"]
    valid_acme_mock.additional_domains = ["old.ui.nabu.casa"]
    cloud.remote._acme = valid_acme_mock

    await cloud.remote._refresh_certificate_domains()

    assert valid_acme_mock.aliases == []
    assert valid_acme_mock.additional_domains == []
    assert cloud.remote.alias == []
    assert cloud.remote.additional_domains == []


async def test_refresh_certificate_domains_skips_invalid_alias(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Test an alias with a bad DNS configuration is left out of the order."""
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/domain",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
            "alias": ["example.com"],
            "additional_domains": ["new.ui.nabu.casa"],
        },
    )
    aioclient_mock.post(
        f"https://{cloud.api_server}/account/instance/resolve_dns_cname",
        json=[],
    )
    valid_acme_mock.domain = "test.dui.nabu.casa"
    cloud.remote._acme = valid_acme_mock

    await cloud.remote._refresh_certificate_domains()

    assert valid_acme_mock.aliases == []
    assert valid_acme_mock.additional_domains == ["new.ui.nabu.casa"]
    assert cloud.remote.alias == ["example.com"]
    assert cloud.remote.additional_domains == ["new.ui.nabu.casa"]


def _mock_issue_errors(acme: MockAcme, errors: list[Exception]) -> list[list[str]]:
    """Fail the next issues with the given errors and record the ordered names."""
    issued: list[list[str]] = []
    issue_certificate = acme.issue_certificate

    async def _issue() -> None:
        issued.append(acme.domains)
        if errors:
            raise errors.pop(0)
        await issue_certificate()

    acme.issue_certificate = _issue  # type: ignore[method-assign]
    return issued


@pytest.mark.parametrize(
    "error",
    [AcmeChallengeError("rejected"), AcmeNabuCasaError("no TXT record")],
    ids=["challenge", "nabucasa"],
)
async def test_issue_certificate_retries_without_additional_domains(
    cloud: Cloud,
    acme_mock: MockAcme,
    error: Exception,
) -> None:
    """Test a failing order is retried without the additional domains."""
    acme_mock.domain = "test.dui.nabu.casa"
    acme_mock.aliases = ["example.com"]
    acme_mock.additional_domains = ["new.ui.nabu.casa"]
    cloud.remote._acme = acme_mock
    issued = _mock_issue_errors(acme_mock, [error])

    await cloud.remote._issue_certificate()

    assert issued == [
        [
            "test.dui.nabu.casa",
            "new.ui.nabu.casa",
            "*.new.ui.nabu.casa",
            "example.com",
        ],
        ["test.dui.nabu.casa", "example.com"],
    ]
    assert acme_mock.alternative_names == ["test.dui.nabu.casa", "example.com"]
    assert acme_mock.aliases == ["example.com"]
    assert acme_mock.additional_domains == ["new.ui.nabu.casa"]


async def test_issue_certificate_retry_failure_restores_additional_domains(
    cloud: Cloud,
    acme_mock: MockAcme,
) -> None:
    """Test the additional domains are kept when the retry also fails."""
    acme_mock.domain = "test.dui.nabu.casa"
    acme_mock.additional_domains = ["new.ui.nabu.casa"]
    cloud.remote._acme = acme_mock
    issued = _mock_issue_errors(
        acme_mock, [AcmeChallengeError("rejected"), AcmeChallengeError("again")]
    )

    with pytest.raises(AcmeChallengeError, match="again"):
        await cloud.remote._issue_certificate()

    assert len(issued) == 2
    assert acme_mock.additional_domains == ["new.ui.nabu.casa"]


@pytest.mark.parametrize(
    ("additional_domains", "error"),
    [
        ([], AcmeChallengeError("rejected")),
        (["new.ui.nabu.casa"], AcmeClientError("Can't connect to ACME server")),
        (["new.ui.nabu.casa"], AcmeJWSVerificationError("JWS verification failed")),
    ],
    ids=["no_additional_domains", "client_error", "jws_error"],
)
async def test_issue_certificate_no_retry(
    cloud: Cloud,
    acme_mock: MockAcme,
    additional_domains: list[str],
    error: Exception,
) -> None:
    """Test errors unrelated to the additional domains are not retried."""
    acme_mock.domain = "test.dui.nabu.casa"
    acme_mock.additional_domains = additional_domains
    cloud.remote._acme = acme_mock
    issued = _mock_issue_errors(acme_mock, [error])

    with pytest.raises(type(error)):
        await cloud.remote._issue_certificate()

    assert len(issued) == 1


async def test_certificate_handler_renews_without_failing_additional_domain(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
) -> None:
    """Test a renewal falls back to the current names and reloads the cert."""
    _register_instance(
        cloud, aioclient_mock, {"additional_domains": ["new.ui.nabu.casa"]}
    )
    cloud.client.prop_remote_autostart = False
    valid_acme_mock.expire_date = utcnow() + timedelta(days=25)
    issued = _mock_issue_errors(valid_acme_mock, [AcmeChallengeError("rejected")])

    async def _sleep(seconds: float) -> None:
        """Skip sleeping."""

    with (
        patch.object(
            cloud.remote, "_reload_certificate", side_effect=asyncio.CancelledError
        ) as reload_certificate,
        patch("hass_nabucasa.remote.asyncio.sleep", side_effect=_sleep),
    ):
        await cloud.remote._certificate_handler()

    assert issued == [
        ["test.dui.nabu.casa", "new.ui.nabu.casa", "*.new.ui.nabu.casa"],
        ["test.dui.nabu.casa"],
    ]
    reload_certificate.assert_awaited_once()
    assert not valid_acme_mock.call_reset


async def test_load_backend_issues_without_failing_additional_domain(
    cloud: Cloud,
    acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
) -> None:
    """Test the first certificate falls back to the instance domain."""
    _register_instance(
        cloud, aioclient_mock, {"additional_domains": ["new.ui.nabu.casa"]}
    )
    issued = _mock_issue_errors(acme_mock, [AcmeNabuCasaError("no TXT record")])

    assert await cloud.remote.load_backend()

    assert issued == [
        ["test.dui.nabu.casa", "new.ui.nabu.casa", "*.new.ui.nabu.casa"],
        ["test.dui.nabu.casa"],
    ]
    assert acme_mock.common_name == "test.dui.nabu.casa"
    assert acme_mock.additional_domains == ["new.ui.nabu.casa"]
    assert snitun_mock.call_start


def _make_cert(
    common_name: str,
    issuer: tuple[x509.Certificate, ec.EllipticCurvePrivateKey] | None = None,
) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    """Create a certificate and its private key, self-signed CA if no issuer."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    issuer_name, issuer_key = (issuer[0].subject, issuer[1]) if issuer else (name, key)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        # OpenSSL checks validity against the real clock, not the frozen test time
        .not_valid_before(datetime(2000, 1, 1, tzinfo=UTC))
        .not_valid_after(datetime(2100, 1, 1, tzinfo=UTC))
        .add_extension(
            x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True
        )
        .sign(issuer_key, hashes.SHA256())
    )
    return cert, key


def _write_self_signed_cert(path: Path) -> tuple[Path, Path]:
    """Write a self-signed certificate and its private key."""
    return _write_cert(path, "cert", *_make_cert("test.dui.nabu.casa"))


def _write_cert(
    path: Path, name: str, cert: x509.Certificate, key: ec.EllipticCurvePrivateKey
) -> tuple[Path, Path]:
    """Write a certificate and its private key."""
    cert_path = path / f"{name}.pem"
    key_path = path / f"{name}.key"
    # The cloud fixture patches Path.write_bytes, so write with open().
    with cert_path.open("wb") as file:
        file.write(cert.public_bytes(serialization.Encoding.PEM))
    with key_path.open("wb") as file:
        file.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    return cert_path, key_path


async def test_create_context_without_peer_certificate(
    cloud: Cloud,
    tmp_path: Path,
) -> None:
    """Test the remote context does not request client certificates by default."""
    cert_path, key_path = _write_self_signed_cert(tmp_path)
    cloud.remote._acme = Mock(path_fullchain=cert_path, path_private_key=key_path)

    context = await CREATE_CONTEXT(cloud.remote)

    assert context.verify_mode == CERT_NONE
    assert context.get_ca_certs() == []


async def test_create_context_with_peer_certificate(
    cloud: Cloud,
    tmp_path: Path,
) -> None:
    """Test the remote context requires client certificates when configured."""
    cert_path, key_path = _write_self_signed_cert(tmp_path)
    cloud.remote._acme = Mock(path_fullchain=cert_path, path_private_key=key_path)
    cloud.client.prop_remote_ssl_peer_certificate = str(cert_path)

    context = await CREATE_CONTEXT(cloud.remote)

    assert context.verify_mode == CERT_REQUIRED
    assert len(context.get_ca_certs()) == 1


async def test_create_context_with_invalid_peer_certificate(
    cloud: Cloud,
    tmp_path: Path,
) -> None:
    """Test an unreadable client CA file fails context creation."""
    cert_path, key_path = _write_self_signed_cert(tmp_path)
    cloud.remote._acme = Mock(path_fullchain=cert_path, path_private_key=key_path)
    invalid_ca = tmp_path / "invalid.pem"
    with invalid_ca.open("w") as file:
        file.write("not a certificate")
    cloud.client.prop_remote_ssl_peer_certificate = str(invalid_ca)

    with pytest.raises(RemoteClientCertificateError):
        await CREATE_CONTEXT(cloud.remote)


async def _remote_handshake(
    context: SSLContext, client_cert: tuple[Path, Path] | None
) -> None:
    """Upgrade a connection to TLS with the remote context the way SniTun does.

    Raise the server side handshake error, if any.
    """
    loop = asyncio.get_running_loop()
    handshake: asyncio.Future[None] = loop.create_future()

    async def _handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await loop.start_tls(
                writer.transport,
                writer.transport.get_protocol(),
                context,
                server_side=True,
            )
        except (OSError, SSLError) as err:
            handshake.set_exception(err)
        else:
            handshake.set_result(None)
        writer.close()

    client_context = SSLContext(PROTOCOL_TLS_CLIENT)
    client_context.check_hostname = False
    client_context.verify_mode = CERT_NONE
    if client_cert:
        client_context.load_cert_chain(*client_cert)

    async with await asyncio.start_server(_handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client_writer = None
        # With TLS 1.2 a rejected client fails its own handshake as well
        with suppress(OSError, SSLError):
            _, client_writer = await asyncio.open_connection(
                "127.0.0.1", port, ssl=client_context
            )
        try:
            await asyncio.wait_for(handshake, 5)
        finally:
            if client_writer:
                client_writer.close()
                with suppress(OSError, SSLError):
                    await client_writer.wait_closed()


async def test_remote_handshake_without_peer_certificate(
    cloud: Cloud,
    tmp_path: Path,
) -> None:
    """Test remote clients connect without a certificate by default."""
    cert_path, key_path = _write_self_signed_cert(tmp_path)
    cloud.remote._acme = Mock(path_fullchain=cert_path, path_private_key=key_path)

    context = await CREATE_CONTEXT(cloud.remote)

    await _remote_handshake(context, None)


async def _peer_certificate_context(
    cloud: Cloud, path: Path
) -> tuple[SSLContext, tuple[x509.Certificate, ec.EllipticCurvePrivateKey]]:
    """Create the remote context requiring certificates issued by a new client CA."""
    cert_path, key_path = _write_self_signed_cert(path)
    cloud.remote._acme = Mock(path_fullchain=cert_path, path_private_key=key_path)
    client_ca = _make_cert("Client CA")
    ca_path, _ = _write_cert(path, "client_ca", *client_ca)
    cloud.client.prop_remote_ssl_peer_certificate = str(ca_path)
    return await CREATE_CONTEXT(cloud.remote), client_ca


async def test_remote_handshake_trusted_client_certificate(
    cloud: Cloud,
    tmp_path: Path,
) -> None:
    """Test remote clients connect with a certificate issued by the configured CA."""
    context, client_ca = await _peer_certificate_context(cloud, tmp_path)
    client_cert = _write_cert(
        tmp_path, "client", *_make_cert("client", issuer=client_ca)
    )

    await _remote_handshake(context, client_cert)


@pytest.mark.parametrize(
    ("issuer", "error"),
    [
        pytest.param(None, "PEER_DID_NOT_RETURN_A_CERTIFICATE", id="missing"),
        pytest.param("Other CA", "CERTIFICATE_VERIFY_FAILED", id="untrusted"),
    ],
)
async def test_remote_handshake_rejects_client_certificate(
    cloud: Cloud,
    tmp_path: Path,
    issuer: str | None,
    error: str,
) -> None:
    """Test remote clients without a trusted certificate are rejected."""
    context, _ = await _peer_certificate_context(cloud, tmp_path)
    client_cert = issuer and _write_cert(
        tmp_path, "client", *_make_cert("client", issuer=_make_cert(issuer))
    )

    with pytest.raises(SSLError, match=error):
        await _remote_handshake(context, client_cert)


async def test_load_backend_client_certificate_error(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Test a client CA error creates a repair issue without resetting ACME."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    cloud.client.prop_remote_ssl_peer_certificate = "/ssl/client_ca.pem"

    with (
        patch.object(
            cloud.remote,
            "_create_context",
            side_effect=RemoteClientCertificateError("No client CA"),
        ),
        pytest.raises(RemoteClientCertificateError),
    ):
        await cloud.remote.load_backend()

    assert not cloud.remote._acme.call_reset
    assert cloud.remote.certificate_status is CertificateStatus.SSL_CLIENT_CONTEXT_ERROR
    assert cloud.remote._snitun is None
    assert cloud.client.mock_repairs == [
        {
            "identifier": "remote_client_certificate_error",
            "translation_key": "remote_client_certificate_error",
            "placeholders": {"ca_file": "/ssl/client_ca.pem"},
            "severity": "error",
        }
    ]

    await cloud.remote.stop()


async def test_load_backend_clears_client_certificate_repair(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
    mock_timing: None,
) -> None:
    """Test loading the backend clears a previous client CA repair issue."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )
    cloud.client.mock_repairs.append({"identifier": "remote_client_certificate_error"})

    assert await cloud.remote.load_backend()

    assert cloud.client.mock_repairs == []

    await cloud.remote.stop()


@pytest.mark.parametrize("renewal", [False, True])
async def test_certificate_handler_stops_on_client_certificate_error(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    mock_timing: None,
    caplog: pytest.LogCaptureFixture,
    renewal: bool,
) -> None:
    """Test the remote loop stops on a client CA error."""
    error = RemoteClientCertificateError("No client CA")
    if renewal:
        cloud.remote._acme = valid_acme_mock
        cloud.remote._snitun = Mock()

    with (
        patch.object(
            cloud.remote,
            "_certificate_renewal_status",
            return_value=CertificateRenewalStatus.RENEWAL_OVERDUE,
        ),
        patch.object(cloud.remote, "load_backend", side_effect=error),
        patch.object(cloud.remote, "_create_context", side_effect=error),
        patch.object(cloud.remote, "_recreate_backend", side_effect=error),
        patch.object(cloud.remote, "_refresh_certificate_domains"),
        patch.object(cloud.remote, "close_backend") as close_backend,
    ):
        await asyncio.wait_for(cloud.remote._certificate_handler(), timeout=1)

    close_backend.assert_awaited_once()
    assert "Unable to start Remote UI: No client CA" in caplog.text
    assert "Unexpected error" not in caplog.text


async def test_stop_waits_for_backend_close(cloud: Cloud) -> None:
    """Test stop returns only after the remote loop closed the backend."""
    cloud.remote._snitun = Mock()

    with patch.object(cloud.remote, "close_backend") as close_backend:
        cloud.remote._acme_task = asyncio.create_task(
            cloud.remote._certificate_handler()
        )
        await asyncio.sleep(0)
        await cloud.remote.stop()

        close_backend.assert_awaited_once()

    assert cloud.remote._acme_task is None


async def test_load_backend_skips_ari(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    aioclient_mock: AiohttpClientMocker,
    snitun_mock: MockSnitun,
) -> None:
    """Test loading the backend uses the lifetime fallback without ARI."""
    _register_instance(cloud, aioclient_mock)
    valid_acme_mock.renewal_time = utcnow() - timedelta(days=1)

    with patch.object(valid_acme_mock, "suggested_renewal_time") as mock_ari:
        assert await cloud.remote.load_backend()

    mock_ari.assert_not_called()
    assert not valid_acme_mock.call_issue
    assert snitun_mock.call_start


@pytest.mark.parametrize(
    ("expire_in", "should_renew"),
    [(timedelta(days=60), False), (timedelta(days=24), True)],
)
async def test_should_renew_certificates_without_ari(
    cloud: Cloud,
    valid_acme_mock: MockAcme,
    expire_in: timedelta,
    should_renew: bool,
) -> None:
    """Test the renewal check uses only the lifetime fallback without ARI."""
    valid_acme_mock.expire_date = utcnow() + expire_in
    cloud.remote._acme = valid_acme_mock
    cloud.remote._instance_domain = "test.dui.nabu.casa"

    with patch.object(valid_acme_mock, "suggested_renewal_time") as mock_ari:
        status = await cloud.remote._certificate_renewal_status(use_ari=False)

    mock_ari.assert_not_called()
    assert (status is not CertificateRenewalStatus.VALID) is should_renew
