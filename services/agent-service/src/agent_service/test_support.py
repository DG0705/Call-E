"""Persistence fakes shared by agent-service tests."""

from datetime import UTC, datetime
from agent_service.models import AGENTS_COLLECTION, TENANTS_COLLECTION

class FakeAgentCursor:
    def __init__(self, documents: list[dict[str, object]]) -> None: self._documents = documents
    async def to_list(self, length: int | None) -> list[dict[str, object]]: return list(self._documents if length is None else self._documents[:length])
class FakeAgentCollection:
    def __init__(self, documents: list[dict[str, object]]) -> None: self.documents = documents
    async def find_one(self, filter: dict[str, str]) -> dict[str, object] | None: return next((document for document in self.documents if all(document.get(key) == value for key, value in filter.items())), None)
    def find(self, filter: dict[str, object]) -> FakeAgentCursor: return FakeAgentCursor([document for document in self.documents if all(document.get(key) == value for key, value in filter.items())])
    async def replace_one(self, filter: dict[str, str], document: dict[str, object], **kwargs: object) -> None:
        for index, existing in enumerate(self.documents):
            if all(existing.get(key) == value for key, value in filter.items()): self.documents[index] = document; return
        self.documents.append(document)
class FakeCoreDatabase:
    def __init__(self, agent_documents: list[dict[str, object]]) -> None: self.agents = FakeAgentCollection(agent_documents)
    async def list_collection_names(self, **kwargs: object) -> list[str]: return [AGENTS_COLLECTION, TENANTS_COLLECTION]
    def __getitem__(self, name: str) -> FakeAgentCollection:
        if name == AGENTS_COLLECTION: return self.agents
        raise KeyError(name)
def agent_document(agent_id: str, tenant_id: str, name: str = "Agent") -> dict[str, object]:
    now = datetime.now(UTC).isoformat()
    return {"_id": agent_id, "tenant_id": tenant_id, "name": name, "description": f"{name} description", "role": "Sales", "status": "active", "system_prompt": "", "personality": "professional and helpful", "language": "en", "voice_id": None, "greeting": None, "goals": [], "allowed_tools": [], "knowledge_sources": [], "created_at": now, "updated_at": now}
