"""Test ACME handler functionality."""

from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from socket import gaierror
from unittest.mock import AsyncMock, Mock, call, patch

from acme import challenges, errors, messages
import josepy as jose
import pytest
from requests.exceptions import RequestException

from hass_nabucasa import CertificateStatus, Cloud
from hass_nabucasa.acme import (
    AcmeChallengeError,
    AcmeClientError,
    AcmeHandler,
    AcmeJWSVerificationError,
    AcmeNabuCasaError,
    _raise_if_jws_verification_failed,
)
from hass_nabucasa.api import CloudApiNonRetryableError
from hass_nabucasa.instance_api import InstanceApiError

from .common import FreezeTimeFixture


@pytest.mark.parametrize(
    "error",
    [
        messages.Error(
            typ="urn:ietf:params:acme:error:malformed",
            detail="JWS verification error",
        ),
        messages.Error(
            typ="urn:ietf:params:acme:error:malformed",
            detail="Unable to validate JWS",
        ),
        messages.Error(
            typ="urn:ietf:params:acme:error:malformed",
            detail="Unable to validate JWS :: Invalid Content-Type header on",
        ),
    ],
)
def test_raise_if_jws_verification_failed_should_raise(error):
    """Test _raise_if_jws_verification_failed raises exception for JWS errors."""
    with pytest.raises(AcmeJWSVerificationError, match="JWS verification failed"):
        _raise_if_jws_verification_failed(error)


@pytest.mark.parametrize(
    "error",
    [
        messages.Error(
            typ="urn:ietf:params:acme:error:malformed",
            detail="Some other malformed reason",
        ),
        messages.Error(
            typ="about:blank",
            detail="JWS verification error",
        ),
        ValueError("Some other error"),
    ],
)
def test_raise_if_jws_verification_failed_should_not_raise(error):
    """Test _raise_if_jws_verification_failed does not raise for non-JWS errors."""
    _raise_if_jws_verification_failed(error)


def test_acme_handler_generate_csr_domains(cloud: Cloud) -> None:
    """Test _generate_csr uses the domain, its wildcard and the aliases."""
    handler = AcmeHandler(
        cloud,
        "test.example.com",
        ["alias.example.com"],
        "test@example.com",
        Mock(),
        additional_domains=[],
    )

    with (
        patch("pathlib.Path.exists", return_value=True),
        patch("pathlib.Path.read_bytes", return_value=b"key"),
        patch("hass_nabucasa.acme.crypto_util.make_csr") as mock_make_csr,
    ):
        handler._generate_csr()

    mock_make_csr.assert_called_once_with(
        b"key",
        [
            "test.example.com",
            "*.test.example.com",
            "alias.example.com",
        ],
    )


def test_acme_handler_generate_csr_additional_domains(cloud: Cloud) -> None:
    """Test _generate_csr adds each additional domain with its wildcard."""
    handler = AcmeHandler(
        cloud,
        "test.example.com",
        ["alias.example.com"],
        "test@example.com",
        Mock(),
        additional_domains=["new.example.com"],
    )

    with (
        patch("pathlib.Path.exists", return_value=True),
        patch("pathlib.Path.read_bytes", return_value=b"key"),
        patch("hass_nabucasa.acme.crypto_util.make_csr") as mock_make_csr,
    ):
        handler._generate_csr()

    assert handler.additional_domains == ["new.example.com"]
    mock_make_csr.assert_called_once_with(
        b"key",
        [
            "test.example.com",
            "*.test.example.com",
            "new.example.com",
            "*.new.example.com",
            "alias.example.com",
        ],
    )


def test_acme_handler_set_additional_domains(cloud: Cloud) -> None:
    """Test setting the additional domains changes the next order only."""
    handler = AcmeHandler(
        cloud,
        "test.example.com",
        ["alias.example.com"],
        "test@example.com",
        Mock(),
        additional_domains=[],
    )
    account_jwk = handler._account_jwk = Mock()
    certificate = handler._x509 = Mock()

    handler.additional_domains = ["new.example.com"]

    assert handler.domain == "test.example.com"
    assert handler.domains == [
        "test.example.com",
        "*.test.example.com",
        "new.example.com",
        "*.new.example.com",
        "alias.example.com",
    ]
    assert handler._account_jwk is account_jwk
    assert handler._x509 is certificate


