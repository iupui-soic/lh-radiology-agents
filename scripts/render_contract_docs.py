#!/usr/bin/env python3
"""Render human-readable Markdown documentation from contracts/ schemas."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

DEFAULT_OUTPUT_NAME = "CONTRACTS.md"


def _resolve_pointer(ref: str, root: dict) -> dict | None:
    """Resolve a local JSON Pointer (#/...) within root, or return None."""
    if not ref.startswith("#/"):
        return None
    cur: object = root
    for raw_part in ref[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur if isinstance(cur, dict) else None


def _resolve_node(
    node: dict, root: dict, seen_refs: frozenset[str]
) -> tuple[dict, frozenset[str], bool]:
    """Resolve local $ref chains with cycle protection.

    Returns (resolved_node, updated_seen_refs, hit_cycle).
    """
    cur = node
    seen = seen_refs
    while "$ref" in cur:
        ref = cur["$ref"]
        if ref in seen:
            return cur, seen, True
        target = _resolve_pointer(ref, root)
        if target is None:
            return cur, seen, False
        seen = seen | {ref}
        cur = {**target, **{k: v for k, v in cur.items() if k != "$ref"}}
    return cur, seen, False


def _has_type(prop_type: object, target: str) -> bool:
    """Return True if a scalar or union JSON Schema type includes target."""
    return prop_type == target or (isinstance(prop_type, list) and target in prop_type)


def _format_enum_suffix(node: dict) -> str:
    """Format an enum suffix if the schema node defines enum values."""
    if "enum" not in node:
        return ""
    values = " \\| ".join(str(v) for v in node["enum"])
    return f" (enum: `{values}`)"


def _format_type_name(prop_type: object) -> str:
    """Format a scalar or union JSON Schema type string."""
    if isinstance(prop_type, list):
        return " \\| ".join(str(t) for t in prop_type)
    if prop_type is None:
        return "any"
    return str(prop_type)


def _format_type_parts(
    prop: dict,
    root: dict,
    seen_refs: frozenset[str],
) -> tuple[str, str]:
    """Return (type_expr, enum_suffix) for a resolved schema node."""
    if "const" in prop:
        return f"const: {json.dumps(prop['const'])}", ""
    if "$ref" in prop:
        return f"ref: {prop['$ref']}", ""

    prop_type = prop.get("type")
    if _has_type(prop_type, "array") and isinstance(prop.get("items"), dict):
        items, items_seen, _ = _resolve_node(prop["items"], root, seen_refs)
        item_expr, item_enum = _format_type_parts(items, root, items_seen)
        array_label = f"array<{item_expr}>"
        if isinstance(prop_type, list):
            parts = [array_label if t == "array" else str(t) for t in prop_type]
            type_expr = " \\| ".join(parts)
        else:
            type_expr = array_label
        return type_expr, item_enum or _format_enum_suffix(prop)

    return _format_type_name(prop_type), _format_enum_suffix(prop)


def _format_type(
    prop: dict,
    root: dict,
    seen_refs: frozenset[str],
) -> str:
    """Format a JSON Schema property type, including const, unions, arrays, and enums."""
    type_expr, enum_suffix = _format_type_parts(prop, root, seen_refs)
    return f"`{type_expr}`{enum_suffix}"


def _escape_cell(text: str) -> str:
    """Escape pipe characters and collapse newlines for Markdown table cells."""
    return text.replace("\n", " ").replace("|", "\\|").strip()


def _collect_object_children(
    node: dict,
    root: dict,
    prefix: str,
    seen_refs: frozenset[str],
) -> list[tuple[str, str, str, str]]:
    """Collect child rows if node is an object with properties or additionalProperties."""
    if not _has_type(node.get("type"), "object"):
        return []

    rows: list[tuple[str, str, str, str]] = []
    if isinstance(node.get("properties"), dict):
        rows.extend(
            _collect_fields(
                node["properties"],
                set(node.get("required", [])),
                root,
                prefix=prefix,
                seen_refs=seen_refs,
            )
        )

    if isinstance(node.get("additionalProperties"), dict):
        ap_node, ap_seen, ap_cycle = _resolve_node(
            node["additionalProperties"], root, seen_refs
        )
        if not ap_cycle:
            if _has_type(ap_node.get("type"), "object") and (
                isinstance(ap_node.get("properties"), dict)
                or isinstance(ap_node.get("additionalProperties"), dict)
            ):
                rows.extend(
                    _collect_object_children(ap_node, root, f"{prefix}<key>.", ap_seen)
                )
            else:
                key_path = f"{prefix}<key>"
                rows.append(
                    (
                        key_path,
                        _format_type(ap_node, root, ap_seen),
                        "no",
                        _escape_cell(ap_node.get("description", "")),
                    )
                )
                if _has_type(ap_node.get("type"), "array") and isinstance(
                    ap_node.get("items"), dict
                ):
                    items_node, items_seen, items_cycle = _resolve_node(
                        ap_node["items"], root, ap_seen
                    )
                    if not items_cycle:
                        rows.extend(
                            _collect_object_children(
                                items_node, root, f"{key_path}[].", items_seen
                            )
                        )
    return rows


def _collect_fields(
    properties: dict,
    required: set[str],
    root: dict,
    prefix: str = "",
    seen_refs: frozenset[str] = frozenset(),
) -> list[tuple[str, str, str, str]]:
    """Collect flattened field rows (path, type, required, description)."""
    rows: list[tuple[str, str, str, str]] = []
    for name, raw_prop in properties.items():
        field_path = f"{prefix}{name}"
        req_str = "yes" if name in required else "no"
        prop, next_seen, hit_cycle = _resolve_node(raw_prop, root, seen_refs)

        type_str = _format_type(prop, root, next_seen)
        desc = _escape_cell(prop.get("description", ""))
        rows.append((field_path, type_str, req_str, desc))

        if hit_cycle:
            continue

        rows.extend(_collect_object_children(prop, root, f"{field_path}.", next_seen))
        if _has_type(prop.get("type"), "array") and isinstance(prop.get("items"), dict):
            items_node, items_seen, items_cycle = _resolve_node(
                prop["items"], root, next_seen
            )
            if not items_cycle:
                rows.extend(
                    _collect_object_children(
                        items_node, root, f"{field_path}[].", items_seen
                    )
                )
    return rows


def _render_schema_section(schema: dict, rel_path: str) -> list[str]:
    """Render a single object schema as a Markdown subsection with a field table."""
    title = schema.get("title") or rel_path
    lines = [
        f"### {title}",
        "",
        f"Schema: `{rel_path}`",
        "",
    ]
    description = schema.get("description")
    if isinstance(description, str) and description.strip():
        lines.extend([description.strip(), ""])
    lines.extend(
        [
            "| Name | Type | Required | Description |",
            "| --- | --- | --- | --- |",
        ]
    )
    rows = _collect_fields(
        schema.get("properties", {}),
        set(schema.get("required", [])),
        schema,
    )
    for field_path, type_str, req_str, desc in rows:
        lines.append(f"| `{field_path}` | {type_str} | {req_str} | {desc} |")
    lines.append("")
    return lines


def _render_schema_group(
    title: str, paths: list[Path], contracts_dir: Path
) -> list[str]:
    """Render a heading and schema subsections for a list of schema files."""
    if not paths:
        return []
    lines = [f"## {title}", ""]
    for path in paths:
        schema = json.loads(path.read_text(encoding="utf-8"))
        rel_path = path.relative_to(contracts_dir).as_posix()
        lines.extend(_render_schema_section(schema, rel_path))
    return lines


def _render_events_section(events_dir: Path, contracts_dir: Path) -> list[str]:
    """Render the Event Schemas summary table and per-event field tables."""
    if not events_dir.is_dir():
        return []
    event_files = sorted(events_dir.glob("*.schema.json"))
    if not event_files:
        return []

    loaded: list[tuple[Path, str, dict]] = []
    lines = [
        "## Event Schemas",
        "",
        "| Event | Event Type | Schema |",
        "| --- | --- | --- |",
    ]
    for path in event_files:
        schema = json.loads(path.read_text(encoding="utf-8"))
        rel_path = path.relative_to(contracts_dir).as_posix()
        loaded.append((path, rel_path, schema))
        event_name = _escape_cell(str(schema.get("title") or path.stem))
        event_type = schema.get("properties", {}).get("eventType", {}).get("const", "")
        event_type_cell = f"`{event_type}`" if event_type else "-"
        lines.append(f"| {event_name} | {event_type_cell} | `{rel_path}` |")
    lines.append("")

    for _, rel_path, schema in loaded:
        lines.extend(_render_schema_section(schema, rel_path))
    return lines


def _render_cards_section(cards_dir: Path, contracts_dir: Path) -> list[str]:
    """Render the Agent Cards summary table."""
    if not cards_dir.is_dir():
        return []
    card_files = sorted(cards_dir.glob("*.json"))
    if not card_files:
        return []

    lines = [
        "## Agent Cards",
        "",
        "| Name | Skills | Card File |",
        "| --- | --- | --- |",
    ]
    for path in card_files:
        card = json.loads(path.read_text(encoding="utf-8"))
        rel_path = path.relative_to(contracts_dir).as_posix()
        name = _escape_cell(str(card.get("name") or path.stem))
        skills = ", ".join(
            f"`{s['id']}`"
            for s in card.get("skills", [])
            if isinstance(s, dict) and s.get("id")
        )
        lines.append(f"| {name} | {skills} | `{rel_path}` |")
    lines.append("")
    return lines


def render_contracts(contracts_dir: Path) -> str:
    """Read contracts_dir (read-only) and return deterministic Markdown documentation."""
    lines = [
        "# Contracts Reference",
        "",
        "Generated from `contracts/` schemas. Do not edit manually.",
        "",
    ]

    top_level_files = sorted(
        contracts_dir.glob("*.schema.json"),
        key=lambda p: (0 if p.name == "studycontext.schema.json" else 1, p.name),
    )
    lines.extend(_render_schema_group("Core Schemas", top_level_files, contracts_dir))

    skills_dir = contracts_dir / "skills"
    if skills_dir.is_dir():
        skill_files = sorted(skills_dir.glob("*.schema.json"))
        lines.extend(_render_schema_group("Skill Schemas", skill_files, contracts_dir))

    lines.extend(_render_events_section(contracts_dir / "events", contracts_dir))
    lines.extend(_render_cards_section(contracts_dir / "cards", contracts_dir))

    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint to render generated contract documentation."""
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(
        description="Render Markdown documentation from contracts/ schemas."
    )
    parser.add_argument(
        "--contracts-dir",
        type=Path,
        default=repo_root / "contracts",
        help="Path to the contracts/ directory.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=repo_root / "docs" / DEFAULT_OUTPUT_NAME,
        help="Output Markdown file path.",
    )
    args = parser.parse_args(argv)

    rendered = render_contracts(args.contracts_dir)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
