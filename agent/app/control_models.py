from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator


class DesiredClient(BaseModel):
    kind: Literal["client"]
    uuid: str
    email: str
    # None: a lifetime subscription, which never expires.
    expire_ms: int | None = Field(ge=0)


class DesiredScopedClient(BaseModel):
    # A separate kind makes an older agent reject this snapshot rather than
    # silently install the client on every inbound.
    kind: Literal["scoped_client"]
    uuid: str
    email: str
    expire_ms: int | None = Field(ge=0)
    inbound_tags: list[str] = Field(min_length=1)


class DesiredConnLimit(BaseModel):
    kind: Literal["conn_limit"]
    user_id: int
    limit: int = Field(ge=0)


class DesiredCascadeService(BaseModel):
    kind: Literal["cascade_service"]
    route_id: int = Field(ge=1)
    revision: int = Field(ge=1)
    config_digest: str = Field(min_length=64, max_length=64)
    uuid: str
    email: str


class DesiredCascadeExit(BaseModel):
    position: int = Field(ge=0)
    host: str
    port: int = Field(ge=1, le=65535)
    uuid: str
    public_key: str
    short_id: str
    server_name: str
    xhttp_path: str = "/"


class DesiredCascadeRoute(BaseModel):
    kind: Literal["cascade_route"]
    route_id: int = Field(ge=1)
    revision: int = Field(ge=1)
    config_digest: str = Field(min_length=64, max_length=64)
    label: str
    inbound_tags: list[str] = Field(min_length=1)
    exits: list[DesiredCascadeExit] = Field(min_length=1)
    health_policy: dict = Field(default_factory=dict)


class DesiredGeminiPolicy(BaseModel):
    kind: Literal["gemini_policy"]
    policy: dict

    @field_validator("policy")
    @classmethod
    def validate_policy(cls, value: dict) -> dict:
        from .gemini_policy import validate_policy
        return validate_policy(value)


class DesiredGeminiAdminProxy(BaseModel):
    kind: Literal["gemini_admin_proxy"]
    users: list[str] = Field(max_length=1000)
    # Omitting the default preserves the canonical digest of v1 snapshots.
    port: int | None = Field(default=None, strict=True, ge=10001, le=10010, exclude_if=lambda value: value is None)

    @field_validator("users")
    @classmethod
    def validate_users(cls, users: list[str]) -> list[str]:
        from .gemini_admin_proxy import validate_users
        return validate_users(users)


DesiredItem = Annotated[
    DesiredClient
    | DesiredScopedClient
    | DesiredConnLimit
    | DesiredCascadeService
    | DesiredCascadeRoute
    | DesiredGeminiPolicy
    | DesiredGeminiAdminProxy,
    Field(discriminator="kind"),
]


class AppliedState(BaseModel):
    schema_version: Literal[1, 2] = 1
    generation: int = Field(ge=0)
    digest: str | None = None
    # Persist the verified items as well as their digest so expiries can still
    # be enforced while every control endpoint is unreachable.
    items: list[DesiredItem] = Field(default_factory=list)


class SnapshotManifest(BaseModel):
    schema_version: Literal[1, 2]
    generation: int = Field(ge=1)
    digest: str = Field(min_length=64, max_length=64)
    item_count: int = Field(ge=0)
    page_count: int = Field(ge=0)
    page_size: int = Field(ge=1)


class SnapshotPage(BaseModel):
    schema_version: Literal[1, 2]
    generation: int = Field(ge=1)
    page_index: int = Field(ge=0)
    page_digest: str = Field(min_length=64, max_length=64)
    items: list[DesiredItem]


class DesiredSnapshot(BaseModel):
    schema_version: Literal[1, 2] = 1
    generation: int = Field(ge=1)
    digest: str = Field(min_length=64, max_length=64)
    items: list[DesiredItem]