def test_acme_handler_create_client_jws_error_existing_registration(
    cloud: Cloud,
) -> None:
    """Test _create_client handles JWS error when registration exists."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )

    registration_data = '{"uri": "https://acme-v99.api.letsencrypt.org/acme/acct/1"}'

    with (
        patch("hass_nabucasa.acme.client.ClientV2") as mock_clientv2,
        patch("hass_nabucasa.acme.client.ClientNetwork"),
        patch("pathlib.Path.exists", return_value=True),
        patch("pathlib.Path.read_text", return_value=registration_data),
        patch("pathlib.Path.unlink"),
        patch(
            "hass_nabucasa.acme.messages.RegistrationResource.json_loads"
        ) as mock_json_loads,
        patch.object(handler, "_load_account_key"),
    ):
        mock_regr = Mock()
        mock_regr.uri = "https://acme-v99.api.letsencrypt.org/acme/acct/1"
        mock_json_loads.return_value = mock_regr

        handler._account_jwk = Mock()

        jws_error = messages.Error(
            typ="urn:ietf:params:acme:error:malformed",
            detail="JWS verification error",
        )

        mock_clientv2.get_directory.side_effect = jws_error

        with pytest.raises(AcmeJWSVerificationError):
            handler._create_client()


@pytest.mark.parametrize(
    "error_detail,error_location",
    [
        ("Unable to validate JWS", "get_directory"),
        ("JWS verification error", "new_account"),
    ],
)
def test_acme_handler_create_client_jws_error_no_registration(
    cloud: Cloud,
    error_detail: str,
    error_location: str,
) -> None:
    """Test _create_client handles JWS errors when no registration exists."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )

    with (
        patch("hass_nabucasa.acme.client.ClientV2") as mock_clientv2,
        patch("hass_nabucasa.acme.client.ClientNetwork"),
        patch("pathlib.Path.exists", return_value=False),
        patch.object(handler, "_load_account_key"),
        patch("pathlib.Path.write_text"),
        patch("pathlib.Path.chmod"),
    ):
        handler._account_jwk = Mock()

        jws_error = messages.Error(
            typ="urn:ietf:params:acme:error:malformed",
            detail=error_detail,
        )

        if error_location == "get_directory":
            mock_clientv2.get_directory.side_effect = jws_error
        else:
            mock_directory = Mock()
            mock_directory.meta.terms_of_service = "https://example.com/tos"
            mock_clientv2.get_directory.return_value = mock_directory

            mock_client_instance = Mock()
            mock_client_instance.directory = mock_directory
            mock_clientv2.return_value = mock_client_instance
            mock_client_instance.new_account.side_effect = jws_error

        with pytest.raises(AcmeJWSVerificationError):
            handler._create_client()


@pytest.mark.parametrize(
    ("exception_type", "exception_args"),
    [
        (gaierror, ("getaddrinfo failed",)),
        (RequestException, ("Connection timeout",)),
    ],
)
def test_acme_handler_create_client_network_errors(
    cloud: Cloud,
    exception_type: type[Exception],
    exception_args: tuple,
) -> None:
    """Test _create_client handles network errors (gaierror, RequestException)."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )

    with (
        patch("hass_nabucasa.acme.client.ClientV2") as mock_clientv2,
        patch("hass_nabucasa.acme.client.ClientNetwork"),
        patch("pathlib.Path.exists", return_value=False),
        patch.object(handler, "_load_account_key"),
    ):
        handler._account_jwk = Mock()

        # Simulate network error during directory retrieval
        mock_clientv2.get_directory.side_effect = exception_type(*exception_args)

        with pytest.raises(AcmeClientError, match="Can't connect to ACME server"):
            handler._create_client()


@pytest.mark.parametrize(
    ("exception_type", "exception_args"),
    [
        (gaierror, ("DNS resolution failed",)),
        (RequestException, ("Network unreachable",)),
    ],
)
def test_acme_handler_create_order_network_errors(
    cloud: Cloud,
    exception_type: type[Exception],
    exception_args: tuple,
) -> None:
    """Test _create_order handles network errors (gaierror, RequestException)."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )

    mock_client = Mock()
    handler._acme_client = mock_client

    # Simulate network error during order creation
    mock_client.new_order.side_effect = exception_type(*exception_args)

    with pytest.raises(AcmeChallengeError, match="Can't order a new ACME challenge"):
        handler._create_order(b"test_csr")


