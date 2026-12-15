from enum import StrEnum
from pathlib import Path

from openfoodfacts import Environment
from pydantic import Field
from pydantic_settings import BaseSettings

PROJECT_DIR = Path(__file__).parent.parent


class LoggingLevel(StrEnum):
    NOTSET = "NOTSET"
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"

    def to_int(self):
        if self is LoggingLevel.NOTSET:
            return 0
        elif self is LoggingLevel.DEBUG:
            return 10
        elif self is LoggingLevel.INFO:
            return 20
        elif self is LoggingLevel.WARNING:
            return 30
        elif self is LoggingLevel.ERROR:
            return 40
        elif self is LoggingLevel.CRITICAL:
            return 50


class Settings(BaseSettings):
    sentry_dns: str | None = None
    log_level: LoggingLevel = LoggingLevel.INFO
    postgres_host: str = "localhost"
    postgres_db: str = "postgres"
    postgres_user: str = "postgres"
    postgres_password: str = "postgres"
    postgres_port: int = 5432
    cors_allow_origins: list[str] = Field(default_factory=list)
    off_tld: Environment = Environment.net
    environment: str = "dev"
    # Local development only: lets a request name the user it acts as, with
    # the X-Dev-User-Id / X-Dev-Moderator headers, instead of carrying an Open
    # Food Facts session cookie (see app.middleware.auth). Off unless set, and
    # it must stay off anywhere reachable from outside a developer's machine:
    # it is impersonation by header, with nothing to stop a caller claiming
    # moderator rights.
    auth_dev_users: bool = False
    # The Open Food Facts Keycloak realm (openfoodfacts-auth) whose access
    # tokens we accept as `Authorization: Bearer <token>`, alongside the Open
    # Food Facts session cookie - e.g.
    # https://auth.openfoodfacts.org/realms/openfoodfacts. Unset, Keycloak
    # tokens are not accepted at all (see app.middleware.auth).
    keycloak_issuer: str | None = None
    # The audience those tokens must carry. Keycloak puts "account" in every
    # access token of a user with the default roles, which is what the other
    # Open Food Facts services check too.
    keycloak_audience: str = "account"
    # Where to fetch the realm's signing keys, when it is not the standard
    # Keycloak location under `keycloak_issuer`. Only useful in local dev,
    # where the issuer in the tokens is a host name the API container cannot
    # reach.
    keycloak_jwks_url: str | None = None
    migration_dir: Path = PROJECT_DIR / "migrations"


settings = Settings()
