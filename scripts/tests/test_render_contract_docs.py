"""Tests for scripts/render_contract_docs.py."""

import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import render_contract_docs as rcd  # noqa: E402


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def test_render_skill_schema_flat_fields_and_enums(tmp_path: Path) -> None:
    """Slice 1: skill schema renders title, file path, flat fields, required yes/no, descriptions, and enums."""
    _write_json(
        tmp_path / "skills" / "z_second.schema.json",
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "z.second output",
            "type": "object",
            "required": ["id"],
            "properties": {
                "id": {"type": "string", "description": "Unique identifier"},
            },
        },
    )
    _write_json(
        tmp_path / "skills" / "a_triage.schema.json",
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "triage.score output",
            "type": "object",
            "required": ["priorityScore", "priorityTier"],
            "properties": {
                "priorityScore": {
                    "type": "integer",
                    "description": "Numeric urgency score",
                },
                "priorityTier": {
                    "type": "string",
                    "enum": ["STAT", "URGENT", "ROUTINE"],
                    "description": "Assigned urgency tier",
                },
                "notes": {
                    "type": "string",
                },
            },
        },
    )

    out = rcd.render_contracts(tmp_path)

    # Deterministic ordering: a_triage comes before z_second
    assert out.index("a_triage.schema.json") < out.index("z_second.schema.json")

    # Title and relative file path
    assert "triage.score output" in out
    assert "skills/a_triage.schema.json" in out

    # Table header
    assert "| Name | Type | Required | Description |" in out

    # Required yes/no, types, descriptions, and enum rendering
    assert "| `priorityScore` | `integer` | yes | Numeric urgency score |" in out
    assert (
        "| `priorityTier` | `string` (enum: `STAT \\| URGENT \\| ROUTINE`) | yes | Assigned urgency tier |"
        in out
    )
    assert "| `notes` | `string` | no |  |" in out or "| `notes` | `string` | no | - |" in out


def test_render_nested_arrays_const_unions_and_local_refs(tmp_path: Path) -> None:
    """Slice 2: nested objects (a.b), arrays (a[].b), const, union types, and #/$defs refs with cycles."""
    _write_json(
        tmp_path / "skills" / "complex.schema.json",
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "complex.skill output",
            "type": "object",
            "required": ["eventType", "meta", "channelResults", "score", "level"],
            "properties": {
                "eventType": {"const": "complex.done", "description": "Fixed event name"},
                "score": {"type": ["number", "null"], "description": "Optional confidence"},
                "meta": {
                    "type": "object",
                    "description": "Metadata block",
                    "required": ["source"],
                    "properties": {
                        "source": {"type": "string", "description": "Origin system"},
                        "tag": {"type": "string"},
                    },
                },
                "channelResults": {
                    "type": "array",
                    "description": "Per-channel outcomes",
                    "items": {
                        "type": "object",
                        "required": ["status"],
                        "properties": {
                            "status": {"type": "string", "enum": ["OK", "ERR"]},
                        },
                    },
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "level": {"$ref": "#/$defs/level"},
                "node": {"$ref": "#/$defs/treeNode"},
            },
            "$defs": {
                "level": {
                    "type": "object",
                    "required": ["rank"],
                    "properties": {
                        "rank": {"type": "integer", "description": "1-based rank"},
                    },
                },
                "treeNode": {
                    "type": "object",
                    "required": ["label"],
                    "properties": {
                        "label": {"type": "string"},
                        "child": {"$ref": "#/$defs/treeNode"},
                    },
                },
            },
        },
    )

    out = rcd.render_contracts(tmp_path)

    # const
    assert '| `eventType` | `const: "complex.done"` | yes | Fixed event name |' in out
    # union type
    assert "| `score` | `number \\| null` | yes | Optional confidence |" in out
    # nested object a.b
    assert "| `meta` | `object` | yes | Metadata block |" in out
    assert "| `meta.source` | `string` | yes | Origin system |" in out
    assert "| `meta.tag` | `string` | no |  |" in out
    # array of objects a[].b
    assert "| `channelResults` | `array<object>` | yes | Per-channel outcomes |" in out
    assert "| `channelResults[].status` | `string` (enum: `OK \\| ERR`) | yes |  |" in out
    # array of primitives
    assert "| `tags` | `array<string>` | no |  |" in out
    # $ref to $defs
    assert "| `level` | `object` | yes |  |" in out
    assert "| `level.rank` | `integer` | yes | 1-based rank |" in out
    # cycle protection: treeNode expands once, then stops instead of infinite recursion
    assert "| `node.label` | `string` | yes |  |" in out
    assert "| `node.child` |" in out


