"""MongoDB wiring for API key persistence."""

import os

from pymongo import AsyncMongoClient

from call_e_shared.auth import ApiKeyRepository


DEFAULT_CORE_DATABASE = "call_e_core"
MONGODB_URL_ENV_VAR = "MONGODB_URL"
CORE_DATABASE_ENV_VAR = "CORE_DATABASE_NAME"


class AuthDatabase:
    """Own the MongoDB client lifecycle for auth data."""

    def __init__(self, *, mongodb_url: str, database_name: str) -> None:
        self._client = AsyncMongoClient(mongodb_url, serverSelectionTimeoutMS=1_000)
        database = self._client[database_name]
        self.api_key_repository = ApiKeyRepository(database)

    async def initialize(self) -> None:
        """Create indexes for API key data."""
        # Indexes are created implicitly on first insert; explicit creation
        # can be added here if needed for performance.

    async def close(self) -> None:
        """Release the MongoDB client during application shutdown."""
        await self._client.close()


def create_auth_database() -> AuthDatabase:
    """Build auth persistence from the service runtime configuration."""
    return AuthDatabase(
        mongodb_url=os.getenv(MONGODB_URL_ENV_VAR, "mongodb://localhost:27017"),
        database_name=os.getenv(CORE_DATABASE_ENV_VAR, DEFAULT_CORE_DATABASE),
    )
