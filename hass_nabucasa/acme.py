"""Handle ACME and local certificates."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from datetime import datetime, timedelta
import logging
from pathlib import Path
from socket import gaierror
from typing import TYPE_CHECKING
import urllib

from acme import challenges, client, crypto_util, errors, messages
from atomicwrites import atomic_write
import attr
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.extensions import SubjectAlternativeName
from cryptography.x509.oid import NameOID
import josepy as jose
import OpenSSL
from requests.exceptions import RequestException

from .api import CloudApiError
from .const import CertificateStatus
from .utils import seconds_as_dhms, utcnow

FILE_ACCOUNT_KEY = "acme_account.pem"
FILE_PRIVATE_KEY = "remote_private.pem"
FILE_FULLCHAIN = "remote_fullchain.pem"
FILE_REGISTRATION = "acme_reg.json"

ACCOUNT_KEY_SIZE = 2048
PRIVATE_KEY_SIZE = 2048
USER_AGENT = "home-assistant-cloud"
AUTHORIZATION_TIMEOUT = 60

ARI_MAX_RETRY_AFTER = timedelta(hours=12)
ARI_DEFAULT_RETRY_AFTER = timedelta(hours=6)

_LOGGER = logging.getLogger(__name__)


_ACME_CLIENT_EXCEPTIONS = (
    messages.Error,
    errors.Error,
    gaierror,
    # https://github.com/certbot/certbot/blob/9ba139a9ef5f5a9921d2fe8151f9f05e2dfb339f/acme/src/acme/client.py#L727
    # The client raises requests.exceptions.RequestException in case of any issue
    RequestException,
)

if TYPE_CHECKING:
    from . import Cloud, _ClientT


def _raise_if_jws_verification_failed(exception: Exception) -> None:
    """Raise if JWS verification failed."""
    if (
        isinstance(exception, messages.Error)
        and exception.typ == "urn:ietf:params:acme:error:malformed"
        and str(exception.detail).split(" ::", maxsplit=1)[0]
        in {"JWS verification error", "Unable to validate JWS"}
    ):
        raise AcmeJWSVerificationError(
            f"JWS verification failed: {exception}",
        ) from exception


class AcmeClientError(Exception):
    """Raise if a acme client error raise."""


class AcmeChallengeError(AcmeClientError):
    """Raise if a challenge fails."""


class AcmeJWSVerificationError(AcmeClientError):
    """Raise if a JWS verification fails."""


class AcmeNabuCasaError(AcmeClientError):
    """Raise errors on nabucasa API."""


@attr.s
class ChallengeHandler:
    """Handle ACME data over a challenge."""

    challenge = attr.ib(type=messages.ChallengeBody)
    order = attr.ib(type=messages.OrderResource)
    response = attr.ib(type=challenges.ChallengeResponse)
    validation = attr.ib(type=str)
    authorization = attr.ib(type=messages.AuthorizationResource)


class AcmeHandler:
    """Class handle a local certification."""

    def __init__(
        self,
        cloud: Cloud[_ClientT],
        domain: str,
        aliases: list[str],
        email: str,
        status_callback: Callable[[CertificateStatus], None],
        *,
        additional_domains: list[str],
    ) -> None:
        """Initialize local ACME Handler."""
        self.cloud = cloud
        self._account_jwk: jose.JWKRSA | None = None
        self._acme_client: client.ClientV2 | None = None
        self._x509: x509.Certificate | None = None
        self._ari_renewal_time: datetime | None = None
        # Naive local time, like the Retry-After from the acme library
        self._ari_next_check: datetime | None = None

        self._domain = domain
        self._aliases = aliases
        self._additional_domains = additional_domains
        self._email = email
        self._status_callback = status_callback

    def _update_status(self, status: CertificateStatus) -> None:
        """Update certificate status via callback."""
        self._status_callback(status)

    @property
    def acme_directory_url(self) -> str:
        """Return the ACME directory URL."""
        return self.cloud.service_discovery.action_url("acme_directory")

    @property
    def email(self) -> str:
        """Return the email."""
        return self._email

    @property
    def domain(self) -> str:
        """Return the domain."""
        return self._domain

    @property
    def aliases(self) -> list[str]:
        """Return the aliases."""
        return self._aliases

    @property
    def additional_domains(self) -> list[str]:
        """Return the additional Nabu Casa domains of the instance."""
        return self._additional_domains

    @additional_domains.setter
    def additional_domains(self, additional_domains: list[str]) -> None:
        """Set the additional domains for the next certificate order."""
        self._additional_domains = additional_domains

    @property
    def domains(self) -> list[str]:
        """Return the domains."""
        return [
            self._domain,
            f"*.{self._domain}",
            *(
                name
                for domain in self._additional_domains
                for name in (domain, f"*.{domain}")
            ),
            *self._aliases,
        ]

    @property
    def path_account_key(self) -> Path:
        """Return path of account key."""
        return Path(self.cloud.path(FILE_ACCOUNT_KEY))

    @property
    def path_private_key(self) -> Path:
        """Return path of private key."""
        return Path(self.cloud.path(FILE_PRIVATE_KEY))

    @property
    def path_fullchain(self) -> Path:
        """Return path of cert fullchain."""
        return Path(self.cloud.path(FILE_FULLCHAIN))

    @property
    def path_registration_info(self) -> Path:
        """Return path of acme client registration file."""
        return Path(self.cloud.path(FILE_REGISTRATION))

    @property
    def certificate_available(self) -> bool:
        """Return True if a certificate is loaded."""
        return self._x509 is not None

    @property
    def is_valid_certificate(self) -> bool:
        """Validate date of a certificate and return True is valid."""
        if (expire_date := self.expire_date) is None:
            return False
        return expire_date > utcnow()

    @property
    def expire_date(self) -> datetime | None:
        """Return datetime of expire date for certificate."""
        if not self._x509:
            return None
        return self._x509.not_valid_after_utc

    @property
    def not_before(self) -> datetime | None:
        """Return datetime from which the certificate is valid."""
        if not self._x509:
            return None
        return self._x509.not_valid_before_utc

    @property
    def common_name(self) -> str | None:
        """Return CommonName of certificate."""
        if not self._x509:
            return None
        return str(
            self._x509.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value,
        )

    @property
    def alternative_names(self) -> list[str] | None:
        """Return alternative names of certificate."""
        if not self._x509:
            return None

        alternative_names = self._x509.extensions.get_extension_for_class(
            SubjectAlternativeName,
        ).value
        return [str(entry.value) for entry in alternative_names]

    @property
    def fingerprint(self) -> str | None:
        """Return SHA1 hex string as fingerprint."""
        if not self._x509:
            return None
        fingerprint = self._x509.fingerprint(hashes.SHA1())
        return fingerprint.hex()

    def _generate_csr(self) -> bytes:
        """Load or create private key."""
        if self.path_private_key.exists():
            _LOGGER.debug("Load private keyfile: %s", self.path_private_key)
            key_pem = self.path_private_key.read_bytes()
        else:
            _LOGGER.debug("create private keyfile: %s", self.path_private_key)
            key = OpenSSL.crypto.PKey()
            key.generate_key(OpenSSL.crypto.TYPE_RSA, PRIVATE_KEY_SIZE)
            key_pem = OpenSSL.crypto.dump_privatekey(OpenSSL.crypto.FILETYPE_PEM, key)

            self.path_private_key.write_bytes(key_pem)
            self.path_private_key.chmod(0o600)

        return crypto_util.make_csr(key_pem, self.domains)

    def _load_account_key(self) -> None:
        """Load or create account key."""
        if self.path_account_key.exists():
            _LOGGER.debug("Load account keyfile: %s", self.path_account_key)
            pem = self.path_account_key.read_bytes()
            key = serialization.load_pem_private_key(pem, password=None)

        else:
            _LOGGER.debug("Create new RSA keyfile: %s", self.path_account_key)
            key = rsa.generate_private_key(
                public_exponent=65537,
                key_size=ACCOUNT_KEY_SIZE,
            )

            # Store it to file
            pem = key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            self.path_account_key.write_bytes(pem)
            self.path_account_key.chmod(0o600)

        if TYPE_CHECKING:
            assert isinstance(key, rsa.RSAPrivateKey)
        self._account_jwk = jose.JWKRSA(key=jose.ComparableRSAKey(key))

    def _create_client(self) -> None:
        """Create new ACME client."""
        if self.path_registration_info.exists():
            _LOGGER.info("Load exists ACME registration")
            regr = messages.RegistrationResource.json_loads(
                self.path_registration_info.read_text(encoding="utf-8"),
            )

            acme_url = urllib.parse.urlparse(self.acme_directory_url)
            regr_url = urllib.parse.urlparse(regr.uri)

            if acme_url[0] != regr_url[0] or acme_url[1] != regr_url[1]:
                _LOGGER.info("Reset new ACME registration")
                self.path_registration_info.unlink()
                self.path_account_key.unlink()

        # Make sure that account key is loaded
        self._load_account_key()
        assert self._account_jwk is not None

        # Load a exists registration
        if self.path_registration_info.exists():
            try:
                network = client.ClientNetwork(
                    self._account_jwk,
                    account=regr,
                    user_agent=USER_AGENT,
                )
                directory = client.ClientV2.get_directory(
                    url=self.acme_directory_url,
                    net=network,
                )
                self._acme_client = client.ClientV2(directory=directory, net=network)
            except _ACME_CLIENT_EXCEPTIONS as err:
                _raise_if_jws_verification_failed(err)
                raise AcmeClientError(f"Can't connect to ACME server: {err}") from err
            return

        # Create a new registration
        try:
            network = client.ClientNetwork(self._account_jwk, user_agent=USER_AGENT)
            directory = client.ClientV2.get_directory(
                url=self.acme_directory_url,
                net=network,
            )
            self._acme_client = client.ClientV2(directory=directory, net=network)
        except _ACME_CLIENT_EXCEPTIONS as err:
            _raise_if_jws_verification_failed(err)
            raise AcmeClientError(f"Can't connect to ACME server: {err}") from err

        try:
            _LOGGER.info(
                "Register a ACME account with TOS: %s",
                self._acme_client.directory.meta.terms_of_service,
            )
            regr = self._acme_client.new_account(
                messages.NewRegistration.from_data(
                    email=self._email,
                    terms_of_service_agreed=True,
                ),
            )
        except _ACME_CLIENT_EXCEPTIONS as err:
            _raise_if_jws_verification_failed(err)
            raise AcmeClientError(f"Can't register to ACME server: {err}") from err

        # Store registration info
        self.path_registration_info.write_text(
            regr.json_dumps_pretty(),
            encoding="utf-8",
        )
        self.path_registration_info.chmod(0o600)

    def _create_order(self, csr_pem: bytes) -> messages.OrderResource:
        """Initialize domain challenge and return token."""
        _LOGGER.info("Initialize challenge for a new ACME certificate")
        assert self._acme_client is not None
        try:
            return self._acme_client.new_order(csr_pem)
        except _ACME_CLIENT_EXCEPTIONS as err:
            _raise_if_jws_verification_failed(err)
            raise AcmeChallengeError(
                f"Can't order a new ACME challenge: {err}",
            ) from err

    def _start_challenge(self, order: messages.OrderResource) -> list[ChallengeHandler]:
        """Initialize domain challenge and return token."""
        _LOGGER.info("Start challenge for a new ACME certificate")

        # Find DNS challenge
        # pylint: disable=not-an-iterable
        dns_challenges: list[
            tuple[messages.AuthorizationResource, messages.ChallengeBody]
        ] = []
        for auth in order.authorizations:
            for challenge in auth.body.challenges:
                if challenge.typ != "dns-01":
                    continue
                dns_challenges.append((auth, challenge))

        if len(dns_challenges) == 0:
            raise AcmeChallengeError("No pending ACME challenge")

        handlers = []

        for auth, dns_challenge in dns_challenges:
            try:
                response, validation = dns_challenge.response_and_validation(
                    self._account_jwk,
                )
            except _ACME_CLIENT_EXCEPTIONS as err:
                raise AcmeChallengeError(
                    f"Can't validate the new ACME challenge: {err}",
                ) from err
            handlers.append(
                ChallengeHandler(dns_challenge, order, response, validation, auth),
            )

        return handlers

    def _answer_challenge(self, handler: ChallengeHandler) -> None:
        """Answer challenge."""
        _LOGGER.info("Answer challenge for the new ACME certificate")
        if TYPE_CHECKING:
            assert self._acme_client is not None
        try:
            self._acme_client.answer_challenge(handler.challenge, handler.response)
        except _ACME_CLIENT_EXCEPTIONS as err:
            _raise_if_jws_verification_failed(err)
            raise AcmeChallengeError(f"Can't accept ACME challenge: {err}") from err

    def _wait_for_authorization(self, handler: ChallengeHandler) -> None:
        """Wait until the authorization of a challenge is valid."""
        if TYPE_CHECKING:
            assert self._acme_client is not None
        identifier = handler.authorization.body.identifier.value
        # Scope the order to this authorization, the others are not answered yet
        order = handler.order.update(
            body=handler.order.body.update(
                authorizations=[handler.authorization.uri],
            ),
        )
        deadline = datetime.now() + timedelta(seconds=AUTHORIZATION_TIMEOUT)
        try:
            self._acme_client.poll_authorizations(order, deadline)
        except errors.TimeoutError as err:
            raise AcmeChallengeError(
                f"Timeout waiting for ACME authorization of {identifier}"
            ) from err
        except _ACME_CLIENT_EXCEPTIONS as err:
            _raise_if_jws_verification_failed(err)
            raise AcmeChallengeError(
                f"ACME authorization of {identifier} failed: {err}"
            ) from err

    def _finish_challenge(self, order: messages.OrderResource) -> None:
        """Wait until challenge is finished."""
        # Wait until it's authorize and fetch certification
        if TYPE_CHECKING:
            assert self._acme_client is not None
        deadline = datetime.now() + timedelta(seconds=90)
        try:
            order = self._acme_client.poll_authorizations(order, deadline)
            order = self._acme_client.finalize_order(
                order,
                deadline,
                fetch_alternative_chains=True,
            )
        except _ACME_CLIENT_EXCEPTIONS as err:
            _raise_if_jws_verification_failed(err)
            raise AcmeChallengeError(f"Wait of ACME challenge fails: {err}") from err
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected exception while finalizing order")
            raise AcmeChallengeError(
                "Unexpected exception while finalizing order",
            ) from None

        # Cleanup the old stuff
        if self.path_fullchain.exists():
            _LOGGER.info("Renew old certificate: %s", self.path_fullchain)
            self.path_fullchain.unlink()
        else:
            _LOGGER.info("Create new certificate: %s", self.path_fullchain)

        with atomic_write(self.path_fullchain, overwrite=True) as fp:
            fp.write(order.fullchain_pem)
        self.path_fullchain.chmod(0o600)

    def _fetch_renewal_time(self) -> tuple[datetime | None, datetime]:
        """Fetch the renewal time suggested by the ACME server (RFC 9773)."""
        if self._x509 is None:
            return None, datetime.now()

        try:
            if self._acme_client is None:
                self._create_client()
            if TYPE_CHECKING:
                assert self._acme_client is not None

            cert_pem = self._x509.public_bytes(serialization.Encoding.PEM)
            renewal_time, retry_after = self._acme_client.renewal_time(cert_pem)
        except AcmeClientError:
            raise
        except (*_ACME_CLIENT_EXCEPTIONS, jose.DeserializationError, ValueError) as err:
            _raise_if_jws_verification_failed(err)
            raise AcmeClientError(f"Can't fetch ACME renewal info: {err}") from err
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected error fetching ACME renewal info")
            raise AcmeClientError(f"Can't fetch ACME renewal info: {err}") from err
        return renewal_time, retry_after

    async def suggested_renewal_time(self) -> datetime | None:
        """Return the renewal time suggested by the ACME server.

        The answer is reused until the Retry-After of the server has passed.
        Returns None if no certificate is loaded or the ACME server does not
        provide renewal information.
        """
        if self._ari_next_check is not None and datetime.now() < self._ari_next_check:
            return self._ari_renewal_time

        try:
            self._ari_renewal_time, check_after = await self.cloud.run_executor(
                self._fetch_renewal_time
            )
            self._ari_next_check = min(
                check_after, datetime.now() + ARI_MAX_RETRY_AFTER
            )
        except Exception:
            self._ari_renewal_time = None
            self._ari_next_check = datetime.now() + ARI_DEFAULT_RETRY_AFTER
            raise

        return self._ari_renewal_time

    async def load_certificate(self) -> None:
        """Get x509 Cert-Object."""
        if self._x509:
            # The certificate is already loaded
            return

        self._update_status(CertificateStatus.LOADING)

        def _load_cert() -> x509.Certificate | None:
            """Load certificate in a thread."""
            if not self.path_fullchain.exists():
                # The certificate is not available
                return None
            return x509.load_pem_x509_certificate(self.path_fullchain.read_bytes())

        try:
            self._x509 = await self.cloud.run_executor(_load_cert)
            if self._x509:
                self._update_status(CertificateStatus.LOADED)
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected exception loading certificate")
            self._update_status(CertificateStatus.ERROR)

    def _revoke_certificate(self) -> None:
        """Revoke certificate."""
        if not self.path_fullchain.exists():
            _LOGGER.warning("Can't revoke a certificate that does not exist")
            return

        if self._acme_client is None:
            _LOGGER.error("No acme client")
            return

        fullchain = OpenSSL.crypto.load_certificate(
            OpenSSL.crypto.FILETYPE_PEM,
            self.path_fullchain.read_bytes(),
        ).to_cryptography()

        _LOGGER.info("Revoke certificate")
        try:
            # https://letsencrypt.org/docs/revoking/#specifying-a-reason-code
            self._acme_client.revoke(fullchain, 4)
        except errors.ConflictError:
            pass
        except _ACME_CLIENT_EXCEPTIONS as err:
            # Ignore errors where certificate did not exist
            if "No such certificate" in str(err):  # noqa: SIM114
                pass
            # Ignore errors where certificate has expired
            elif "Certificate is expired" in str(err):  # noqa: SIM114
                pass
            # Ignore errors where unrecognized issuer (happens dev/prod switch)
            elif "Certificate from unrecognized issuer" in str(err):
                pass
            else:
                raise AcmeClientError(f"Can't revoke certificate: {err}") from err

    def _deactivate_account(self) -> None:
        """Deactivate account."""
        if not self.path_registration_info.exists() or self._acme_client is None:
            return

        _LOGGER.info("Load exists ACME registration")
        regr = messages.RegistrationResource.json_loads(
            self.path_registration_info.read_text(encoding="utf-8"),
        )

        try:
            self._acme_client.deactivate_registration(regr)
        except _ACME_CLIENT_EXCEPTIONS as err:
            raise AcmeClientError(f"Can't deactivate account: {err}") from err

    def _have_any_file(self) -> bool:
        return (
            self.path_registration_info.exists()
            or self.path_account_key.exists()
            or self.path_fullchain.exists()
            or self.path_private_key.exists()
        )

    def _remove_files(self) -> None:
        self.path_registration_info.unlink(missing_ok=True)
        self.path_account_key.unlink(missing_ok=True)
        self.path_fullchain.unlink(missing_ok=True)
        self.path_private_key.unlink(missing_ok=True)

    async def issue_certificate(self) -> None:
        """Create/Update certificate."""
        self._update_status(CertificateStatus.ACME_ACCOUNT_CREATING)

        if not self._acme_client:
            await self.cloud.run_executor(self._create_client)

        self._update_status(CertificateStatus.ACME_ACCOUNT_CREATED)

        # Initialize challenge / new certificate
        self._update_status(CertificateStatus.CSR_GENERATING)
        csr = await self.cloud.run_executor(self._generate_csr)

        self._update_status(CertificateStatus.CHALLENGE_PENDING)
        order = await self.cloud.run_executor(self._create_order, csr)

        self._update_status(CertificateStatus.CHALLENGE_CREATED)
        dns_challenges: list[ChallengeHandler] = await self.cloud.run_executor(
            self._start_challenge,
            order,
        )

        published: str | None = None
        try:
            for challenge in dns_challenges:
                # Update DNS
                self._update_status(CertificateStatus.CHALLENGE_DNS_UPDATING)
                try:
                    async with asyncio.timeout(30):
                        await self.cloud.instance.create_dns_challenge_record(
                            value=challenge.validation
                        )
                    published = challenge.validation
                    self._update_status(CertificateStatus.CHALLENGE_DNS_UPDATED)
                except (TimeoutError, AssertionError, CloudApiError) as err:
                    self._update_status(CertificateStatus.CHALLENGE_DNS_FAILED)
                    raise AcmeNabuCasaError(
                        f"Can't set challenge token to Nabu Casa DNS: {err!r}",
                    ) from err

                # Wait for DNS propagation and answer challenge
                self._update_status(CertificateStatus.CHALLENGE_DNS_PROPAGATING)
                try:
                    _LOGGER.info(
                        "Waiting %s for publishing DNS to ACME provider",
                        seconds_as_dhms(60),
                    )
                    await asyncio.sleep(60)

                    self._update_status(CertificateStatus.CHALLENGE_ANSWERING)
                    await self.cloud.run_executor(self._answer_challenge, challenge)
                    self._update_status(CertificateStatus.CHALLENGE_ANSWERED)

                    self._update_status(CertificateStatus.CHALLENGE_VALIDATING)
                    await self.cloud.run_executor(
                        self._wait_for_authorization, challenge
                    )
                    self._update_status(CertificateStatus.CHALLENGE_VALIDATED)
                except AcmeClientError:
                    self._update_status(CertificateStatus.CHALLENGE_ANSWER_FAILED)
                    raise
                except Exception:  # pylint: disable=broad-except
                    _LOGGER.exception("Unexpected exception while answering challenge")
                    self._update_status(CertificateStatus.CHALLENGE_UNEXPECTED_ERROR)
                    raise AcmeChallengeError(
                        "Unexpected error answering challenge",
                    ) from None
        finally:
            # Cleanup DNS challenge records
            if published is not None:
                self._update_status(CertificateStatus.CHALLENGE_CLEANUP)
                try:
                    async with asyncio.timeout(30):
                        # Each record replaces the previous one, so only the
                        # last published value needs to be cleaned up
                        await self.cloud.instance.cleanup_dns_challenge_record(
                            value=published,
                        )
                except (TimeoutError, CloudApiError) as err:
                    _LOGGER.error(
                        "Failed to clean up challenge from Nabu Casa DNS: %r", err
                    )

        # Finish validation
        self._update_status(CertificateStatus.CERTIFICATE_FINALIZING)
        try:
            await self.cloud.run_executor(self._finish_challenge, order)
        except AcmeChallengeError as err:
            self._update_status(CertificateStatus.CERTIFICATE_FINALIZATION_FAILED)
            raise AcmeNabuCasaError(f"Could not finish challenge - {err}") from err

        # Replace the previous certificate and its renewal info
        self._x509 = None
        self._ari_renewal_time = None
        self._ari_next_check = None
        await self.load_certificate()

    async def reset_acme(self) -> None:
        """Revoke and deactivate acme certificate/account."""
        _LOGGER.info("Revoke and deactivate ACME user/certificate")
        if (
            self._acme_client is None
            and self._account_jwk is None
            and self._x509 is None
            and not await self.cloud.run_executor(self._have_any_file)
        ):
            _LOGGER.info("ACME user/certificates already cleaned up")
            return

        try:
            if not self._acme_client:
                await self.cloud.run_executor(self._create_client)
            with contextlib.suppress(AcmeClientError):
                await self.cloud.run_executor(self._revoke_certificate)
            with contextlib.suppress(AcmeClientError):
                await self.cloud.run_executor(self._deactivate_account)
        except AcmeClientError as err:
            _LOGGER.warning(
                "Unable to revoke and deactivate ACME user/certificate: %s",
                err,
            )
        finally:
            self._acme_client = None
            self._account_jwk = None
            self._x509 = None
            await self.cloud.run_executor(self._remove_files)

    async def hardening_files(self) -> None:
        """Control permission on files."""

        def _control() -> None:
            # Set file permission to 0600
            if self.path_account_key.exists():
                self.path_account_key.chmod(0o600)
            if self.path_registration_info.exists():
                self.path_registration_info.chmod(0o600)
            if self.path_fullchain.exists():
                self.path_fullchain.chmod(0o600)
            if self.path_private_key.exists():
                self.path_private_key.chmod(0o600)

        try:
            await self.cloud.run_executor(_control)
        except OSError:
            _LOGGER.warning("Can't check and hardening file permission")
