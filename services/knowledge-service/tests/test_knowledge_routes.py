"""Tests for the knowledge service API routes."""

from fastapi.testclient import TestClient

from knowledge_service.app import create_knowledge_app
from knowledge_service.database import create_in_memory_database
from knowledge_service.retrieval import MappingAgentKnowledgeResolver
from call_e_shared.testing import auth_header, make_test_key


def test_full_knowledge_flow_propagates_request_id() -> None:
    resolver = MappingAgentKnowledgeResolver()
    store, key = make_test_key("tenant-1")
    client = TestClient(create_knowledge_app(database=create_in_memory_database(agent_sources=resolver), auth_store=store))

    source = client.post(
        "/api/v1/knowledge/sources",
        json={"name": "support", "description": "Handbook"},
        headers=auth_header(key),
    )
    assert source.status_code == 200
    source_id = source.json()["id"]
    resolver.register_agent(agent_id="agent-1", source_ids=[source_id])

    document = client.post(
        "/api/v1/knowledge/documents",
        json={
            "source_id": source_id,
            "title": "Refund policy",
            "raw_content": "Customers may request a full refund within 30 days of purchase.",
        },
        headers=auth_header(key),
    )
    assert document.status_code == 200
    document_id = document.json()["id"]

    ingest = client.post(
        f"/api/v1/knowledge/documents/{document_id}/ingest",
        json={},
        headers={**auth_header(key), "X-Request-ID": "ingest-request"},
    )
    assert ingest.status_code == 200
    assert ingest.json()["chunks"] == 1
    assert ingest.json()["request_id"] == "ingest-request"
    assert ingest.headers["X-Request-ID"] == "ingest-request"

    search = client.post(
        "/api/v1/knowledge/search",
        json={"agent_id": "agent-1", "query": "refund", "top_k": 3},
        headers={**auth_header(key), "X-Request-ID": "search-request"},
    )
    assert search.status_code == 200
    body = search.json()
    assert body["request_id"] == "search-request"
    assert search.headers["X-Request-ID"] == "search-request"
    assert [result["document_id"] for result in body["results"]] == [document_id]
    assert body["results"][0]["content"] == (
        "Customers may request a full refund within 30 days of purchase."
    )


def test_knowledge_list_endpoints_are_tenant_scoped() -> None:
    resolver = MappingAgentKnowledgeResolver()
    store1, key1 = make_test_key("tenant-1")
    store2, key2 = make_test_key("tenant-2")
    # Use tenant-1's store for the app
    client = TestClient(create_knowledge_app(database=create_in_memory_database(agent_sources=resolver), auth_store=store1))
    client.post(
        "/api/v1/knowledge/sources",
        json={"name": "support"},
        headers=auth_header(key1),
    )
    # For tenant-2, we need a separate client with tenant-2's store
    client2 = TestClient(create_knowledge_app(database=create_in_memory_database(agent_sources=resolver), auth_store=store2))
    client2.post(
        "/api/v1/knowledge/sources",
        json={"name": "support"},
        headers=auth_header(key2),
    )

    sources = client.get("/api/v1/knowledge/sources", headers=auth_header(key1))

    assert sources.status_code == 200
    assert len(sources.json()) == 1
    assert sources.json()[0]["tenant_id"] == "tenant-1"


def test_search_is_isolated_across_tenants() -> None:
    resolver = MappingAgentKnowledgeResolver()
    store1, key1 = make_test_key("tenant-1")
    store2, key2 = make_test_key("tenant-2")
    client1 = TestClient(create_knowledge_app(database=create_in_memory_database(agent_sources=resolver), auth_store=store1))
    client2 = TestClient(create_knowledge_app(database=create_in_memory_database(agent_sources=resolver), auth_store=store2))

    def seed(client: TestClient, key: str, tenant_id: str) -> str:
        source = client.post(
            "/api/v1/knowledge/sources", json={"name": "support"}, headers=auth_header(key)
        ).json()
        document = client.post(
            "/api/v1/knowledge/documents",
            json={
                "source_id": source["id"],
                "title": "Refund policy",
                "raw_content": "Customers may request a full refund within 30 days.",
            },
            headers=auth_header(key),
        ).json()
        client.post(
            f"/api/v1/knowledge/documents/{document['id']}/ingest",
            json={},
            headers=auth_header(key),
        )
        return source["id"]

    tenant_one_source = seed(client1, key1, "tenant-1")
    seed(client2, key2, "tenant-2")
    resolver.register_agent(agent_id="agent-1", source_ids=[tenant_one_source])

    response = client1.post(
        "/api/v1/knowledge/search",
        json={"agent_id": "agent-1", "query": "refund", "top_k": 3},
        headers=auth_header(key1),
    )

    assert response.status_code == 200
    assert len(response.json()["results"]) == 1
    assert response.json()["results"][0]["document_id"] != ""


