from call_e_shared import AuthContext

import pytest


def test_auth_context_defaults_to_anonymous() -> None:
    context = AuthContext()

    assert context.subject_id is None
    assert context.session_id is None
    assert context.is_authenticated is False


def test_auth_context_supports_future_session_identity() -> None:
    context = AuthContext(subject_id="subject-123", session_id="session-123")

    assert context.is_authenticated is True


# --- TenantAuthMiddleware service-token comparison -------------------------


def _build_service_token_app(token: str):  # type: ignore[no-untyped-def]
    """Minimal app guarded by TenantAuthMiddleware with a service token set."""
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from call_e_shared.auth_middleware import (
        TenantAuthMiddleware,
        is_service_call,
    )

    class _EmptyStore:
        async def get_key_by_hash(self, key_hash: str) -> None:
            return None

        async def update_last_used(self, key_id: str) -> None:
            return None

    app = FastAPI()
    app.add_middleware(TenantAuthMiddleware, store=_EmptyStore(), service_token=token)

    @app.get("/probe")
    async def probe(request: Request) -> dict[str, object]:
        return {"is_service_call": is_service_call(request)}

    return TestClient(app)


def test_service_token_correct_value_is_accepted() -> None:
    client = _build_service_token_app("s3cret-token")

    response = client.get("/probe", headers={"X-Service-Token": "s3cret-token"})

    assert response.status_code == 200
    assert response.json() == {"is_service_call": True}


def test_service_token_wrong_value_is_rejected() -> None:
    client = _build_service_token_app("s3cret-token")

    # Wrong token must NOT authenticate as a service call; with no Authorization
    # header it falls through to tenant-key auth and is rejected with 401.
    response = client.get("/probe", headers={"X-Service-Token": "wrong-token"})

    assert response.status_code == 401


def test_service_token_comparison_is_constant_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard against regressing to a timing-leaky ``==`` comparison."""
    import call_e_shared.auth_middleware as middleware

    calls: list[tuple[bytes, bytes]] = []
    real_compare = middleware.hmac.compare_digest

    def _recording_compare(a: object, b: object) -> bool:
        calls.append((a, b))  # type: ignore[arg-type]
        return real_compare(a, b)  # type: ignore[arg-type]

    monkeypatch.setattr(middleware.hmac, "compare_digest", _recording_compare)  # type: ignore[attr-defined]
    client = _build_service_token_app("s3cret-token")

    response = client.get("/probe", headers={"X-Service-Token": "s3cret-token"})

    assert response.status_code == 200
    assert calls, "service token must be compared with hmac.compare_digest"
    assert calls[0] == (b"s3cret-token", b"s3cret-token")

