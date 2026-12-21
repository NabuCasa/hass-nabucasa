"""Tests for Instance API."""

import re
from typing import Any

from aiohttp import ClientError
import pytest
from syrupy import SnapshotAssertion

from hass_nabucasa import Cloud
from hass_nabucasa.instance_api import (
    InstanceApiError,
)
from tests.common import extract_log_messages
from tests.utils.aiohttp import AiohttpClientMocker

API_HOSTNAME = "example.com"


@pytest.mark.parametrize(
    "exception,mockargs,exception_msg",
    [
        [
            InstanceApiError,
            {"status": 500, "text": "Internal Server Error"},
            "Failed to parse API response (status: 500)",
        ],
        [
            InstanceApiError,
            {"status": 429, "text": "Too fast"},
            "Failed to parse API response (status: 429)",
        ],
        [
            InstanceApiError,
            {"exc": TimeoutError()},
            "Timeout reached while calling API",
        ],
        [
            InstanceApiError,
            {"exc": ClientError("boom!")},
            "Failed to fetch: boom!",
        ],
        [
            InstanceApiError,
            {"exc": Exception("boom!")},
            "Unexpected error while calling API: boom!",
        ],
    ],
    ids=["500-error", "429-error", "timeout", "client-error", "unexpected-error"],
)
async def test_connection_endpoint_problems(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
    exception: Exception,
    mockargs: dict[str, Any],
    snapshot: SnapshotAssertion,
    exception_msg: str,
    caplog: pytest.LogCaptureFixture,
):
    """Test problems with connection endpoint."""
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/connection",
        **mockargs,
    )

    with pytest.raises(exception, match=re.escape(exception_msg)):
        await cloud.instance.connection()

    assert snapshot == extract_log_messages(caplog)


@pytest.mark.parametrize(
    "exception,mockargs,exception_msg",
    [
        [
            InstanceApiError,
            {"status": 500, "text": "Internal Server Error"},
            "Failed to fetch: (500) ",
        ],
        [
            InstanceApiError,
            {"status": 429, "text": "Too fast"},
            "Failed to fetch: (429) ",
        ],
        [
            InstanceApiError,
            {"exc": TimeoutError()},
            "Timeout reached while calling API",
        ],
        [
            InstanceApiError,
            {"exc": ClientError("boom!")},
            "Failed to fetch: boom!",
        ],
        [
            InstanceApiError,
            {"exc": Exception("boom!")},
            "Unexpected error while calling API: boom!",
        ],
    ],
    ids=["500-error", "429-error", "timeout", "client-error", "unexpected-error"],
)
async def test_cleanup_dns_challenge_record_endpoint_problems(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
    exception: Exception,
    mockargs: dict[str, Any],
    snapshot: SnapshotAssertion,
    exception_msg: str,
    caplog: pytest.LogCaptureFixture,
):
    """Test problems with cleanup_dns_challenge_record endpoint."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/dns_challenge_cleanup",
        **mockargs,
    )

    with pytest.raises(exception, match=re.escape(exception_msg)):
        await cloud.instance.cleanup_dns_challenge_record(value="challenge-value")

    assert snapshot == extract_log_messages(caplog)


@pytest.mark.parametrize(
    "exception,mockargs,exception_msg",
    [
        [
            InstanceApiError,
            {"status": 500, "text": "Internal Server Error"},
            "Failed to fetch: (500) ",
        ],
        [
            InstanceApiError,
            {"status": 429, "text": "Too fast"},
            "Failed to fetch: (429) ",
        ],
        [
            InstanceApiError,
            {"exc": TimeoutError()},
            "Timeout reached while calling API",
        ],
        [
            InstanceApiError,
            {"exc": ClientError("boom!")},
            "Failed to fetch: boom!",
        ],
        [
            InstanceApiError,
            {"exc": Exception("boom!")},
            "Unexpected error while calling API: boom!",
        ],
    ],
    ids=["500-error", "429-error", "timeout", "client-error", "unexpected-error"],
)
async def test_create_dns_challenge_record_endpoint_problems(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
    exception: Exception,
    mockargs: dict[str, Any],
    snapshot: SnapshotAssertion,
    exception_msg: str,
    caplog: pytest.LogCaptureFixture,
):
    """Test problems with create_dns_challenge_record endpoint."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/dns_challenge_txt",
        **mockargs,
    )

    with pytest.raises(exception, match=re.escape(exception_msg)):
        await cloud.instance.create_dns_challenge_record(value="challenge-value")

    assert snapshot == extract_log_messages(caplog)


async def test_connection_endpoint_success(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
):
    """Test successful connection endpoint."""
    expected_result = {"connected": True, "details": {}}

    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/connection",
        json=expected_result,
    )

    result = await cloud.instance.connection()

    assert result == expected_result
    assert snapshot == extract_log_messages(caplog)