@pytest.mark.parametrize(
    ("exception_type", "exception_args"),
    [
        (gaierror, ("DNS lookup failed",)),
        (RequestException, ("Connection error",)),
    ],
)
def test_acme_handler_answer_challenge_network_errors(
    cloud: Cloud,
    exception_type: type[Exception],
    exception_args: tuple,
) -> None:
    """Test _answer_challenge handles network errors (gaierror, RequestException)."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )

    mock_client = Mock()
    handler._acme_client = mock_client

    mock_challenge_handler = Mock()
    mock_challenge_handler.challenge = Mock()
    mock_challenge_handler.response = Mock()

    # Simulate network error during challenge answer
    mock_client.answer_challenge.side_effect = exception_type(*exception_args)

    with pytest.raises(AcmeChallengeError, match="Can't accept ACME challenge"):
        handler._answer_challenge(mock_challenge_handler)


def _authorization(
    status: messages.Status,
    challenge_error: messages.Error | None = None,
) -> messages.AuthorizationResource:
    """Return an authorization resource with a single DNS challenge."""
    return messages.AuthorizationResource(
        uri="https://example.com/acme/authz/1",
        body=messages.Authorization(
            identifier=messages.Identifier(
                typ=messages.IDENTIFIER_FQDN, value="test.example.com"
            ),
            status=status,
            challenges=(
                messages.ChallengeBody(
                    chall=challenges.DNS01(token=b"t" * 16),
                    status=status,
                    error=challenge_error,
                ),
            ),
        ),
    )


def _challenge_handler() -> Mock:
    """Return a challenge handler for an order with two authorizations."""
    return Mock(
        order=messages.OrderResource(
            uri="https://example.com/acme/order/1",
            body=messages.Order(
                authorizations=[
                    "https://example.com/acme/authz/1",
                    "https://example.com/acme/authz/2",
                ],
            ),
        ),
        authorization=_authorization(messages.STATUS_PENDING),
    )


def test_acme_handler_wait_for_authorization_valid(cloud: Cloud) -> None:
    """Test _wait_for_authorization polls only the authorization of the challenge."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._acme_client = Mock()

    handler._wait_for_authorization(_challenge_handler())

    order, _ = handler._acme_client.poll_authorizations.call_args.args
    assert list(order.body.authorizations) == ["https://example.com/acme/authz/1"]


def test_acme_handler_wait_for_authorization_invalid(cloud: Cloud) -> None:
    """Test _wait_for_authorization raises when the authorization is invalid."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._acme_client = Mock()
    handler._acme_client.poll_authorizations.side_effect = errors.ValidationError(
        [
            _authorization(
                messages.STATUS_INVALID,
                messages.Error(detail="Incorrect TXT record"),
            )
        ]
    )

    with pytest.raises(
        AcmeChallengeError,
        match=r"(?s)test\.example\.com failed: .*Incorrect TXT record",
    ):
        handler._wait_for_authorization(_challenge_handler())


def test_acme_handler_wait_for_authorization_timeout(cloud: Cloud) -> None:
    """Test _wait_for_authorization raises when the authorization stays pending."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._acme_client = Mock()
    handler._acme_client.poll_authorizations.side_effect = errors.TimeoutError()

    with pytest.raises(AcmeChallengeError, match="Timeout waiting"):
        handler._wait_for_authorization(_challenge_handler())


