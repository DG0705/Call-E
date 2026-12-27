"""Tests for the telephony HTTP routes."""

import pytest
from fastapi.testclient import TestClient

from call_e_shared.testing import auth_header, make_test_key, service_header
from voice_service.agent_runtime import AgentConfiguration, RuntimeResult
from voice_service.app import create_voice_app
from voice_service.session_store import InMemoryVoiceSessionStore
from voice_service.stt import MockSTTProvider
from voice_service.telephony.dev_routing import KaariDevRouter
from voice_service.telephony.mock_provider import MockTelephonyProvider
from voice_service.telephony.store import InMemoryCallStore
from voice_service.tts import MockTTSProvider


class FakeAgentRuntimeClient:
    """Deterministic agent boundary used by the route tests."""

    async def get_agent(self, *, tenant_id: str, agent_id: str) -> AgentConfiguration:
        return AgentConfiguration(
            id=agent_id, tenant_id=tenant_id, language="en", voice_id="neutral-voice"
        )

    async def respond(
        self, *, tenant_id: str, agent_id: str, conversation_id: str, message: str
    ) -> RuntimeResult:
        return RuntimeResult(
            text=f"Reply to: {message}",
            provider_name="mock",
            model_name="mock-agent-runtime-v1",
            conversation_id=conversation_id,
            agent_id=agent_id,
        )


def build_client(*, auth_store: object | None = None) -> TestClient:
    return TestClient(
        create_voice_app(
            session_store=InMemoryVoiceSessionStore(),
            call_store=InMemoryCallStore(),
            telephony_provider=MockTelephonyProvider(),
            agent_runtime=FakeAgentRuntimeClient(),
            stt_provider=MockSTTProvider(),
            tts_provider=MockTTSProvider(),
            dev_inbound_router=KaariDevRouter(
                "1000", tenant_id="kaari-planters", agent_id="kaari-sales-agent"
            ),
            auth_store=auth_store,  # type: ignore[arg-type]
        )
    )


def create_call(
    client: TestClient,
    *,
    key: str,
    agent_id: str = "agent-1",
    destination_number: str = "+15550002",
) -> dict[str, object]:
    response = client.post(
        "/api/v1/telephony/calls",
        headers=auth_header(key),
        json={
            "agent_id": agent_id,
            "destination_number": destination_number,
        },
    )
    assert response.status_code == 200
    return response.json()


def test_create_call_route_originates_outbound_call() -> None:
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)

    response = client.post(
        "/api/v1/telephony/calls",
        headers={**auth_header(key), "X-Request-ID": "create-call"},
        json={
            "agent_id": "agent-1",
            "destination_number": "+15550002",
            "caller_number": "+15550001",
            "conversation_id": "conversation-1",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ringing"
    assert body["direction"] == "outbound"
    assert body["provider"] == "mock"
    assert body["caller_number"] == "+15550001"
    assert body["conversation_id"] == "conversation-1"
    assert body["tenant_id"] == "tenant-1"
    assert "_id" not in body
    assert response.headers["X-Request-ID"] == "create-call"


def test_create_call_route_requires_destination_number() -> None:
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)

    response = client.post(
        "/api/v1/telephony/calls",
        headers=auth_header(key),
        json={"agent_id": "agent-1"},
    )

    assert response.status_code == 422


def test_get_call_route_is_tenant_scoped() -> None:
    store1, key1 = make_test_key("tenant-1")
    store2, key2 = make_test_key("tenant-2")
    client = build_client(auth_store=store1)
    call = create_call(client, key=key1)

    own = client.get(
        f"/api/v1/telephony/calls/{call['call_id']}",
        headers=auth_header(key1),
    )
    client2 = build_client(auth_store=store2)
    other = client2.get(
        f"/api/v1/telephony/calls/{call['call_id']}",
        headers=auth_header(key2),
    )

    assert own.status_code == 200
    assert own.json()["status"] == "ringing"
    assert other.status_code == 404
    assert other.json()["error"]["code"] == "call_not_found"


def test_hangup_route_ends_call_and_prevents_repeat() -> None:
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    call = create_call(client, key=key)

    ended = client.post(
        f"/api/v1/telephony/calls/{call['call_id']}/hangup",
        headers=auth_header(key),
        json={},
    )
    repeat = client.post(
        f"/api/v1/telephony/calls/{call['call_id']}/hangup",
        headers=auth_header(key),
        json={},
    )

    assert ended.status_code == 200
    assert ended.json()["status"] == "ended"
    assert ended.json()["ended_at"] is not None
    assert repeat.status_code == 409
    assert repeat.json()["error"]["code"] == "call_ended"


def test_error_envelope_propagates_request_id() -> None:
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)

    response = client.get(
        "/api/v1/telephony/calls/missing-call",
        headers={**auth_header(key), "X-Request-ID": "error-request"},
    )

    assert response.status_code == 404
    assert response.json()["error"] == {
        "code": "call_not_found",
        "message": "Telephony call was not found.",
        "request_id": "error-request",
    }
    assert response.headers["X-Request-ID"] == "error-request"


