from typing import Literal

from pydantic import BaseModel, Field, field_validator

# Model ids are interpolated into a provider URL path (Gemini) and used as
# cache-namespace / metrics label values, so keep them to a conservative
# charset: one path segment, optionally "<provider>/<model>".
_MODEL_PATTERN = r"\A[A-Za-z0-9][A-Za-z0-9._\-]*(/[A-Za-z0-9][A-Za-z0-9._\-]*)?\z"
_TENANT_PATTERN = r"\A[A-Za-z0-9][A-Za-z0-9._\-]*\z"
# A single chat request is parsed in full before rate limiting, so bound
# the payload shape here instead of trusting callers.
MAX_MESSAGE_CHARS = 100_000
MAX_MESSAGES = 100
MAX_MAX_TOKENS = 32_768


class Message(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)


class ChatRequest(BaseModel):
    model: str = Field(min_length=1, max_length=128, pattern=_MODEL_PATTERN)
    messages: list[Message] = Field(min_length=1, max_length=MAX_MESSAGES)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0, allow_inf_nan=False)
    stream: bool = False
    max_tokens: int | None = Field(default=None, ge=1, le=MAX_MAX_TOKENS)


class CreateKeyRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    tenant_id: str | None = Field(default=None, max_length=128, pattern=_TENANT_PATTERN)
    rpm_limit: int | None = Field(default=None, ge=0)
    tpm_limit: int | None = Field(default=None, ge=0)
    token_budget_daily: int | None = Field(default=None, ge=0)
    daily_usd_budget: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("name must not be blank")
        return stripped


class ChaosRequest(BaseModel):
    enabled: bool


class PurgeRequest(BaseModel):
    tenant_id: str | None = Field(default=None, max_length=128, pattern=_TENANT_PATTERN)