@pytest.mark.parametrize(
    ("exception_type", "exception_args"),
    [
        (gaierror, ("DNS lookup failed",)),
        (RequestException, ("Connection error",)),
    ],
)
def test_acme_handler_wait_for_authorization_network_errors(
    cloud: Cloud,
    exception_type: type[Exception],
    exception_args: tuple,
) -> None:
    """Test _wait_for_authorization handles network errors."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._acme_client = Mock()
    handler._acme_client.poll_authorizations.side_effect = exception_type(
        *exception_args
    )

    with pytest.raises(
        AcmeChallengeError, match=r"ACME authorization of test\.example\.com failed"
    ):
        handler._wait_for_authorization(_challenge_handler())


def test_acme_handler_wait_for_authorization_jws_error(cloud: Cloud) -> None:
    """Test _wait_for_authorization raises JWS errors instead of wrapping them."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._acme_client = Mock()
    handler._acme_client.poll_authorizations.side_effect = messages.Error(
        typ="urn:ietf:params:acme:error:malformed",
        detail="JWS verification error",
    )

    with pytest.raises(AcmeJWSVerificationError, match="JWS verification failed"):
        handler._wait_for_authorization(_challenge_handler())


def test_acme_handler_finish_challenge_jws_error(cloud: Cloud) -> None:
    """Test _finish_challenge raises JWS errors instead of wrapping them."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._acme_client = Mock()
    handler._acme_client.poll_authorizations.side_effect = messages.Error(
        typ="urn:ietf:params:acme:error:malformed",
        detail="Unable to validate JWS",
    )

    with pytest.raises(AcmeJWSVerificationError, match="JWS verification failed"):
        handler._finish_challenge(Mock())


async def test_acme_handler_issue_certificate_waits_for_each_authorization(
    cloud: Cloud,
) -> None:
    """Test issue_certificate waits for each authorization before the next record."""
    status_callback = Mock()
    handler = AcmeHandler(
        cloud,
        "test.example.com",
        ["alias.example.com"],
        "test@example.com",
        status_callback,
        additional_domains=[],
    )
    handler._acme_client = Mock()
    order = Mock()
    first = Mock(validation="first")
    second = Mock(validation="second")
    manager = Mock()
    manager.attach_mock(AsyncMock(), "set_dns")
    manager.attach_mock(AsyncMock(), "cleanup_dns")
    status_during_wait = []
    manager.wait.side_effect = lambda _: status_during_wait.append(
        status_callback.call_args
    )

    with (
        patch.object(handler, "_generate_csr"),
        patch.object(handler, "_create_order", return_value=order),
        patch.object(handler, "_start_challenge", return_value=[first, second]),
        patch.object(handler, "_answer_challenge", manager.answer),
        patch.object(handler, "_wait_for_authorization", manager.wait),
        patch.object(handler, "_finish_challenge", manager.finish),
        patch.object(handler, "load_certificate", AsyncMock()),
        patch.object(cloud.instance, "create_dns_challenge_record", manager.set_dns),
        patch.object(
            cloud.instance, "cleanup_dns_challenge_record", manager.cleanup_dns
        ),
        patch("hass_nabucasa.acme.asyncio.sleep", AsyncMock()),
    ):
        await handler.issue_certificate()

    assert manager.mock_calls == [
        call.set_dns(value="first"),
        call.answer(first),
        call.wait(first),
        call.set_dns(value="second"),
        call.answer(second),
        call.wait(second),
        call.cleanup_dns(value="second"),
        call.finish(order),
    ]
    assert status_during_wait == [call(CertificateStatus.CHALLENGE_VALIDATING)] * 2
    assert (
        status_callback.mock_calls.count(call(CertificateStatus.CHALLENGE_VALIDATED))
        == 2
    )


@pytest.mark.parametrize(
    (
        "answer_error",
        "wait_error",
        "expected_error",
        "expected_status",
        "match",
    ),
    [
        (
            None,
            AcmeChallengeError("boom"),
            AcmeChallengeError,
            CertificateStatus.CHALLENGE_ANSWER_FAILED,
            "boom",
        ),
        (
            messages.Error(
                typ="urn:ietf:params:acme:error:malformed",
                detail="JWS verification error",
            ),
            None,
            AcmeJWSVerificationError,
            CertificateStatus.CHALLENGE_ANSWER_FAILED,
            "JWS verification failed",
        ),
        (
            RuntimeError("boom"),
            None,
            AcmeChallengeError,
            CertificateStatus.CHALLENGE_UNEXPECTED_ERROR,
            "Unexpected error answering challenge",
        ),
    ],
)
async def test_acme_handler_issue_certificate_stops_on_challenge_failure(
    cloud: Cloud,
    answer_error: Exception | None,
    wait_error: Exception | None,
    expected_error: type[Exception],
    expected_status: CertificateStatus,
    match: str,
) -> None:
    """Test issue_certificate stops at the first failed challenge."""
    status_callback = Mock()
    handler = AcmeHandler(
        cloud,
        "test.example.com",
        ["alias.example.com"],
        "test@example.com",
        status_callback,
        additional_domains=[],
    )
    handler._acme_client = Mock()
    handler._acme_client.answer_challenge.side_effect = answer_error
    dns_challenges = [Mock(validation="first"), Mock(validation="second")]

    with (
        patch.object(handler, "_generate_csr"),
        patch.object(handler, "_create_order"),
        patch.object(handler, "_start_challenge", return_value=dns_challenges),
        patch.object(handler, "_wait_for_authorization", side_effect=wait_error),
        patch.object(handler, "_finish_challenge") as mock_finish,
        patch.object(handler, "load_certificate", AsyncMock()),
        patch.object(
            cloud.instance, "create_dns_challenge_record", AsyncMock()
        ) as mock_create,
        patch.object(
            cloud.instance, "cleanup_dns_challenge_record", AsyncMock()
        ) as mock_cleanup,
        patch("hass_nabucasa.acme.asyncio.sleep", AsyncMock()),
        pytest.raises(expected_error, match=match),
    ):
        await handler.issue_certificate()

    mock_create.assert_awaited_once_with(value="first")
    mock_cleanup.assert_awaited_once_with(value="first")
    mock_finish.assert_not_called()
    assert call(expected_status) in status_callback.mock_calls
    assert call(CertificateStatus.CERTIFICATE_FINALIZING) not in (
        status_callback.mock_calls
    )


@pytest.mark.parametrize(
    ("answer_error", "expected_cleanup", "expectation"),
    [
        (None, "second", nullcontext()),
        (AcmeChallengeError("boom"), "first", pytest.raises(AcmeChallengeError)),
        (RuntimeError("boom"), "first", pytest.raises(AcmeChallengeError)),
    ],
)
async def test_acme_handler_issue_certificate_cleans_up_published_record(
    cloud: Cloud,
    answer_error: Exception | None,
    expected_cleanup: str,
    expectation: AbstractContextManager,
) -> None:
    """Test issue_certificate cleans up the last DNS record it published."""
    handler = AcmeHandler(
        cloud,
        "test.example.com",
        ["alias.example.com"],
        "test@example.com",
        Mock(),
        additional_domains=[],
    )
    handler._acme_client = Mock()
    dns_challenges = [Mock(validation="first"), Mock(validation="second")]

    with (
        patch.object(handler, "_generate_csr"),
        patch.object(handler, "_create_order"),
        patch.object(handler, "_start_challenge", return_value=dns_challenges),
        patch.object(handler, "_answer_challenge", side_effect=answer_error),
        patch.object(handler, "_wait_for_authorization"),
        patch.object(handler, "_finish_challenge"),
        patch.object(handler, "load_certificate", AsyncMock()),
        patch.object(cloud.instance, "create_dns_challenge_record", AsyncMock()),
        patch.object(
            cloud.instance, "cleanup_dns_challenge_record", AsyncMock()
        ) as mock_cleanup,
        patch("hass_nabucasa.acme.asyncio.sleep", AsyncMock()),
        expectation,
    ):
        await handler.issue_certificate()

    mock_cleanup.assert_awaited_once_with(value=expected_cleanup)


async def test_acme_handler_issue_certificate_replaces_loaded_certificate(
    cloud: Cloud,
) -> None:
    """Test issue_certificate loads the new certificate over the previous one."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._acme_client = Mock()
    handler._x509 = Mock()
    handler._ari_renewal_time = Mock()
    handler._ari_next_check = Mock()
    new_cert = Mock()

    with (
        patch.object(handler, "_generate_csr"),
        patch.object(handler, "_create_order"),
        patch.object(handler, "_start_challenge", return_value=[]),
        patch.object(handler, "_finish_challenge"),
        patch("pathlib.Path.exists", return_value=True),
        patch("pathlib.Path.read_bytes"),
        patch(
            "hass_nabucasa.acme.x509.load_pem_x509_certificate",
            return_value=new_cert,
        ),
    ):
        await handler.issue_certificate()

    assert handler._x509 is new_cert
    assert handler._ari_renewal_time is None
    assert handler._ari_next_check is None


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        InstanceApiError("Failed to fetch: (500) "),
        CloudApiNonRetryableError("Subscription expired", code="expired"),
    ],
    ids=["timeout", "api-error", "coded-api-error"],
)
async def test_acme_handler_issue_certificate_skips_cleanup_without_record(
    cloud: Cloud,
    error: Exception,
) -> None:
    """Test a failed DNS record publish fails the issue without a cleanup."""
    status_callback = Mock()
    handler = AcmeHandler(
        cloud,
        "test.example.com",
        [],
        "test@example.com",
        status_callback,
        additional_domains=[],
    )
    handler._acme_client = Mock()

    with (
        patch.object(handler, "_generate_csr"),
        patch.object(handler, "_create_order"),
        patch.object(
            handler, "_start_challenge", return_value=[Mock(validation="first")]
        ),
        patch.object(
            cloud.instance,
            "create_dns_challenge_record",
            AsyncMock(side_effect=error),
        ),
        patch.object(
            cloud.instance, "cleanup_dns_challenge_record", AsyncMock()
        ) as mock_cleanup,
        pytest.raises(AcmeNabuCasaError) as exc_info,
    ):
        await handler.issue_certificate()

    assert str(exc_info.value) == (
        f"Can't set challenge token to Nabu Casa DNS: {error!r}"
    )
    mock_cleanup.assert_not_awaited()
    status_callback.assert_any_call(CertificateStatus.CHALLENGE_DNS_FAILED)


