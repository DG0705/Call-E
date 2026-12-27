"""Test doubles for auth-service tests."""

from dataclasses import dataclass

from call_e_shared.testing import FakeApiKeyStore


@dataclass
class FakeAuthDatabase:
    api_key_repository: FakeApiKeyStore


ADMIN_TOKEN = "test-admin-token"