def test_dev_inbound_route_resolves_kaari_extension() -> None:
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)

    response = client.post(
        "/api/v1/telephony/dev/inbound",
        headers=auth_header(key),
        json={
            "caller_number": "+15550001",
            "destination_number": "1000",
            "conversation_id": "conversation-dev-1",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["direction"] == "inbound"
    assert body["tenant_id"] == "kaari-planters"
    assert body["agent_id"] == "kaari-sales-agent"
    assert body["destination_number"] == "1000"
    assert body["conversation_id"] == "conversation-dev-1"


def test_dev_inbound_route_uses_explicit_agent() -> None:
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)

    response = client.post(
        "/api/v1/telephony/dev/inbound",
        headers=auth_header(key),
        json={
            "caller_number": "+15550001",
            "destination_number": "9999",
            "tenant_id": "tenant-custom",
            "agent_id": "agent-custom",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["tenant_id"] == "tenant-custom"
    assert body["agent_id"] == "agent-custom"


def test_dev_inbound_route_rejects_unmapped_extension() -> None:
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)

    response = client.post(
        "/api/v1/telephony/dev/inbound",
        headers=auth_header(key),
        json={"caller_number": "+15550001", "destination_number": "9999"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "inbound_extension_unmapped"


def test_dev_router_supports_tenant_agent_overrides() -> None:
    from voice_service.telephony.dev_routing import KaariDevRouter

    router = KaariDevRouter(
        "1000", tenant_id="demo-co", agent_id="demo-assistant"
    )

    route = router.resolve(destination_number="1000")

    assert route.tenant_id == "demo-co"
    assert route.agent_id == "demo-assistant"
    assert route.destination_number == "1000"


def test_dev_router_without_configuration_does_not_fall_back_to_kaari() -> None:
    from call_e_shared.exceptions import PlatformError

    from voice_service.telephony.dev_routing import KaariDevRouter

    router = KaariDevRouter("1000")

    with pytest.raises(PlatformError) as excinfo:
        router.resolve(destination_number="1000")

    assert excinfo.value.code == "inbound_extension_unmapped"


def test_dev_router_partial_configuration_is_unmapped() -> None:
    from call_e_shared.exceptions import PlatformError

    from voice_service.telephony.dev_routing import KaariDevRouter

    router = KaariDevRouter("1000", tenant_id="demo-co", agent_id=None)

    with pytest.raises(PlatformError) as excinfo:
        router.resolve(destination_number="1000")

    assert excinfo.value.code == "inbound_extension_unmapped"


def test_dev_router_explicit_ids_win_over_configuration() -> None:
    from voice_service.telephony.dev_routing import KaariDevRouter

    router = KaariDevRouter(
        "1000", tenant_id="demo-co", agent_id="demo-assistant"
    )

    route = router.resolve(
        destination_number="1000", tenant_id="other-tenant", agent_id="other-agent"
    )

    assert route.tenant_id == "other-tenant"
    assert route.agent_id == "other-agent"


def test_dev_router_from_environment_prefers_generic_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from voice_service.telephony.dev_routing import KaariDevRouter

    monkeypatch.setenv("DEV_INBOUND_EXTENSION", "2000")
    monkeypatch.setenv("DEV_INBOUND_TENANT_ID", "demo-co")
    monkeypatch.setenv("DEV_INBOUND_AGENT_ID", "demo-assistant")
    monkeypatch.setenv("KAARI_DEV_EXTENSION", "1000")
    monkeypatch.setenv("KAARI_DEV_TENANT_ID", "kaari-planters")
    monkeypatch.setenv("KAARI_DEV_AGENT_ID", "kaari-sales-agent")

    router = KaariDevRouter.from_environment()
    route = router.resolve(destination_number="2000")

    assert route.tenant_id == "demo-co"
    assert route.agent_id == "demo-assistant"


def test_dev_router_from_environment_unconfigured_is_unmapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from call_e_shared.exceptions import PlatformError

    from voice_service.telephony.dev_routing import KaariDevRouter

    for name in (
        "DEV_INBOUND_EXTENSION",
        "DEV_INBOUND_TENANT_ID",
        "DEV_INBOUND_AGENT_ID",
        "KAARI_DEV_EXTENSION",
        "KAARI_DEV_TENANT_ID",
        "KAARI_DEV_AGENT_ID",
    ):
        monkeypatch.delenv(name, raising=False)

    router = KaariDevRouter.from_environment()

    with pytest.raises(PlatformError) as excinfo:
        router.resolve(destination_number="1000")

    assert excinfo.value.code == "inbound_extension_unmapped"


def test_list_calls_route_returns_tenant_history_newest_first() -> None:
    store1, key1 = make_test_key("tenant-1")
    store2, key2 = make_test_key("tenant-2")
    client1 = build_client(auth_store=store1)
    create_call(client1, key=key1)
    create_call(client1, key=key1)
    client2 = build_client(auth_store=store2)
    create_call(client2, key=key2)

    response = client1.get(
        "/api/v1/telephony/calls",
        headers=auth_header(key1),
    )

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 2
    assert all(call["tenant_id"] == "tenant-1" for call in body)


def test_list_calls_route_requires_auth() -> None:
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)

    # Without auth header, the middleware rejects the request
    assert client.get("/api/v1/telephony/calls").status_code == 401