@pytest.mark.parametrize(
    "cleanup_error",
    [
        InstanceApiError("Failed to fetch: (500) "),
        CloudApiNonRetryableError("Subscription expired", code="expired"),
    ],
    ids=["api-error", "coded-api-error"],
)
@pytest.mark.parametrize(
    ("answer_error", "expectation"),
    [
        (None, nullcontext()),
        (
            AcmeChallengeError("boom"),
            pytest.raises(AcmeChallengeError, match="boom"),
        ),
    ],
    ids=["issued", "answer-failed"],
)
async def test_acme_handler_issue_certificate_cleanup_api_error(
    cloud: Cloud,
    caplog: pytest.LogCaptureFixture,
    answer_error: Exception | None,
    expectation: AbstractContextManager,
    cleanup_error: Exception,
) -> None:
    """Test a failed DNS record cleanup is logged without changing the outcome."""
    handler = AcmeHandler(
        cloud,
        "test.example.com",
        [],
        "test@example.com",
        Mock(),
        additional_domains=[],
    )
    handler._acme_client = Mock()

    with (
        patch.object(handler, "_generate_csr"),
        patch.object(handler, "_create_order"),
        patch.object(
            handler, "_start_challenge", return_value=[Mock(validation="first")]
        ),
        patch.object(handler, "_answer_challenge", side_effect=answer_error),
        patch.object(handler, "_wait_for_authorization"),
        patch.object(handler, "_finish_challenge"),
        patch.object(handler, "load_certificate", AsyncMock()),
        patch.object(cloud.instance, "create_dns_challenge_record", AsyncMock()),
        patch.object(
            cloud.instance,
            "cleanup_dns_challenge_record",
            AsyncMock(side_effect=cleanup_error),
        ),
        patch("hass_nabucasa.acme.asyncio.sleep", AsyncMock()),
        expectation,
    ):
        await handler.issue_certificate()

    assert (
        f"Failed to clean up challenge from Nabu Casa DNS: {cleanup_error!r}"
        in caplog.text
    )


