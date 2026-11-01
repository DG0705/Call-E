"""Runtime provider configuration loaded from the service environment."""

from dataclasses import dataclass
import os


@dataclass(frozen=True, slots=True)
class LLMSettings:
    """Configuration for selecting an LLM provider at application startup."""

    provider: str = "mock"
    groq_api_key: str | None = None
    groq_model: str | None = None
    groq_fallback_model: str | None = None
    max_tool_iterations: int = 3
    retry_max_attempts: int = 4
    retry_base_delay: float = 0.5
    retry_max_delay: float = 6.0
    retry_total_deadline: float = 15.0


def load_llm_settings() -> LLMSettings:
    """Load provider settings without supplying secrets or model defaults."""
    return LLMSettings(
        provider=os.getenv("LLM_PROVIDER", "mock").strip().lower(),
        groq_api_key=_optional_environment_value("GROQ_API_KEY"),
        groq_model=_optional_environment_value("GROQ_MODEL"),
        groq_fallback_model=_optional_environment_value("GROQ_FALLBACK_MODEL"),
        max_tool_iterations=_load_max_tool_iterations(),
        retry_max_attempts=_positive_int("GROQ_RETRY_MAX_ATTEMPTS", 4),
        retry_base_delay=_non_negative_float("GROQ_RETRY_BASE_DELAY_SECONDS", 0.5),
        retry_max_delay=_non_negative_float("GROQ_RETRY_MAX_DELAY_SECONDS", 6.0),
        retry_total_deadline=_positive_float("GROQ_RETRY_TOTAL_DEADLINE_SECONDS", 15.0),
    )


def _optional_environment_value(name: str) -> str | None:
    value = os.getenv(name, "").strip()
    return value or None


def _load_max_tool_iterations() -> int:
    try:
        value = int(os.getenv("MAX_TOOL_ITERATIONS", "3"))
    except ValueError:
        return 3
    return value if value >= 1 else 3


def _positive_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if value >= 1 else default


def _positive_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


def _non_negative_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if value >= 0 else default
