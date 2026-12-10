"""veFaaS Web-function credentials; never consult local AWS credential files."""
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Lock
from typing import Mapping, Optional, Tuple


class TosCredentialsUnavailable(RuntimeError):
    def __init__(self):
        super().__init__("TOS IAM credentials are unavailable from the veFaaS runtime.")


@dataclass(frozen=True, repr=False)
class TosCredentials:
    access_key: str
    secret_key: str
    session_token: str

    def __repr__(self) -> str:
        return "TosCredentials(<redacted>)"


class VefaasRoleCredentials:
    """Bind injected credentials to requests and cache briefly for background work.

    veFaaS does not supply an expiration header or a refresh endpoint in its Web
    function contract. The cache lifetime below is an application reuse limit,
    not an asserted STS expiration. Fresh requests supply the latest credentials.
    """

    HEADER_NAMES = (
        "x-faas-access-key-id",
        "x-faas-secret-access-key",
        "x-faas-session-token",
    )
    BACKGROUND_CACHE_SECONDS = 300

    def __init__(self, *, trusted_runtime: bool):
        self.trusted_runtime = trusted_runtime
        # None means background work; (None,) explicitly denies this request.
        self._scope: ContextVar[Optional[Tuple[Optional[TosCredentials]]]] = ContextVar(
            "tos_role_credentials", default=None
        )
        self._lock = Lock()
        self._latest: Optional[TosCredentials] = None
        self._received_at = 0.0

    @contextmanager
    def bind(self, headers: Mapping[str, str]):
        credentials = None
        if self.trusted_runtime:
            values = tuple(headers.get(name, "").strip() for name in self.HEADER_NAMES)
            if all(values):
                credentials = TosCredentials(*values)
                with self._lock:
                    self._latest = credentials
                    self._received_at = time.monotonic()
        token = self._scope.set((credentials,))
        try:
            yield credentials is not None
        finally:
            self._scope.reset(token)

    def get(self) -> TosCredentials:
        scope = self._scope.get()
        if scope is not None and scope[0] is None:
            raise TosCredentialsUnavailable()
        with self._lock:
            if (
                self._latest is not None
                and time.monotonic() - self._received_at < self.BACKGROUND_CACHE_SECONDS
            ):
                return self._latest
        # An active request can finish with its original credentials when idle.
        if scope is not None and scope[0] is not None:
            return scope[0]
        raise TosCredentialsUnavailable()

    @property
    def available(self) -> bool:
        try:
            self.get()
            return True
        except TosCredentialsUnavailable:
            return False
