import errno
import json
import os
from pathlib import Path

import yaml
from pydantic import ValidationError

from agentpm.models import (
    McpConfig,
    PluginManifest,
    SkillFrontmatter,
    ValidatedSkill,
    ValidationIssue,
    ValidationResult,
)


class PathContainmentError(ValueError):
    pass


def ensure_within_root(plugin_root: Path, target: Path) -> Path:
    root_resolved = plugin_root.resolve()
    if ".." in target.parts:
        raise PathContainmentError(f"Path traversal '..' is not allowed: {target}")
    try:
        os.stat(target)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PathContainmentError(
                f"Failed to resolve symlink loop for {target}: {exc}"
            ) from exc
    try:
        target_resolved = target.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise PathContainmentError(f"Failed to resolve symlink safely for {target}: {exc}") from exc
    if not target_resolved.is_relative_to(root_resolved):
        raise PathContainmentError(f"Path escapes plugin root: {target}")
    return target_resolved


def resolve_relative_plugin_path(plugin_root: Path, relative_path: str) -> Path:
    raw_path = Path(relative_path)
    if raw_path.is_absolute():
        raise PathContainmentError(f"Absolute path escapes plugin root: {relative_path}")
    if ".." in raw_path.parts:
        raise PathContainmentError(f"Path traversal '..' is not allowed: {relative_path}")

    current = plugin_root
    for part in raw_path.parts:
        current = current / part
        ensure_within_root(plugin_root, current)
    return ensure_within_root(plugin_root, plugin_root / raw_path)


def parse_skill_frontmatter(content: str) -> SkillFrontmatter:
    lines = content.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("SKILL.md must begin with a '---' YAML frontmatter delimiter")

    closing_index: int | None = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            closing_index = index
            break

    if closing_index is None:
        raise ValueError("SKILL.md is missing a closing '---' YAML frontmatter delimiter")

    raw_yaml = "\n".join(lines[1:closing_index])
    try:
        parsed: object = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML frontmatter: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("SKILL.md YAML frontmatter must be a key-value mapping")

    return SkillFrontmatter.model_validate(parsed)


def _format_pydantic_errors(path_label: str, exc: ValidationError) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    for err in exc.errors():
        location = ".".join(str(part) for part in err["loc"])
        message = f"{location}: {err['msg']}" if location else err["msg"]
        issues.append(ValidationIssue(path=path_label, message=message))
    return issues


def _scan_tree_containment(plugin_root: Path) -> tuple[list[ValidationIssue], set[Path]]:
    issues: list[ValidationIssue] = []
    blocked: set[Path] = set()
    pending_dirs: list[Path] = [plugin_root]

    while pending_dirs:
        current_dir = pending_dirs.pop()
        for entry in sorted(current_dir.iterdir()):
            try:
                ensure_within_root(plugin_root, entry)
            except PathContainmentError as exc:
                rel_path = str(entry.relative_to(plugin_root))
                issues.append(ValidationIssue(path=rel_path, message=str(exc)))
                blocked.add(entry)
                continue

            if not entry.is_symlink() and entry.is_dir():
                pending_dirs.append(entry)

    return issues, blocked


def _load_json_object(
    file_path: Path,
    path_label: str,
) -> tuple[dict[str, object] | None, list[ValidationIssue]]:
    try:
        raw_text = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, [ValidationIssue(path=path_label, message=f"Unable to read file: {exc}")]

    try:
        parsed: object = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return None, [ValidationIssue(path=path_label, message=f"Invalid JSON: {exc.msg}")]

    if not isinstance(parsed, dict):
        return None, [ValidationIssue(path=path_label, message="JSON root must be an object")]

    return parsed, []


def _validate_skill_directory(
    plugin_root: Path,
    skill_dir: Path,
    blocked: set[Path],
) -> tuple[ValidatedSkill | None, list[ValidationIssue]]:
    rel_dir = str(skill_dir.relative_to(plugin_root))
    skill_file = skill_dir / "SKILL.md"
    rel_skill_file = str(skill_file.relative_to(plugin_root))

    if skill_dir in blocked or skill_file in blocked:
        return None, []

    try:
        ensure_within_root(plugin_root, skill_dir)
        ensure_within_root(plugin_root, skill_file)
    except PathContainmentError as exc:
        return None, [ValidationIssue(path=rel_skill_file, message=str(exc))]

    if not skill_file.exists() or not skill_file.is_file():
        return None, [
            ValidationIssue(
                path=rel_skill_file,
                message=f"Missing required SKILL.md in skill directory '{rel_dir}'",
            )
        ]

    try:
        content = skill_file.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return None, [ValidationIssue(path=rel_skill_file, message=f"Unable to read file: {exc}")]

    try:
        frontmatter = parse_skill_frontmatter(content)
    except ValidationError as exc:
        return None, _format_pydantic_errors(rel_skill_file, exc)
    except ValueError as exc:
        return None, [ValidationIssue(path=rel_skill_file, message=str(exc))]

    return ValidatedSkill(directory=rel_dir, frontmatter=frontmatter), []


