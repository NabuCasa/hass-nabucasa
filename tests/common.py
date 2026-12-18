"""Test the helper method for writing tests."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from pathlib import Path
from ssl import SSLContext
import threading
from typing import Any
from unittest.mock import Mock

from freezegun.api import (
    FrozenDateTimeFactory,
    StepTickTimeFactory,
    TickingDateTimeFactory,
)
import pytest
from snitun.client.access_list import AccessList

from hass_nabucasa.client import CloudClient
from hass_nabucasa.const import RepairSeverity
from hass_nabucasa.service_discovery import (
    ServiceDiscoveryCacheData,
    ServiceDiscoveryResponse,
)
from hass_nabucasa.utils import utcnow

FROZEN_NOW_AS_TIMESTAMP = 1537185600  # 2018-09-17 12:00:00 UTC

WELL_KNOWN_SERVICE_DISCOVERY_JSON = (
    Path(__file__).parent / "fixtures" / "service_discovery.json"
)

type FreezeTimeFixture = (
    FrozenDateTimeFactory | StepTickTimeFactory | TickingDateTimeFactory
)


def construct_service_discovery_actions(
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return complete set of actions from fixture."""
    with WELL_KNOWN_SERVICE_DISCOVERY_JSON.open() as f:
        fixture_data = json.load(f)

    return {
        **fixture_data["actions"],
        **(overrides or {}),
    }


def prefilled_service_discovery_cache() -> ServiceDiscoveryCacheData:
    """Return a valid service discovery cache holding no actions.

    Action URLs then resolve through the fallback actions, without any request
    being made to the well-known endpoint.
    """
    return ServiceDiscoveryCacheData(
        data=ServiceDiscoveryResponse(actions={}, valid_for=3600, version="test"),
        valid_until=utcnow().timestamp() + 3600,
    )


class MockClient(CloudClient):
    """Interface class for Home Assistant."""

    def __init__(self, base_path, loop, websession) -> None:
        """Initialize MockClient."""
        self._loop = loop
        self._websession = websession
        self._cloudhooks = {}
        self._aiohttp_runner = Mock()
        self.prop_remote_autostart = True
        self.prop_remote_ssl_peer_certificate = None

        self.mock_user = []
        self.mock_dispatcher = []
        self.mock_alexa = []
        self.mock_google = []
        self.mock_webhooks = []
        self.mock_system = []
        self.mock_repairs = []
        self.mock_connection_info = []

        self.mock_return = []
        self._base_path = base_path

        self.pref_should_connect = False

    @property
    def base_path(self) -> Path:
        """Return path to base dir."""
        return self._base_path

    @property
    def loop(self):
        """Return client loop."""
        return self._loop

    @property
    def websession(self):
        """Return client session for aiohttp."""
        return self._websession

    @property
    def client_name(self):
        """Return name of the client, this will be used as the user-agent."""
        return "hass-nabucasa/tests"

    @property
    def aiohttp_runner(self):
        """Return client webinterface aiohttp application."""
        return self._aiohttp_runner

    @property
    def cloudhooks(self):
        """Return list of cloudhooks."""
        return self._cloudhooks

    @property
    def remote_autostart(self) -> bool:
        """Return true if we want start a remote connection."""
        return self.prop_remote_autostart

    @property
    def remote_ssl_peer_certificate(self) -> str | None:
        """Return CA file to verify remote client certificates against, if any."""
        return self.prop_remote_ssl_peer_certificate

    async def cloud_connected(self):
        """Handle cloud connected."""

    async def cloud_disconnected(self):
        """Handle cloud disconnected."""

    async def cloud_started(self):
        """Handle cloud started."""

    async def cloud_stopped(self):
        """Handle stopping."""

    async def logout_cleanups(self):
        """Need nothing to do."""

    def user_message(self, identifier: str, title: str, message: str) -> None:
        """Create a message for user to UI."""
        if self.loop._thread_id != threading.get_ident():
            raise RuntimeError(
                "`CloudClient.user_message` should be called from the event loop"
            )
        self.mock_user.append((identifier, title, message))

    def dispatcher_message(self, identifier: str, data: Any = None) -> None:
        """Send data to dispatcher."""
        self.mock_dispatcher.append((identifier, data))

    async def async_cloud_connect_update(self, connect: bool) -> None:
        """Process cloud remote message to client."""
        self.pref_should_connect = connect

    async def async_alexa_message(self, payload):
        """Process cloud alexa message to client."""
        self.mock_alexa.append(payload)
        return self.mock_return.pop()

    async def async_google_message(self, payload):
        """Process cloud google message to client."""
        self.mock_google.append(payload)
        return self.mock_return.pop()

    async def async_webhook_message(self, payload):
        """Process cloud webhook message to client."""
        self.mock_webhooks.append(payload)
        return self.mock_return.pop()

    async def async_system_message(self, payload):
        """Process cloud system message to client."""
        self.mock_system.append(payload)
        return self.mock_return.pop()

    async def async_cloud_connection_info(self, payload) -> dict[Any, Any]:
        """Process cloud connection info message to client."""
        self.mock_connection_info.append(payload)
        return self.mock_return.pop()

    async def async_cloudhooks_update(self, data):
        """Update internal cloudhooks data."""
        self._cloudhooks = data

    async def async_create_repair_issue(
        self,
        identifier: str,
        translation_key: str,
        *,
        placeholders: dict[str, str] | None = None,
        severity: RepairSeverity = RepairSeverity.WARNING,
    ) -> None:
        """Create a repair issue."""
        self.mock_repairs.append(
            {
                "identifier": identifier,
                "translation_key": translation_key,
                "placeholders": placeholders,
                "severity": severity,
            },
        )

    async def async_delete_repair_issue(self, identifier: str) -> None:
        """Delete a repair issue."""
        issue = next(
            (issue for issue in self.mock_repairs if issue["identifier"] == identifier),
            None,
        )
        if issue is not None:
            self.mock_repairs.remove(issue)

    async def async_reboot_host(self) -> dict[str, Any]:
        """Reboot the host."""
        return {}

    async def async_update_core(self, *, backup: bool) -> dict[str, Any]:
        """Refresh the available updates and update Core to the latest version."""
        return {}


