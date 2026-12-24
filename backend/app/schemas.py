from typing import Literal

from pydantic import BaseModel, Field


class Message(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str


class ChatRequest(BaseModel):
    model: str
    messages: list[Message] = Field(min_length=1)
    temperature: float = 0.7
    stream: bool = False
    max_tokens: int | None = None


class CreateKeyRequest(BaseModel):
    name: str
    tenant_id: str | None = None
    rpm_limit: int | None = Field(default=None, ge=0)
    tpm_limit: int | None = Field(default=None, ge=0)
    token_budget_daily: int | None = Field(default=None, ge=0)
    daily_usd_budget: float | None = Field(default=None, ge=0)


class ChaosRequest(BaseModel):
    enabled: bool


class PurgeRequest(BaseModel):
    tenant_id: str | None = None