@pytest.mark.parametrize(
    ("exception_type", "exception_args"),
    [
        (gaierror, ("Connection error",)),
        (RequestException, ("Timeout during poll",)),
    ],
)
def test_acme_handler_deactivate_account_network_errors(
    cloud: Cloud,
    exception_type: type[Exception],
    exception_args: tuple,
) -> None:
    """Test _deactivate_account handles network errors (gaierror, RequestException)."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )

    mock_client = Mock()
    handler._acme_client = mock_client

    registration_data = '{"uri": "https://acme-v99.api.letsencrypt.org/acme/acct/1"}'

    with (
        patch("pathlib.Path.exists", return_value=True),
        patch("pathlib.Path.read_text", return_value=registration_data),
        patch(
            "hass_nabucasa.acme.messages.RegistrationResource.json_loads"
        ) as mock_json_loads,
    ):
        mock_regr = Mock()
        mock_json_loads.return_value = mock_regr

        # Simulate network error during account deactivation
        mock_client.deactivate_registration.side_effect = exception_type(
            *exception_args
        )

        with pytest.raises(AcmeClientError, match="Can't deactivate account"):
            handler._deactivate_account()


@pytest.mark.parametrize(
    "error", [AcmeClientError("boom"), AcmeJWSVerificationError("boom")]
)
async def test_acme_handler_reset_acme_cleans_up_without_client(
    cloud: Cloud,
    error: AcmeClientError,
) -> None:
    """Test reset removes the local ACME data when the client can't be created."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._account_jwk = Mock()

    with (
        patch.object(handler, "_create_client", side_effect=error),
        patch.object(handler, "_revoke_certificate") as mock_revoke,
        patch.object(handler, "_deactivate_account") as mock_deactivate,
        patch.object(handler, "_remove_files") as mock_remove_files,
    ):
        await handler.reset_acme()

    mock_revoke.assert_not_called()
    mock_deactivate.assert_not_called()
    mock_remove_files.assert_called_once()
    assert handler._account_jwk is None