class MockAcme:
    """Mock AcmeHandler."""

    def __init__(self) -> None:
        """Initialize MockAcme."""
        self.is_valid = True
        self.call_issue = False
        self.call_reset = False
        self.call_load = False
        self.call_hardening = False
        self.init_args = None

        self.common_name = None
        self.alternative_names = None
        self.expire_date = None
        self._not_before = None
        self.renewal_time = None
        self.fingerprint = None

        self.domain = None
        self.aliases = []
        self.additional_domains = []
        self.email = "test@nabucasa.inc"

    @property
    def domains(self):
        """Return all domains."""
        return [
            self.domain,
            *(
                name
                for domain in self.additional_domains
                for name in (domain, f"*.{domain}")
            ),
            *self.aliases,
        ]

    def update_domains(self, *, aliases, additional_domains):
        """Set the names for the next certificate order."""
        self.aliases = aliases
        self.additional_domains = additional_domains

    def set_false(self):
        """Set certificate as not valid."""
        self.is_valid = False

    @property
    def certificate_available(self) -> bool:
        """Return true if certificate is available."""
        return self.common_name is not None

    @property
    def is_valid_certificate(self) -> bool:
        """Return True if the certificate is loaded and not expired."""
        return (
            self.is_valid
            and self.certificate_available
            and self.expire_date is not None
            and self.expire_date > utcnow()
        )

    @property
    def not_before(self):
        """Return start of validity, defaulting to a 90 day certificate."""
        if self._not_before is None and self.expire_date is not None:
            return self.expire_date - timedelta(days=90)
        return self._not_before

    @not_before.setter
    def not_before(self, value):
        """Set start of validity."""
        self._not_before = value

    async def suggested_renewal_time(self):
        """Return the suggested renewal time."""
        if isinstance(self.renewal_time, Exception):
            raise self.renewal_time
        return self.renewal_time

    async def issue_certificate(self):
        """Issue a 90 day certificate for the domains."""
        self.call_issue = True
        self.common_name = self.domain
        self.alternative_names = self.domains
        self._not_before = None
        self.expire_date = utcnow() + timedelta(days=90)

    async def reset_acme(self):
        """Reset the account and remove the certificate."""
        self.call_reset = True
        self.common_name = None
        self.alternative_names = None
        self.expire_date = None

    async def load_certificate(self):
        """Load certificate."""
        self.call_load = True

    async def hardening_files(self):
        """Hardening files."""
        self.call_hardening = True

    def __call__(self, *args, **kwargs) -> MockAcme:
        """Init."""
        self.init_args = args
        self.init_kwargs = kwargs
        _, self.domain, self.aliases, *_ = args
        self.additional_domains = kwargs.get("additional_domains") or []
        return self


class MockSnitun:
    """Mock Snitun client."""

    def __init__(self) -> None:
        """Initialize MockAcme."""
        self.call_start = False
        self.call_stop = False
        self.call_connect = False
        self.call_disconnect = False
        self.init_args = None
        self.connect_args = None
        self.connect_kwargs = None
        self.init_kwarg = None
        self.wait_task = asyncio.Event()
        self.ssl_contexts: list[SSLContext] = []

        self.start_access_list = None

    @property
    def is_connected(self):
        """Return if it is connected."""
        return self.call_connect and not self.call_disconnect

    def wait(self):
        """Return waitable object."""
        return self.wait_task.wait()

    async def start(
        self,
        access_list: AccessList | None = None,
    ) -> None:
        """Start snitun."""
        self.start_access_list = access_list
        self.call_start = True

    async def stop(self):
        """Stop snitun."""
        self.call_stop = True

    async def connect(
        self,
        token: bytes,
        aes_key: bytes,
        aes_iv: bytes,
        throttling: int | None = None,
        protocol_version: int = 0,
    ) -> None:
        """Connect snitun."""
        self.call_connect = True
        self.connect_args = [token, aes_key, aes_iv, throttling]
        self.connect_kwargs = {
            "throttling": throttling,
            "protocol_version": protocol_version,
        }

    async def disconnect(self):
        """Disconnect snitun."""
        self.wait_task.set()
        self.call_disconnect = True

    def update_ssl_context(self, context: SSLContext) -> None:
        """Use a new SSL context for new connections."""
        self.ssl_contexts.append(context)

    def __call__(self, *args, **kwarg) -> MockSnitun:
        """Init."""
        self.init_args = args
        self.init_kwarg = kwarg
        return self


def extract_log_messages(caplog: pytest.LogCaptureFixture) -> str:
    """Extract log messages as string from caplog fixture."""
    return "\n".join(
        [
            f"[{record.levelname}] {record.name}: {record.message}"
            for record in caplog.records
            if record.name.startswith("hass_nabucasa")
        ]
    )