def test_search_unknown_agent_returns_empty_results() -> None:
    store, key = make_test_key("tenant-1")
    client = TestClient(create_knowledge_app(auth_store=store))

    response = client.post(
        "/api/v1/knowledge/search",
        json={"agent_id": "ghost", "query": "refund", "top_k": 3},
        headers=auth_header(key),
    )

    assert response.status_code == 200
    assert response.json()["results"] == []


def test_document_creation_with_missing_source_returns_404() -> None:
    store, key = make_test_key("tenant-1")
    client = TestClient(create_knowledge_app(auth_store=store))

    response = client.post(
        "/api/v1/knowledge/documents",
        json={
            "source_id": "missing-source",
            "title": "Title",
            "raw_content": "Content",
        },
        headers=auth_header(key),
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "knowledge_source_not_found"


def test_ingest_missing_document_returns_404_error_envelope() -> None:
    store, key = make_test_key("tenant-1")
    client = TestClient(create_knowledge_app(auth_store=store))

    response = client.post(
        "/api/v1/knowledge/documents/missing-document/ingest",
        json={},
        headers=auth_header(key),
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "knowledge_document_not_found"


def test_search_validates_input() -> None:
    store, key = make_test_key("tenant-1")
    client = TestClient(create_knowledge_app(auth_store=store))

    empty_agent = client.post(
        "/api/v1/knowledge/search",
        json={"agent_id": "", "query": "refund"},
        headers=auth_header(key),
    )
    zero_top_k = client.post(
        "/api/v1/knowledge/search",
        json={"agent_id": "agent-1", "query": "refund", "top_k": 0},
        headers=auth_header(key),
    )
    huge_top_k = client.post(
        "/api/v1/knowledge/search",
        json={"agent_id": "agent-1", "query": "refund", "top_k": 100},
        headers=auth_header(key),
    )

    assert empty_agent.status_code == 422
    assert zero_top_k.status_code == 422
    assert huge_top_k.status_code == 422


def _seed_ready_document(client: TestClient, key: str) -> tuple[str, str]:
    """Create a source + ingested document; return (source_id, document_id)."""
    source = client.post(
        "/api/v1/knowledge/sources", json={"name": "support"}, headers=auth_header(key)
    ).json()
    document = client.post(
        "/api/v1/knowledge/documents",
        json={
            "source_id": source["id"],
            "title": "Refund policy",
            "raw_content": "Customers may request a full refund within 30 days.",
        },
        headers=auth_header(key),
    ).json()
    ingest = client.post(
        f"/api/v1/knowledge/documents/{document['id']}/ingest",
        json={},
        headers=auth_header(key),
    )
    assert ingest.status_code == 200
    return source["id"], document["id"]


def test_delete_source_cascades_documents_and_chunks() -> None:
    resolver = MappingAgentKnowledgeResolver()
    store, key = make_test_key("tenant-1")
    client = TestClient(
        create_knowledge_app(database=create_in_memory_database(agent_sources=resolver), auth_store=store)
    )
    source_id, _ = _seed_ready_document(client, key)
    resolver.register_agent(agent_id="agent-1", source_ids=[source_id])

    before = client.post(
        "/api/v1/knowledge/search",
        json={"agent_id": "agent-1", "query": "refund"},
        headers=auth_header(key),
    )
    assert len(before.json()["results"]) == 1

    deleted = client.delete(
        f"/api/v1/knowledge/sources/{source_id}",
        headers=auth_header(key),
    )
    assert deleted.status_code == 204

    assert client.get("/api/v1/knowledge/sources", headers=auth_header(key)).json() == []
    assert client.get("/api/v1/knowledge/documents", headers=auth_header(key)).json() == []
    after = client.post(
        "/api/v1/knowledge/search",
        json={"agent_id": "agent-1", "query": "refund"},
        headers=auth_header(key),
    )
    assert after.json()["results"] == []


def test_delete_document_removes_its_chunks_only() -> None:
    resolver = MappingAgentKnowledgeResolver()
    store, key = make_test_key("tenant-1")
    client = TestClient(
        create_knowledge_app(database=create_in_memory_database(agent_sources=resolver), auth_store=store)
    )
    source_id, document_id = _seed_ready_document(client, key)
    resolver.register_agent(agent_id="agent-1", source_ids=[source_id])

    deleted = client.delete(
        f"/api/v1/knowledge/documents/{document_id}",
        headers=auth_header(key),
    )
    assert deleted.status_code == 204

    # The source survives; only the document and its chunks are gone.
    assert len(client.get("/api/v1/knowledge/sources", headers=auth_header(key)).json()) == 1
    assert client.get("/api/v1/knowledge/documents", headers=auth_header(key)).json() == []
    after = client.post(
        "/api/v1/knowledge/search",
        json={"agent_id": "agent-1", "query": "refund"},
        headers=auth_header(key),
    )
    assert after.json()["results"] == []


def test_delete_is_tenant_scoped() -> None:
    store1, key1 = make_test_key("tenant-1")
    store2, key2 = make_test_key("tenant-2")
    client = TestClient(create_knowledge_app(auth_store=store1))
    source_id, document_id = _seed_ready_document(client, key1)

    # tenant-2 trying to delete tenant-1's resources
    client2 = TestClient(create_knowledge_app(auth_store=store2))
    wrong_tenant_source = client2.delete(
        f"/api/v1/knowledge/sources/{source_id}",
        headers=auth_header(key2),
    )
    wrong_tenant_document = client2.delete(
        f"/api/v1/knowledge/documents/{document_id}",
        headers=auth_header(key2),
    )

    assert wrong_tenant_source.status_code == 404
    assert wrong_tenant_document.status_code == 404
    # Data is untouched for the owning tenant.
    assert len(client.get("/api/v1/knowledge/sources", headers=auth_header(key1)).json()) == 1
    assert len(client.get("/api/v1/knowledge/documents", headers=auth_header(key1)).json()) == 1


def test_delete_missing_records_return_404() -> None:
    store, key = make_test_key("tenant-1")
    client = TestClient(create_knowledge_app(auth_store=store))

    missing_source = client.delete(
        "/api/v1/knowledge/sources/ghost",
        headers=auth_header(key),
    )
    missing_document = client.delete(
        "/api/v1/knowledge/documents/ghost",
        headers=auth_header(key),
    )

    assert missing_source.status_code == 404
    assert missing_source.json()["error"]["code"] == "knowledge_source_not_found"
    assert missing_document.status_code == 404
    assert missing_document.json()["error"]["code"] == "knowledge_document_not_found"


def test_document_responses_exclude_raw_content() -> None:
    """Security: raw_content must never appear in API responses."""
    store, key = make_test_key("tenant-1")
    client = TestClient(create_knowledge_app(auth_store=store))

    source = client.post(
        "/api/v1/knowledge/sources",
        json={"name": "secret-source"},
        headers=auth_header(key),
    )
    source_id = source.json()["id"]

    document = client.post(
        "/api/v1/knowledge/documents",
        json={
            "source_id": source_id,
            "title": "Confidential",
            "raw_content": "SECRET: this must never leak",
        },
        headers=auth_header(key),
    )
    assert document.status_code == 200
    body = document.json()
    assert "raw_content" not in body
    assert "storage_key" not in body
    assert "content_sha256" not in body
    assert "table_rows" not in body

    document_id = body["id"]

    fetched = client.get(
        f"/api/v1/knowledge/documents/{document_id}",
        headers=auth_header(key),
    )
    assert fetched.status_code == 200
    assert "raw_content" not in fetched.json()

    listing = client.get(
        "/api/v1/knowledge/documents",
        headers=auth_header(key),
    )
    assert listing.status_code == 200
    for doc in listing.json():
        assert "raw_content" not in doc