def test_render_nullable_object_preserves_union_and_children(tmp_path: Path) -> None:
    """Nullable union object (["object", "null"]) renders union type and child fields."""
    _write_json(
        tmp_path / "skills" / "nullable_obj.schema.json",
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "nullable.object output",
            "type": "object",
            "required": ["patient"],
            "properties": {
                "patient": {
                    "type": ["object", "null"],
                    "description": "Optional patient details",
                    "required": ["name"],
                    "properties": {
                        "name": {"type": "string", "description": "Full name"},
                    },
                },
            },
        },
    )

    out = rcd.render_contracts(tmp_path)

    assert "| `patient` | `object \\| null` | yes | Optional patient details |" in out
    assert "| `patient.name` | `string` | yes | Full name |" in out


def test_render_nullable_array_preserves_union_and_children(tmp_path: Path) -> None:
    """Nullable union array (["array", "null"]) renders union type and item fields."""
    _write_json(
        tmp_path / "skills" / "nullable_arr.schema.json",
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "nullable.array output",
            "type": "object",
            "required": ["channelResults"],
            "properties": {
                "channelResults": {
                    "type": ["array", "null"],
                    "description": "Optional channel list",
                    "items": {
                        "type": "object",
                        "required": ["status"],
                        "properties": {
                            "status": {"type": "string"},
                        },
                    },
                },
            },
        },
    )

    out = rcd.render_contracts(tmp_path)

    assert "| `channelResults` | `array<object> \\| null` | yes | Optional channel list |" in out
    assert "| `channelResults[].status` | `string` | yes |  |" in out


def test_render_array_items_const_nested_array_and_ref(tmp_path: Path) -> None:
    """Array items with const, nested arrays, $ref, enums, and union types preserve type info."""
    _write_json(
        tmp_path / "skills" / "array_items.schema.json",
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "array.items output",
            "type": "object",
            "properties": {
                "markers": {
                    "type": "array",
                    "items": {"const": "FLAG"},
                },
                "matrix": {
                    "type": "array",
                    "items": {
                        "type": "array",
                        "items": {"type": "integer"},
                    },
                },
                "links": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/linkItem"},
                },
                "grades": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["A", "B"]},
                },
                "scores": {
                    "type": "array",
                    "items": {"type": ["number", "null"]},
                },
            },
            "$defs": {
                "linkItem": {
                    "type": "object",
                    "required": ["href"],
                    "properties": {
                        "href": {"type": "string"},
                        "children": {
                            "type": "array",
                            "items": {"$ref": "#/$defs/linkItem"},
                        },
                    },
                },
            },
        },
    )

    out = rcd.render_contracts(tmp_path)

    assert '| `markers` | `array<const: "FLAG">` | no |  |' in out
    assert "| `matrix` | `array<array<integer>>` | no |  |" in out
    assert "| `links` | `array<object>` | no |  |" in out
    assert "| `links[].href` | `string` | yes |  |" in out
    assert "| `links[].children` | `array<ref: #/$defs/linkItem>` | no |  |" in out
    assert "| `grades` | `array<string>` (enum: `A \\| B`) | no |  |" in out
    assert "| `scores` | `array<number \\| null>` | no |  |" in out


def test_render_cards_events_and_top_level_schemas(tmp_path: Path) -> None:
    """Slice 3: agent cards summary table, event schemas (summary + details), and top-level schemas."""
    _write_json(
        tmp_path / "studycontext.schema.json",
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "StudyContext",
            "description": "Canonical lean envelope.",
            "type": "object",
            "required": ["workflowId"],
            "properties": {
                "workflowId": {"type": "string", "description": "Correlation id"},
            },
        },
    )
    _write_json(
        tmp_path / "escalation-policy.schema.json",
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "EscalationPolicy",
            "type": "object",
            "required": ["defaultTier"],
            "properties": {
                "defaultTier": {"type": "string"},
            },
        },
    )
    _write_json(
        tmp_path / "events" / "ris-finalized.schema.json",
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "ReportFinalizedEvent",
            "type": "object",
            "required": ["eventType"],
            "properties": {
                "eventType": {"const": "ris.report.finalized"},
                "status": {"type": "string", "enum": ["preliminary", "final"]},
            },
        },
    )
    _write_json(
        tmp_path / "cards" / "communications.json",
        {
            "name": "Communications Agent",
            "skills": [
                {"id": "comms.dispatch", "name": "Dispatch"},
                {"id": "comms.escalate", "name": "Escalate"},
            ],
        },
    )

    out = rcd.render_contracts(tmp_path)

    # Top-level schemas (StudyContext first)
    assert "StudyContext" in out
    assert "`studycontext.schema.json`" in out
    assert "Canonical lean envelope." in out
    assert "EscalationPolicy" in out
    assert "`escalation-policy.schema.json`" in out
    assert out.index("studycontext.schema.json") < out.index("escalation-policy.schema.json")

    # Event schemas summary table + field details
    assert "| Event | Event Type | Schema |" in out
    assert "| ReportFinalizedEvent | `ris.report.finalized` | `events/ris-finalized.schema.json` |" in out
    assert '| `eventType` | `const: "ris.report.finalized"` | yes |  |' in out

    # Agent cards summary table
    assert "| Name | Skills | Card File |" in out
    assert "| Communications Agent | `comms.dispatch`, `comms.escalate` | `cards/communications.json` |" in out