async def test_acme_handler_suggested_renewal_time_no_certificate(
    cloud: Cloud,
) -> None:
    """Test suggested_renewal_time returns None without a certificate."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._acme_client = Mock()

    assert await handler.suggested_renewal_time() is None
    handler._acme_client.renewal_time.assert_not_called()


async def test_acme_handler_suggested_renewal_time(cloud: Cloud) -> None:
    """Test suggested_renewal_time returns the time from the ACME server."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._x509 = Mock(public_bytes=Mock(return_value=b"cert"))
    handler._acme_client = Mock()
    renewal_time = datetime(2018, 10, 1, tzinfo=UTC)
    handler._acme_client.renewal_time.return_value = (renewal_time, datetime.now())

    assert await handler.suggested_renewal_time() == renewal_time
    handler._acme_client.renewal_time.assert_called_once_with(b"cert")


async def test_acme_handler_suggested_renewal_time_reused_until_retry_after(
    cloud: Cloud,
    frozen_time: FreezeTimeFixture,
) -> None:
    """Test suggested_renewal_time is reused until the Retry-After has passed."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._x509 = Mock(public_bytes=Mock(return_value=b"cert"))
    handler._acme_client = Mock()
    renewal_time = datetime(2026, 10, 1, tzinfo=UTC)
    handler._acme_client.renewal_time.return_value = (
        renewal_time,
        datetime.now() + timedelta(hours=1),
    )

    assert await handler.suggested_renewal_time() == renewal_time
    assert await handler.suggested_renewal_time() == renewal_time
    assert handler._acme_client.renewal_time.call_count == 1

    frozen_time.tick(timedelta(hours=1, seconds=1))

    assert await handler.suggested_renewal_time() == renewal_time
    assert handler._acme_client.renewal_time.call_count == 2


async def test_acme_handler_suggested_renewal_time_creates_client(
    cloud: Cloud,
) -> None:
    """Test suggested_renewal_time creates the ACME client when needed."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._x509 = Mock(public_bytes=Mock(return_value=b"cert"))
    mock_client = Mock()
    mock_client.renewal_time.return_value = (None, datetime.now())

    def _create_client() -> None:
        handler._acme_client = mock_client

    with patch.object(
        handler, "_create_client", side_effect=_create_client
    ) as mock_create:
        assert await handler.suggested_renewal_time() is None

    mock_create.assert_called_once()


