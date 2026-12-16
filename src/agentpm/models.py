from pathlib import Path
from typing import Any, Literal, Self

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

TransportType = Literal["stdio", "streamable-http", "sse"]
RegistryItemType = Literal["MCP", "Skill", "Plugin"]
DiagnosticStatus = Literal["pass", "fail", "warn"]
InstallScope = Literal["global", "project"]


def _validate_non_blank(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must not be empty or whitespace")
    return stripped


class PluginManifest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    schema_url: str = Field(alias="$schema", min_length=1)
    name: str = Field(min_length=1)
    version: str | None = None
    description: str | None = None
    skills: str | list[str] | None = None
    mcp: str | None = None

    @field_validator("schema_url")
    @classmethod
    def validate_schema_url(cls, value: str) -> str:
        return _validate_non_blank(value, "$schema")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _validate_non_blank(value, "name")


class SkillFrontmatter(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = Field(min_length=1)
    description: str = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _validate_non_blank(value, "name")

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: str) -> str:
        return _validate_non_blank(value, "description")


class McpServerConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    transport: TransportType = Field(
        default="stdio",
        validation_alias=AliasChoices("transport", "type"),
    )
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_transport_fields(self) -> Self:
        if self.transport == "stdio":
            if self.command is None or not self.command.strip():
                raise ValueError("stdio transport requires a non-empty command")
        elif (
            self.url is None
            or not self.url.strip()
            or not self.url.startswith(("http://", "https://"))
        ):
            raise ValueError(f"{self.transport} transport requires an http:// or https:// url")
        return self


class McpConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    schema_url: str | None = Field(default=None, alias="$schema")
    mcp_servers: dict[str, McpServerConfig] = Field(alias="mcpServers")


class ValidationIssue(BaseModel):
    path: str
    message: str


class ValidatedSkill(BaseModel):
    directory: str
    frontmatter: SkillFrontmatter


class ValidationResult(BaseModel):
    plugin_root: Path
    manifest: PluginManifest | None = None
    skills: list[ValidatedSkill] = Field(default_factory=list)
    mcp_config: McpConfig | None = None
    errors: list[ValidationIssue] = Field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return len(self.errors) == 0


class RegistryEntry(BaseModel):
    name: str
    item_type: RegistryItemType
    transport: str
    source: str
    description: str = ""
    url: str | None = None
    version: str | None = None
    tools: list[str] = Field(default_factory=list)
    required_env: list[str] = Field(default_factory=list)
    readme: str = ""


class SearchCacheEntry(BaseModel):
    cached_at: float
    results: list[RegistryEntry] = Field(default_factory=list)


class SearchResponse(BaseModel):
    query: str
    results: list[RegistryEntry] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class InstalledPluginRecord(BaseModel):
    name: str
    source: str
    install_path: Path
    data_path: Path
    server_names: list[str] = Field(default_factory=list)
    clients: list[str] = Field(default_factory=list)


class InstallState(BaseModel):
    plugins: dict[str, InstalledPluginRecord] = Field(default_factory=dict)


class InstallResult(BaseModel):
    name: str
    install_path: Path
    data_path: Path
    synced_servers: list[str] = Field(default_factory=list)
    synced_clients: list[str] = Field(default_factory=list)
    backups: dict[str, Path] = Field(default_factory=dict)


class UninstallResult(BaseModel):
    name: str
    removed_files: bool
    removed_servers: dict[str, list[str]] = Field(default_factory=dict)
    backups: dict[str, Path] = Field(default_factory=dict)


class RollbackClientResult(BaseModel):
    client: str
    restored_config: Path | None = None
    restored_skills: list[str] = Field(default_factory=list)


class BundleMcpServer(BaseModel):
    name: str
    transport: TransportType = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    required_env: list[str] = Field(default_factory=list)


class BundlePluginEntry(BaseModel):
    name: str
    source: str
    skills: list[str] = Field(default_factory=list)


class BundleManifest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    schema_url: str = Field(
        default="https://agentplugins.dev/schemas/bundle.v1.json",
        alias="$schema",
    )
    name: str = Field(min_length=1)
    version: str = "1.0.0"
    description: str = ""
    plugins: list[BundlePluginEntry] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    mcp_servers: dict[str, BundleMcpServer] = Field(default_factory=dict)
    required_env: list[str] = Field(default_factory=list)


class BundleLockEntry(BaseModel):
    name: str
    source: str
    active: bool = False
    clients: list[str] = Field(default_factory=list)
    server_names: list[str] = Field(default_factory=list)
    plugin_names: list[str] = Field(default_factory=list)
    servers: dict[str, dict[str, Any]] = Field(default_factory=dict)


class BundleLock(BaseModel):
    active_bundle: str | None = None
    bundles: dict[str, BundleLockEntry] = Field(default_factory=dict)


class BundleInstallResult(BaseModel):
    name: str
    cancelled: bool = False
    installed_plugins: list[str] = Field(default_factory=list)
    synced_servers: list[str] = Field(default_factory=list)
    synced_clients: list[str] = Field(default_factory=list)
    backups: dict[str, Path] = Field(default_factory=dict)


class BundleSwitchResult(BaseModel):
    active_bundle: str | None
    deactivated_bundles: list[str] = Field(default_factory=list)
    updated_clients: list[str] = Field(default_factory=list)
    backups: dict[str, Path] = Field(default_factory=dict)


class CuratedBundle(BaseModel):
    source: str
    manifest: BundleManifest


class DiagnosticCheck(BaseModel):
    category: str
    target: str
    status: DiagnosticStatus
    detail: str


class DoctorReport(BaseModel):
    checks: list[DiagnosticCheck] = Field(default_factory=list)

    @property
    def has_failures(self) -> bool:
        return any(check.status == "fail" for check in self.checks)

    @property
    def passed_count(self) -> int:
        return sum(1 for check in self.checks if check.status == "pass")

    @property
    def failed_count(self) -> int:
        return sum(1 for check in self.checks if check.status == "fail")


__all__: list[str] = [
    "BundleInstallResult",
    "BundleLock",
    "BundleLockEntry",
    "BundleManifest",
    "BundleMcpServer",
    "BundlePluginEntry",
    "BundleSwitchResult",
    "CuratedBundle",
    "DiagnosticCheck",
    "DiagnosticStatus",
    "DoctorReport",
    "InstallResult",
    "InstallScope",
    "InstallState",
    "InstalledPluginRecord",
    "McpConfig",
    "McpServerConfig",
    "PluginManifest",
    "RegistryEntry",
    "RegistryItemType",
    "RollbackClientResult",
    "SearchCacheEntry",
    "SearchResponse",
    "SkillFrontmatter",
    "TransportType",
    "UninstallResult",
    "ValidatedSkill",
    "ValidationIssue",
    "ValidationResult",
]
