"""Exception hierarchy.

Every failure mode this package can hit gets a distinct type so callers can
react programmatically instead of matching on message text.
"""


class XPengMateError(Exception):
    """Base class for every error raised by this package."""


class ConfigurationError(XPengMateError):
    """Missing or contradictory configuration, e.g. absent credentials."""


class CryptoUnavailableError(XPengMateError):
    """An AES operation was requested but no AES backend is importable.

    Raised lazily: pure signing and offline request construction never need it.
    """


class DecryptionError(CryptoUnavailableError):
    """Encrypted material could not be decrypted with the supplied key.

    Almost always means the wrong key or the wrong ciphertext encoding — never
    "retry harder". Password-based decryption is not attempted.
    """


class SigningError(XPengMateError):
    """A signature could not be produced, refused to be produced, or the
    inputs contradict the recovered contract."""


class AuthorizationError(SigningError):
    """XP-Authorization (the TEE-wrapped envelope inside the MAC) could not be
    constructed. This is the one genuinely native dependency on the Android
    side; on iOS the equivalent is a documented offline AES-GCM chain."""


class ProtocolError(XPengMateError):
    """The server answered, but not in a shape we understand."""


class BusinessCodeError(ProtocolError):
    """The server returned a non-success business code in the envelope.

    Carries the raw code and message verbatim so callers can log the server's
    own words rather than a lossy paraphrase.
    """

    def __init__(self, code, msg, endpoint=None):
        self.code = code
        self.msg = msg
        self.endpoint = endpoint
        where = f" [{endpoint}]" if endpoint else ""
        super().__init__(f"business code {code}: {msg}{where}")


class TransportError(XPengMateError):
    """The request could not be completed at the network layer."""


class NotAuthenticatedError(TransportError):
    """Server rejected our credentials (HTTP 401/403 or a known auth code).

    Distinguished from a generic transport failure so the collector can pause
    that account instead of hammering the server with retries.
    """


class MissingCredentialsError(ConfigurationError):
    """A credential needed to sign a request is absent.

    Raised rather than defaulted — an unsigned request would be rejected
    anyway, and the resulting error would be far harder to diagnose.
    """


class NotSupportedYetError(XPengMateError):
    """A capability that cannot be implemented from the evidence available.

    Used for genuinely unavailable data (e.g. battery state-of-health) so that
    callers get a clear, permanent error instead of a permanent empty result.
    """


class SchemaVersionError(XPengMateError):
    """The database was written by a newer build of this package.

    Raised at open time rather than on first write: an older binary running
    against a newer schema produces rows the newer build misreads, and that
    surfaces days later as nonsense statistics rather than as an error.
    """