async def test_cleanup_dns_challenge_record_endpoint_success(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
):
    """Test successful cleanup_dns_challenge_record endpoint."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/dns_challenge_cleanup",
        json={},
    )

    result = await cloud.instance.cleanup_dns_challenge_record(value="challenge-value")

    assert result is None
    assert snapshot == extract_log_messages(caplog)


async def test_create_dns_challenge_record_endpoint_success(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
):
    """Test successful create_dns_challenge_record endpoint."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/dns_challenge_txt",
        json={},
    )

    result = await cloud.instance.create_dns_challenge_record(value="challenge-value")

    assert result is None
    assert snapshot == extract_log_messages(caplog)


async def test_ping_targets_endpoint_success(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
):
    """Test successful ping_targets endpoint."""
    expected_result = {
        "targets": [
            {"ip": "1.2.3.4", "location": "us-east"},
            {"ip": "5.6.7.8", "location": "eu-west"},
        ],
        "timeout": 3000,
        "count": 2,
    }

    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/remote_ping_targets",
        json=expected_result,
    )

    result = await cloud.instance.ping_targets()

    assert result == expected_result
    assert snapshot == extract_log_messages(caplog)


@pytest.mark.parametrize(
    "exception,mockargs,exception_msg",
    [
        [
            InstanceApiError,
            {"status": 500, "text": "Internal Server Error"},
            "Failed to parse API response (status: 500)",
        ],
        [
            InstanceApiError,
            {"exc": TimeoutError()},
            "Timeout reached while calling API",
        ],
        [
            InstanceApiError,
            {"exc": ClientError("boom!")},
            "Failed to fetch: boom!",
        ],
    ],
    ids=["500-error", "timeout", "client-error"],
)
async def test_ping_targets_endpoint_problems(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
    exception: Exception,
    mockargs: dict[str, Any],
    snapshot: SnapshotAssertion,
    exception_msg: str,
    caplog: pytest.LogCaptureFixture,
):
    """Test problems with ping_targets endpoint."""
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/remote_ping_targets",
        **mockargs,
    )

    with pytest.raises(exception, match=re.escape(exception_msg)):
        await cloud.instance.ping_targets()

    assert snapshot == extract_log_messages(caplog)


async def test_register_with_ping_result(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
):
    """Test register endpoint with ping_result."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )

    ping_result = [
        {"ip": "1.2.3.4", "avg": 10.5},
        {"ip": "5.6.7.8", "avg": 20.3},
    ]

    result = await cloud.instance.register(ping_result=ping_result)

    assert result["domain"] == "test.dui.nabu.casa"
    assert result["server"] == "rest-remote.nabu.casa"

    # Verify the request body contained ping_result
    register_calls = [
        call for call in aioclient_mock.mock_calls if "register" in str(call[1])
    ]
    assert len(register_calls) == 1
    assert register_calls[0][2] == {"ping_result": ping_result}


async def test_register_without_ping_result(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
):
    """Test register endpoint without ping_result (backward compatible)."""
    aioclient_mock.post(
        f"https://{cloud.api_server}/instance/register",
        json={
            "domain": "test.dui.nabu.casa",
            "email": "test@nabucasa.inc",
            "server": "rest-remote.nabu.casa",
        },
    )

    result = await cloud.instance.register()

    assert result["domain"] == "test.dui.nabu.casa"

    # Verify no jsondata was sent
    register_calls = [
        call for call in aioclient_mock.mock_calls if "register" in str(call[1])
    ]
    assert len(register_calls) == 1
    assert register_calls[0][2] is None


async def test_domain(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
):
    """Test the domain endpoint returns only the certificate names."""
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

    assert await cloud.instance.domain() == {
        "domain": "test.dui.nabu.casa",
        "alias": ["example.com"],
        "additional_domains": ["new.ui.nabu.casa"],
    }
    assert aioclient_mock.mock_calls[-1][0] == "GET"


@pytest.mark.parametrize(
    "lists",
    [{}, {"alias": None, "additional_domains": None}],
    ids=["missing", "null"],
)
async def test_domain_empty_lists(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
    lists: dict[str, Any],
):
    """Test a missing or null list is returned as an empty one."""
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/domain",
        json={"domain": "test.dui.nabu.casa", **lists},
    )

    assert await cloud.instance.domain() == {
        "domain": "test.dui.nabu.casa",
        "alias": [],
        "additional_domains": [],
    }


async def test_domain_not_registered(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
):
    """Test the domain endpoint raises when the instance isn't registered."""
    aioclient_mock.get(
        f"https://{cloud.api_server}/instance/domain",
        status=404,
        json={"message": "Instance is not registered"},
    )

    with pytest.raises(InstanceApiError):
        await cloud.instance.domain()


@pytest.mark.parametrize(
    "details",
    [
        {"alias": ["example.com"]},
        {"domain": "test.dui.nabu.casa", "additional_domains": "new.ui.nabu.casa"},
        {"domain": "test.dui.nabu.casa", "alias": [1]},
    ],
    ids=["missing_domain", "additional_domains_not_list", "alias_not_strings"],
)
async def test_domain_invalid_response(
    aioclient_mock: AiohttpClientMocker,
    cloud: Cloud,
    details: dict[str, Any],
):
    """Test the domain endpoint raises on an invalid response."""
    aioclient_mock.get(f"https://{cloud.api_server}/instance/domain", json=details)

    with pytest.raises(InstanceApiError, match="Invalid response"):
        await cloud.instance.domain()
