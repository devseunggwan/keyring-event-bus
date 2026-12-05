#!/usr/bin/env python3
"""Validate hooks/manifest.json against hooks/manifest.schema.json.

Stdlib only, and the schema subset it understands is small on purpose: type,
enum, required, properties, additionalProperties, items, minimum, minItems,
minLength. Extend the walker before using a new keyword.

Also checks cross-file invariants the schema cannot:
  - every hook's impl exists on disk and is executable,
  - every hook has a spec.md next to it,
  - every hook appears in docs/hook/INDEX.md,
  - every skill dir under skills/ has a SKILL.md whose `name` matches the dir.

Exit 0 when clean, 1 with a list of problems otherwise.
"""
from __future__ import annotations

import json
import os
import re
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "hooks" / "manifest.json"
SCHEMA = ROOT / "hooks" / "manifest.schema.json"
INDEX = ROOT / "docs" / "hook" / "INDEX.md"

TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
}


def walk(value, schema, path, errors):
    t = schema.get("type")
    if t:
        py = TYPES[t]
        if py is int:
            if not isinstance(value, int) or isinstance(value, bool):
                errors.append(f"{path}: expected integer")
                return
        elif not isinstance(value, py):
            errors.append(f"{path}: expected {t}")
            return
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in {schema['enum']}")
    if isinstance(value, str) and "minLength" in schema and len(value) < schema["minLength"]:
        errors.append(f"{path}: shorter than minLength")
    if isinstance(value, int) and "minimum" in schema and value < schema["minimum"]:
        errors.append(f"{path}: below minimum")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: fewer than minItems")
        item_schema = schema.get("items")
        if item_schema:
            for i, item in enumerate(value):
                walk(item, item_schema, f"{path}[{i}]", errors)
    if isinstance(value, dict):
        for req in schema.get("required", []):
            if req not in value:
                errors.append(f"{path}: missing required {req!r}")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    errors.append(f"{path}: unexpected property {key!r}")
        for key, sub in props.items():
            if key in value:
                walk(value[key], sub, f"{path}.{key}", errors)


def check_hooks(manifest, errors):
    index_text = INDEX.read_text() if INDEX.exists() else ""
    for hook in manifest.get("hooks", []):
        name, role, impl = hook["name"], hook["role"], hook["impl"]
        hook_dir = ROOT / "hooks" / role / name
        impl_path = hook_dir / impl
        if not impl_path.exists():
            errors.append(f"hook {name}: impl missing at {impl_path.relative_to(ROOT)}")
        elif not os.stat(impl_path).st_mode & stat.S_IXUSR:
            errors.append(f"hook {name}: impl not executable")
        if not (hook_dir / "spec.md").exists():
            errors.append(f"hook {name}: spec.md missing")
        if name not in index_text:
            errors.append(f"hook {name}: not listed in docs/hook/INDEX.md")


def check_skills(errors):
    for skill_md in sorted((ROOT / "skills").glob("*/SKILL.md")):
        text = skill_md.read_text()
        m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
        if not m:
            errors.append(f"{skill_md.parent.name}: no frontmatter")
            continue
        front = m.group(1)
        name = re.search(r"^name:\s*(\S+)", front, re.M)
        if not name or name.group(1) != skill_md.parent.name:
            errors.append(f"{skill_md.parent.name}: frontmatter name mismatch")
        if "when_to_use:" not in front:
            errors.append(f"{skill_md.parent.name}: missing when_to_use")
        elif 'Triggers on "' not in front:
            errors.append(f"{skill_md.parent.name}: when_to_use lacks Triggers on")


def main() -> int:
    errors: list[str] = []
    manifest = json.loads(MANIFEST.read_text())
    schema = json.loads(SCHEMA.read_text())
    walk(manifest, schema, "manifest", errors)
    if not errors:
        check_hooks(manifest, errors)
    check_skills(errors)
    if errors:
        print("manifest check FAILED", file=sys.stderr)
        for e in errors:
            print("  -", e, file=sys.stderr)
        return 1
    hooks = len(manifest.get("hooks", []))
    skills = len(list((ROOT / "skills").glob("*/SKILL.md")))
    print(f"manifest check OK ({hooks} hooks, {skills} skills)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