def test_render_real_contracts_deterministic_and_complete() -> None:
    """Seam 2: real contracts/ directory renders deterministically and includes every schema and card."""
    contracts_dir = HERE.parents[1] / "contracts"
    first = rcd.render_contracts(contracts_dir)
    second = rcd.render_contracts(contracts_dir)

    assert first == second

    for schema_path in sorted(contracts_dir.rglob("*.schema.json")):
        rel = schema_path.relative_to(contracts_dir).as_posix()
        assert f"`{rel}`" in first, f"Missing schema in output: {rel}"

    for card_path in sorted((contracts_dir / "cards").glob("*.json")):
        rel = card_path.relative_to(contracts_dir).as_posix()
        assert f"`{rel}`" in first, f"Missing card in output: {rel}"

    # Nested additionalProperties in escalation-policy.schema.json must be rendered
    assert "| `tiers.<key>.levels` |" in first
    assert "| `tiers.<key>.levels[].targetRole` |" in first


def test_render_additional_properties_object_and_scalar(tmp_path: Path) -> None:
    """Objects with additionalProperties schema render nested fields and enums."""
    _write_json(
        tmp_path / "policy.schema.json",
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "Policy",
            "type": "object",
            "required": ["tiers"],
            "properties": {
                "tiers": {
                    "type": "object",
                    "description": "Map of tier name to ladder.",
                    "additionalProperties": {
                        "type": "object",
                        "required": ["levels"],
                        "properties": {
                            "levels": {
                                "type": "array",
                                "items": {"$ref": "#/$defs/level"},
                            },
                        },
                    },
                },
                "labels": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "string",
                        "enum": ["LOW", "HIGH"],
                    },
                },
            },
            "$defs": {
                "level": {
                    "type": "object",
                    "required": ["urgency"],
                    "properties": {
                        "urgency": {
                            "type": "string",
                            "enum": ["routine", "urgent", "critical"],
                        },
                    },
                },
            },
        },
    )

    out = rcd.render_contracts(tmp_path)

    assert "| `tiers` | `object` | yes | Map of tier name to ladder. |" in out
    assert "| `tiers.<key>.levels` | `array<object>` | yes |  |" in out
    assert (
        "| `tiers.<key>.levels[].urgency` | `string` (enum: `routine \\| urgent \\| critical`) | yes |  |"
        in out
    )
    assert "| `labels` | `object` | no |  |" in out
    assert "| `labels.<key>` | `string` (enum: `LOW \\| HIGH`) | no |  |" in out


def test_cli_writes_output_and_defaults_to_uppercase_contracts_md(
    tmp_path: Path,
) -> None:
    """CLI writes deterministic Markdown to --output, defaults to docs/CONTRACTS.md, and rejects --check."""
    contracts_dir = tmp_path / "contracts"
    output_file = tmp_path / "docs" / "CONTRACTS.md"
    _write_json(
        contracts_dir / "studycontext.schema.json",
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "StudyContext",
            "type": "object",
            "required": ["workflowId"],
            "properties": {
                "workflowId": {"type": "string"},
            },
        },
    )

    assert (
        rcd.main(["--contracts-dir", str(contracts_dir), "--output", str(output_file)])
        == 0
    )
    assert output_file.is_file()
    assert "| `workflowId` | `string` | yes |  |" in output_file.read_text(
        encoding="utf-8"
    )

    # Default output path must be docs/CONTRACTS.md (uppercase)
    assert rcd.DEFAULT_OUTPUT_NAME == "CONTRACTS.md"

    # --check is out of scope for #49 and should not be present
    with pytest.raises(SystemExit) as exc_info:
        rcd.main(
            [
                "--contracts-dir",
                str(contracts_dir),
                "--output",
                str(output_file),
                "--check",
            ]
        )
    assert exc_info.value.code == 2


def test_readme_links_to_generated_contracts_doc() -> None:
    """README.md links to docs/CONTRACTS.md and docs/CONTRACTS.md matches contracts/."""
    repo_root = HERE.parents[1]
    readme_text = (repo_root / "README.md").read_text(encoding="utf-8")
    assert "docs/CONTRACTS.md" in readme_text

    contracts_doc = repo_root / "docs" / "CONTRACTS.md"
    assert contracts_doc.is_file()
    expected = rcd.render_contracts(repo_root / "contracts")
    assert contracts_doc.read_text(encoding="utf-8") == expected