def _validate_mcp_file(
    plugin_root: Path,
    mcp_path: Path,
    path_label: str,
    blocked: set[Path],
) -> tuple[McpConfig | None, list[ValidationIssue]]:
    if mcp_path in blocked:
        return None, []

    try:
        ensure_within_root(plugin_root, mcp_path)
    except PathContainmentError as exc:
        return None, [ValidationIssue(path=path_label, message=str(exc))]

    if not mcp_path.is_file():
        return None, [ValidationIssue(path=path_label, message="MCP config path is not a file")]

    raw_data, load_errors = _load_json_object(mcp_path, path_label)
    if load_errors or raw_data is None:
        return None, load_errors

    try:
        return McpConfig.model_validate(raw_data), []
    except ValidationError as exc:
        return None, _format_pydantic_errors(path_label, exc)


def validate_plugin(plugin_path: Path) -> ValidationResult:
    plugin_root = plugin_path.resolve()
    result = ValidationResult(plugin_root=plugin_root)

    if not plugin_root.exists():
        result.errors.append(
            ValidationIssue(path=".", message=f"Plugin path does not exist: {plugin_path}")
        )
        return result

    if not plugin_root.is_dir():
        result.errors.append(
            ValidationIssue(path=".", message=f"Plugin path is not a directory: {plugin_path}")
        )
        return result

    containment_errors, blocked = _scan_tree_containment(plugin_root)
    result.errors.extend(containment_errors)

    manifest_path = plugin_root / "plugin.json"
    if manifest_path not in blocked:
        if not manifest_path.exists() or not manifest_path.is_file():
            result.errors.append(
                ValidationIssue(path="plugin.json", message="Missing required plugin.json manifest")
            )
        else:
            raw_manifest, load_errors = _load_json_object(manifest_path, "plugin.json")
            result.errors.extend(load_errors)
            if raw_manifest is not None:
                try:
                    result.manifest = PluginManifest.model_validate(raw_manifest)
                except ValidationError as exc:
                    result.errors.extend(_format_pydantic_errors("plugin.json", exc))

    validated_skill_dirs: set[Path] = set()
    skills_dir = plugin_root / "skills"
    if skills_dir.exists() and skills_dir not in blocked:
        if not skills_dir.is_dir():
            result.errors.append(
                ValidationIssue(path="skills", message="skills must be a directory")
            )
        else:
            for entry in sorted(skills_dir.iterdir()):
                if entry in blocked:
                    continue
                if entry.is_dir():
                    validated_skill_dirs.add(entry.resolve())
                    skill, skill_errors = _validate_skill_directory(plugin_root, entry, blocked)
                    result.errors.extend(skill_errors)
                    if skill is not None:
                        result.skills.append(skill)

    mcp_target: Path | None = None
    mcp_label = "mcp.json"

    if result.manifest is not None:
        if result.manifest.skills is not None:
            skill_refs = (
                [result.manifest.skills]
                if isinstance(result.manifest.skills, str)
                else result.manifest.skills
            )
            for ref in skill_refs:
                try:
                    resolved_ref = resolve_relative_plugin_path(plugin_root, ref)
                except PathContainmentError as exc:
                    result.errors.append(ValidationIssue(path="plugin.json", message=str(exc)))
                    continue

                if (
                    resolved_ref.is_dir()
                    and resolved_ref not in validated_skill_dirs
                    and (resolved_ref / "SKILL.md").exists()
                ):
                    validated_skill_dirs.add(resolved_ref)
                    skill, skill_errors = _validate_skill_directory(
                        plugin_root, resolved_ref, blocked
                    )
                    result.errors.extend(skill_errors)
                    if skill is not None:
                        result.skills.append(skill)

        if result.manifest.mcp is not None:
            try:
                mcp_target = resolve_relative_plugin_path(plugin_root, result.manifest.mcp)
                mcp_label = result.manifest.mcp
            except PathContainmentError as exc:
                result.errors.append(ValidationIssue(path="plugin.json", message=str(exc)))

    default_mcp_path = plugin_root / "mcp.json"
    if mcp_target is None and default_mcp_path.exists() and default_mcp_path not in blocked:
        mcp_target = default_mcp_path
        mcp_label = "mcp.json"

    if mcp_target is not None:
        if not mcp_target.exists():
            result.errors.append(
                ValidationIssue(path=mcp_label, message="Referenced MCP config file does not exist")
            )
        else:
            mcp_config, mcp_errors = _validate_mcp_file(
                plugin_root, mcp_target, mcp_label, blocked
            )
            result.errors.extend(mcp_errors)
            result.mcp_config = mcp_config

    return result


__all__: list[str] = [
    "PathContainmentError",
    "ensure_within_root",
    "parse_skill_frontmatter",
    "resolve_relative_plugin_path",
    "validate_plugin",
]
