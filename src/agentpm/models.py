from pathlib import Path
from typing import Any, Literal, Self

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

TransportType = Literal["stdio", "streamable-http", "sse"]
RegistryItemType = Literal["MCP", "Skill", "Plugin", "Bundle"]
SearchItemFilter = Literal["all", "mcp", "skill", "plugin", "bundle"]
DiagnosticStatus = Literal["pass", "fail", "warn"]
InstallScope = Literal["global", "project"]


def _validate_non_blank(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must not be empty or whitespace")
    return stripped


def _extract_transport_name(value: object, default: str = "stdio") -> object:
    if value is None:
        return default
    if isinstance(value, dict):
        nested = value.get("type")
        return nested.strip() if isinstance(nested, str) and nested.strip() else default
    return value


def _normalize_registry_arguments(value: object) -> object:
    if value is None:
        return []
    if not isinstance(value, list):
        return value
    normalized: list[object] = []
    for item in value:
        if isinstance(item, str):
            if item.strip():
                normalized.append(item)
            continue
        if not isinstance(item, dict):
            normalized.append(item)
            continue

        arg_type = item.get("type")
        name = item.get("name")
        raw_value = item.get("value")
        if raw_value is None or raw_value == "":
            raw_value = item.get("default")

        str_value: str | None = None
        if isinstance(raw_value, str) and raw_value != "":
            str_value = raw_value
        elif isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
            str_value = str(raw_value)

        if arg_type == "positional":
            if str_value is not None:
                normalized.append(str_value)
        else:
            if isinstance(name, str) and name.strip():
                normalized.append(name.strip())
                if str_value is not None:
                    normalized.append(str_value)
            elif str_value is not None:
                normalized.append(str_value)
    return normalized


def _normalize_remote_headers(value: object) -> object:
    if value is None:
        return {}
    if isinstance(value, dict):
        return {
            key: val
            for key, val in value.items()
            if isinstance(key, str) and isinstance(val, str)
        }
    if not isinstance(value, list):
        return value
    headers: dict[str, str] = {}
    for item in value:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        header_name = name.strip()
        raw_value = item.get("value")
        if not isinstance(raw_value, str) or not raw_value:
            raw_value = item.get("default")
        if isinstance(raw_value, str) and raw_value:
            headers[header_name] = raw_value
        elif item.get("isRequired") or item.get("isSecret"):
            headers[header_name] = f"${{{header_name}}}"
    return headers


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
    skill_path: str | None = None


class SearchCacheEntry(BaseModel):
    cached_at: float
    results: list[RegistryEntry] = Field(default_factory=list)


class SearchResponse(BaseModel):
    query: str
    results: list[RegistryEntry] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class McpRegistryEnvVar(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    name: str
    description: str = ""
    is_required: bool = Field(
        default=False,
        validation_alias=AliasChoices("is_required", "isRequired"),
        serialization_alias="isRequired",
    )
    is_secret: bool = Field(
        default=False,
        validation_alias=AliasChoices("is_secret", "isSecret"),
        serialization_alias="isSecret",
    )
    default: str | None = None

    @field_validator("description", mode="before")
    @classmethod
    def _coerce_description(cls, value: object) -> object:
        return "" if value is None else value

    @field_validator("is_required", "is_secret", mode="before")
    @classmethod
    def _coerce_bool_flag(cls, value: object) -> object:
        return False if value is None else value


class McpRegistryPackage(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    registry_type: str = Field(
        validation_alias=AliasChoices("registry_type", "registryType"),
        serialization_alias="registryType",
    )
    identifier: str
    version: str | None = None
    runtime_hint: str | None = Field(
        default=None,
        validation_alias=AliasChoices("runtime_hint", "runtimeHint"),
        serialization_alias="runtimeHint",
    )
    transport: str = "stdio"
    runtime_arguments: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("runtime_arguments", "runtimeArguments"),
        serialization_alias="runtimeArguments",
    )
    package_arguments: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("package_arguments", "packageArguments"),
        serialization_alias="packageArguments",
    )
    environment_variables: list[McpRegistryEnvVar] = Field(
        default_factory=list,
        validation_alias=AliasChoices("environment_variables", "environmentVariables"),
        serialization_alias="environmentVariables",
    )

    @field_validator("transport", mode="before")
    @classmethod
    def _coerce_transport(cls, value: object) -> object:
        return _extract_transport_name(value, default="stdio")

    @field_validator("runtime_arguments", "package_arguments", mode="before")
    @classmethod
    def _coerce_arguments(cls, value: object) -> object:
        return _normalize_registry_arguments(value)


class McpRegistryRemote(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    transport: str = Field(validation_alias=AliasChoices("transport", "type"))
    url: str
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("transport", mode="before")
    @classmethod
    def _coerce_transport(cls, value: object) -> object:
        return _extract_transport_name(value, default="")

    @field_validator("headers", mode="before")
    @classmethod
    def _coerce_headers(cls, value: object) -> object:
        return _normalize_remote_headers(value)


class McpRegistryServerDetail(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    name: str
    description: str = ""
    version: str | None = None
    repository_url: str | None = None
    packages: list[McpRegistryPackage] = Field(default_factory=list)
    remotes: list[McpRegistryRemote] = Field(default_factory=list)

    @field_validator("description", mode="before")
    @classmethod
    def _coerce_description(cls, value: object) -> object:
        return "" if value is None else value


class InstalledPluginRecord(BaseModel):
    name: str
    source: str
    install_path: Path
    data_path: Path
    server_names: list[str] = Field(default_factory=list)
    skill_names: list[str] = Field(default_factory=list)
    clients: list[str] = Field(default_factory=list)
    scope: InstallScope = "global"


class InstallState(BaseModel):
    plugins: dict[str, InstalledPluginRecord] = Field(default_factory=dict)


class InstallResult(BaseModel):
    name: str
    install_path: Path
    data_path: Path
    scope: InstallScope = "global"
    synced_servers: list[str] = Field(default_factory=list)
    synced_skills: list[str] = Field(default_factory=list)
    synced_clients: list[str] = Field(default_factory=list)
    backups: dict[str, Path] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class UninstallResult(BaseModel):
    name: str
    removed_files: bool
    removed_servers: dict[str, list[str]] = Field(default_factory=dict)
    removed_skills: dict[str, list[str]] = Field(default_factory=dict)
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


class BundlePrerequisite(BaseModel):
    command: str
    install_hint: str = ""
    required: bool = True


class BundlePortCheck(BaseModel):
    name: str
    host: str = "127.0.0.1"
    port: int
    hint: str = ""


class BundleSkillEntry(BaseModel):
    name: str
    source: str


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
    skill_sources: list[BundleSkillEntry] = Field(default_factory=list)
    mcp_servers: dict[str, BundleMcpServer] = Field(default_factory=dict)
    required_env: list[str] = Field(default_factory=list)
    prerequisites: list[BundlePrerequisite] = Field(default_factory=list)
    port_checks: list[BundlePortCheck] = Field(default_factory=list)
    post_install_notes: list[str] = Field(default_factory=list)


class BundleLockEntry(BaseModel):
    name: str
    source: str
    active: bool = False
    scope: InstallScope = "global"
    write_secrets: bool | None = None
    clients: list[str] = Field(default_factory=list)
    server_names: list[str] = Field(default_factory=list)
    plugin_names: list[str] = Field(default_factory=list)
    skill_names: list[str] = Field(default_factory=list)
    skill_paths: dict[str, Path] = Field(default_factory=dict)
    prerequisites: list[BundlePrerequisite] = Field(default_factory=list)
    port_checks: list[BundlePortCheck] = Field(default_factory=list)
    servers: dict[str, dict[str, Any]] = Field(default_factory=dict)


class BundleLock(BaseModel):
    active_bundle: str | None = None
    bundles: dict[str, BundleLockEntry] = Field(default_factory=dict)


class BundleInstallResult(BaseModel):
    name: str
    cancelled: bool = False
    scope: InstallScope = "global"
    installed_plugins: list[str] = Field(default_factory=list)
    synced_servers: list[str] = Field(default_factory=list)
    synced_skills: list[str] = Field(default_factory=list)
    synced_clients: list[str] = Field(default_factory=list)
    backups: dict[str, Path] = Field(default_factory=dict)
    post_install_notes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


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
    "BundlePortCheck",
    "BundlePrerequisite",
    "BundleSkillEntry",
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
    "McpRegistryEnvVar",
    "McpRegistryPackage",
    "McpRegistryRemote",
    "McpRegistryServerDetail",
    "McpServerConfig",
    "PluginManifest",
    "RegistryEntry",
    "RegistryItemType",
    "RollbackClientResult",
    "SearchCacheEntry",
    "SearchItemFilter",
    "SearchResponse",
    "SkillFrontmatter",
    "TransportType",
    "UninstallResult",
    "ValidatedSkill",
    "ValidationIssue",
    "ValidationResult",
]