@pytest.mark.parametrize(
    "exception",
    [
        jose.DeserializationError("bad registration"),
        ValueError("bad account key"),
    ],
)
async def test_acme_handler_suggested_renewal_time_client_errors(
    cloud: Cloud,
    exception: Exception,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test suggested_renewal_time wraps errors creating the ACME client."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._x509 = Mock(public_bytes=Mock(return_value=b"cert"))

    with (
        patch.object(handler, "_create_client", side_effect=exception),
        pytest.raises(AcmeClientError, match="Can't fetch ACME renewal info"),
    ):
        await handler.suggested_renewal_time()

    assert "Unexpected error" not in caplog.text


async def test_acme_handler_suggested_renewal_time_client_error_passthrough(
    cloud: Cloud,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test ACME client errors from creating the client are raised unchanged."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._x509 = Mock(public_bytes=Mock(return_value=b"cert"))
    error = AcmeClientError("Can't connect to ACME server")

    with (
        patch.object(handler, "_create_client", side_effect=error),
        pytest.raises(AcmeClientError) as exc_info,
    ):
        await handler.suggested_renewal_time()

    assert exc_info.value is error
    assert "Unexpected error" not in caplog.text


@pytest.mark.parametrize(
    "exception",
    [
        OSError("permission denied"),
        TypeError("password required"),
        RuntimeError("boom"),
    ],
)
async def test_acme_handler_suggested_renewal_time_unexpected_errors(
    cloud: Cloud,
    exception: Exception,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test unexpected errors are logged and wrapped."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._x509 = Mock(public_bytes=Mock(return_value=b"cert"))

    with (
        patch.object(handler, "_create_client", side_effect=exception),
        pytest.raises(AcmeClientError, match="Can't fetch ACME renewal info"),
    ):
        await handler.suggested_renewal_time()

    assert "Unexpected error fetching ACME renewal info" in caplog.text


@pytest.mark.parametrize(
    "exception",
    [
        errors.ARIError("failed", datetime(2018, 10, 1, tzinfo=UTC)),
        RequestException("Network error"),
        gaierror("DNS resolution failed"),
        jose.DeserializationError("bad json"),
    ],
)
async def test_acme_handler_suggested_renewal_time_errors(
    cloud: Cloud,
    exception: Exception,
) -> None:
    """Test suggested_renewal_time wraps ACME errors."""
    handler = AcmeHandler(
        cloud, "test.example.com", [], "test@example.com", Mock(), additional_domains=[]
    )
    handler._x509 = Mock(public_bytes=Mock(return_value=b"cert"))
    handler._acme_client = Mock()
    handler._acme_client.renewal_time.side_effect = exception

    with pytest.raises(AcmeClientError, match="Can't fetch ACME renewal info"):
        await handler.suggested_renewal_time()
