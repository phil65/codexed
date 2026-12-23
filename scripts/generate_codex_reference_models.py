"""Generate reference Pydantic models from the Codex app-server JSON Schema.

This script uses the ``codex`` CLI to generate the JSON Schema for the
app-server protocol, then converts it into Pydantic models using
``datamodel-codegen``.

Requirements:
    - ``codex`` CLI installed and on PATH
    - ``uv tool install datamodel-code-generator``

Usage:
    python scripts/generate_codex_reference_models.py
    # Or with uv:
    uv run python scripts/generate_codex_reference_models.py
"""

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any


PROJECT_ROOT = Path(__file__).parent.parent
OUTPUT_DIR = PROJECT_ROOT / "src" / "codexed" / "models"
OUTPUT_FILE = OUTPUT_DIR / "v2_protocol.py"
TYPES_OUTPUT_FILE = OUTPUT_DIR / "v2_types.py"
SCHEMA_FILENAME = "codex_app_server_protocol.v2.schemas.json"


def check_codex_cli() -> str:
    """Check that the codex CLI is available and return its path."""
    codex = shutil.which("codex")
    if not codex:
        print("Error: 'codex' CLI not found on PATH.", file=sys.stderr)
        print("Install it from https://github.com/openai/codex", file=sys.stderr)
        sys.exit(1)
    print(f"Found codex CLI: {codex}")
    return codex


def get_codex_version(codex: str) -> str:
    """Return the ``codex --version`` output (e.g. ``codex-cli 0.171.0``)."""
    result = subprocess.run([codex, "--version"], capture_output=True, text=True, check=True)
    version = result.stdout.strip()
    print(f"  Codex version: {version}")
    return version


def generate_schema(codex: str, out_dir: Path) -> Path:
    """Run ``codex app-server generate-json-schema`` and return schema path."""
    print("Generating JSON Schema from codex app-server...")
    result = subprocess.run(
        [
            codex,
            "app-server",
            "generate-json-schema",
            "--out",
            str(out_dir),
            "--experimental",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        print(f"Error generating schema: {result.stderr}", file=sys.stderr)
        sys.exit(1)

    schema_path = out_dir / SCHEMA_FILENAME
    if not schema_path.exists():
        print(f"Error: Expected schema file not found: {schema_path}", file=sys.stderr)
        sys.exit(1)

    lines = schema_path.read_text().count("\n")
    print(f"  Generated schema: {lines} lines")
    return schema_path


def generate_models(schema_path: Path) -> None:
    """Generate Pydantic models using datamodel-codegen."""
    print("Generating Pydantic models with datamodel-codegen...")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    cmd = [
        "uv",
        "tool",
        "run",
        "--from",
        "datamodel-code-generator@latest",
        "datamodel-codegen",
        "--input",
        str(schema_path),
        "--input-file-type",
        "jsonschema",
        "--output",
        str(OUTPUT_FILE),
        "--output-model-type",
        "pydantic_v2.BaseModel",
        "--target-python-version",
        "3.14",
        "--target-pydantic-version",
        "2",
        "--use-standard-collections",
        "--use-standard-primitive-types",
        "--snake-case-field",
        "--no-alias",
        "--base-class",
        "codexed.models.base.CodexBaseModel",
        "--field-constraints",
        "--use-schema-description",
        "--use-field-description",
        "--use-double-quotes",
        "--enum-field-as-literal",
        "all",
        # "--naming-strategy",
        # "primary-first",
        # "--collapse-root-models",
        # "--reuse-model",
        "--use-one-literal-as-default",
        "--keep-model-order",
        "--use-title-as-name",
        "--enable-command-header",
        # "--collapse-root-models-name-strategy",
        # "parent",
        # "--use-root-model-type-alias",
        "--use-type-alias",
        "--formatters",
        "ruff-check",
        "ruff-format",
    ]

    result = subprocess.run(cmd, capture_output=True, text=True, check=False)

    if result.returncode != 0:
        print(f"Error generating models: {result.stderr}", file=sys.stderr)
        sys.exit(1)

    if result.stderr:
        print(f"  Warnings: {result.stderr}")

    print(f"  Generated models to {OUTPUT_FILE}")


_PRIMITIVE_ALIASES = {"string": "str", "integer": "int", "number": "float", "boolean": "bool"}


def find_primitive_aliases(schema_path: Path) -> dict[str, str]:
    """Map bare primitive schema definitions (e.g. ``{"type": "string"}``) to Python types.

    datamodel-codegen drops such definitions when they carry no description,
    while still referencing them by name elsewhere.
    """
    schema = json.loads(schema_path.read_text())
    definitions: dict[str, dict[str, object]] = (
        schema.get("definitions") or schema.get("$defs") or {}
    )
    return {
        name: _PRIMITIVE_ALIASES[definition["type"]]
        for name, definition in definitions.items()
        if set(definition) == {"type"}
        and isinstance(definition["type"], str)
        and definition["type"] in _PRIMITIVE_ALIASES
    }


def find_snake_case_models(schema_path: Path) -> list[tuple[str | None, frozenset[str]]]:
    """Schema objects whose properties are snake_case on the wire: (title, property names).

    ``CodexBaseModel`` adds camelCase aliases to every field, which renames e.g. ``call_id``
    of a Responses API item to ``callId`` when serializing. No schema object mixes snake_case
    and camelCase properties, so these get the alias-free ``SnakeCaseModel`` base instead.
    Untitled objects (inline ``oneOf`` variants) are matched by their property names.
    """
    schema = json.loads(schema_path.read_text())
    definitions: dict[str, Any] = schema.get("definitions") or schema.get("$defs") or {}
    found: list[tuple[str | None, frozenset[str]]] = []

    def walk(node: Any, default_title: str | None) -> None:
        if isinstance(node, dict):
            props = node.get("properties")
            if isinstance(props, dict) and any("_" in key.strip("_") for key in props):
                found.append((node.get("title") or default_title, frozenset(props)))
            for value in node.values():
                walk(value, None)
        elif isinstance(node, list):
            for value in node:
                walk(value, None)

    for name, definition in definitions.items():
        walk(definition, name)
    return found


def find_underscore_properties(schema_path: Path) -> set[str]:
    """Property names with a leading underscore (``_meta``, ``_default``)."""
    schema = json.loads(schema_path.read_text())
    names: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            props = node.get("properties")
            if isinstance(props, dict):
                names.update(key for key in props if key.startswith("_"))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(schema)
    return names


def apply_underscore_aliases(content: str, underscore_properties: set[str]) -> str:
    """Alias ``field_meta`` (datamodel-codegen's name for ``_meta``) back to ``_meta``.

    With ``--no-alias`` the field would otherwise get the camelCase alias ``fieldMeta`` from
    ``CodexBaseModel`` (or none from ``SnakeCaseModel``), both wrong on the wire.
    """
    for prop in sorted(underscore_properties):
        field = f"field{prop}"
        alias = f'alias="{prop}"'
        content = re.sub(
            rf"^(    {field}: [^=\n]+?) = None$",
            rf"\1 = Field(None, {alias})",
            content,
            flags=re.MULTILINE,
        )
        content = re.sub(
            rf"^(    {field}: [^=\n]+?)$", rf"\1 = Field({alias})", content, flags=re.MULTILINE
        )
        content = re.sub(
            rf"^(    {field}: [^=\n]+? = Field\()(?!.*{alias})",
            rf"\1{alias}, ",
            content,
            flags=re.MULTILINE,
        )
        unaliased = re.findall(rf"^    {field}:(?!.*{alias}).*$", content, re.MULTILINE)
        if unaliased:
            print(f"  Warning: {field} fields left without alias: {unaliased}")
    return content


def _class_fields(content: str) -> dict[str, frozenset[str]]:
    """Map each ``CodexBaseModel`` class in the generated code to its field names."""
    classes: dict[str, frozenset[str]] = {}
    pattern = r"^class (\w+)\(CodexBaseModel\):\n(.*?)(?=^\S)"
    for match in re.finditer(pattern, content, re.MULTILINE | re.DOTALL):
        fields = re.findall(r"^    (\w+):", match.group(2), re.MULTILINE)
        classes[match.group(1)] = frozenset(fields)
    return classes


def apply_snake_case_bases(
    content: str, snake_case_models: list[tuple[str | None, frozenset[str]]]
) -> str:
    """Give the generated classes of snake_case schema objects the ``SnakeCaseModel`` base."""
    classes = _class_fields(content)
    targets: set[str] = set()
    unmatched: list[str] = []
    for title, props in snake_case_models:
        if title is not None:
            # Variants merged with their parent's properties, clashes suffixed with digits.
            candidates = [
                name
                for name, fields in classes.items()
                if re.fullmatch(rf"{title}\d*", name) and props <= fields
            ]
        else:
            candidates = [name for name, fields in classes.items() if fields == props]
            candidates = candidates if len(candidates) == 1 else []
        if candidates:
            targets.update(candidates)
        else:
            unmatched.append(f"{title or '?'} {sorted(props)}")
    if unmatched:
        print("  Warning: snake_case schema objects without a unique class:")
        for line in unmatched:
            print(f"    {line}")
    for name in targets:
        content = content.replace(
            f"class {name}(CodexBaseModel):", f"class {name}(SnakeCaseModel):"
        )
    return content.replace(
        "from codexed.models.base import CodexBaseModel\n",
        "from codexed.models.base import CodexBaseModel, SnakeCaseModel\n",
    )


def post_process(
    primitive_aliases: dict[str, str],
    snake_case_models: list[tuple[str | None, frozenset[str]]],
    underscore_properties: set[str],
    codex_version: str,
) -> None:
    """Fix known datamodel-codegen issues in the generated file."""
    print("Post-processing generated models...")
    content = OUTPUT_FILE.read_text()
    original = content

    # Record which codex CLI produced the schema (datamodel-codegen header is first).
    header = "# generated by datamodel-codegen:\n"
    codex_line = f"#   codex:     {codex_version} (codex --version)\n"
    if content.startswith(header):
        content = header + codex_line + content.removeprefix(header)
    else:
        content = codex_line + content

    # Re-add bare primitive aliases that datamodel-codegen dropped but still references.
    missing = [
        f"type {name} = {python_type}\n"
        for name, python_type in sorted(primitive_aliases.items())
        if re.search(rf"\b{name}\b", content)
        and not re.search(rf"^(type {name} =|class {name}\b)", content, re.MULTILINE)
    ]
    if missing:
        first_definition = re.search(r"^(type |class )", content, re.MULTILINE)
        insert_at = first_definition.start() if first_definition else len(content)
        content = content[:insert_at] + "".join(missing) + "\n\n" + content[insert_at:]

    # Replace constr(pattern=...) with str in dict key positions.
    content = re.sub(r"constr\(pattern=r?['\"][^'\"]*['\"]\)", "str", content)

    # Remove unused constr import if no constr() usages remain outside imports
    non_import_lines = [
        line for line in content.splitlines() if not line.strip().startswith(("from ", "import "))
    ]
    if "constr" not in "\n".join(non_import_lines):
        content = re.sub(r",\s*constr", "", content)
        content = re.sub(r"constr,\s*", "", content)
        content = content.replace("from pydantic import constr\n", "")

    # Rename Notification1 envelope classes to Message.
    # datamodel-codegen appends "1" when a name clashes with the params class.
    # We rename FooNotification1 -> FooMessage (the envelope with method + params).
    content = re.sub(r"\b(\w+)Notification1\b", r"\1Message", content)
    # Newer datamodel-codegen versions name the envelope FooNotificationModel instead.
    content = re.sub(r"\b(\w+)NotificationModel\b", r"\1Message", content)

    # Envelope classes where the params class has a different prefix,
    # so datamodel-codegen didn't append "1". Rename explicitly.
    content = content.replace("ThreadCompactedNotification", "ThreadCompactedMessage")

    # Inline simple Annotated[Literal["x"], Field(...)] type aliases so Pydantic
    # can resolve them as plain Literals (needed for discriminators, etc.).
    # Only matches aliases that are exactly one Literal + one Field, nothing else.
    literal_aliases: dict[str, str] = {}
    # Multi-line: type X = Annotated[\n  Literal["x"], Field(...)\n]
    for m in re.finditer(
        r"^type (\w+) = Annotated\[\n"
        r'\s+Literal\["([^"]+)"\],?\s*'
        r"Field\([^)]*\),?\n"
        r"\]\n",
        content,
        re.MULTILINE,
    ):
        literal_aliases[m.group(1)] = m.group(2)
        content = content.replace(m.group(0), "")
    # Single-line: type X = Annotated[Literal["x"], Field(...)]
    for m in re.finditer(
        r'^type (\w+) = Annotated\[Literal\["([^"]+)"\], Field\([^)]*\)\]\n',
        content,
        re.MULTILINE,
    ):
        literal_aliases[m.group(1)] = m.group(2)
        content = content.replace(m.group(0), "")
    for alias_name, literal_value in literal_aliases.items():
        # Replace field annotations: `field: AliasName = Field(...)`
        content = re.sub(
            rf"(\w+): {alias_name} = Field\([^)]+\)",
            rf'\1: Literal["{literal_value}"] = "{literal_value}"',
            content,
        )

    # Newer datamodel-codegen versions end the file with one `X.model_rebuild()` per model.
    # The models build on first use (`defer_build`); all of them at import takes 2.5 s more.
    content = re.sub(r"^\w+\.model_rebuild\(\)\n", "", content, flags=re.MULTILINE).rstrip() + "\n"

    content = apply_snake_case_bases(content, snake_case_models)
    content = apply_underscore_aliases(content, underscore_properties)

    if content != original:
        OUTPUT_FILE.write_text(content)
        print("  Applied post-processing fixes")
    else:
        print("  No post-processing needed")


def split_types() -> None:
    """Split pure scalar/Literal type aliases out of ``v2_protocol.py`` into ``v2_types.py``."""
    from schemez import split_scalar_type_aliases

    content = OUTPUT_FILE.read_text()
    header_lines = [line for line in content.splitlines()[:6] if line.startswith("#")]
    header = (
        "\n".join(header_lines)
        + '\n\n"""Generated scalar and literal type aliases from the Codex v2 protocol schema."""'
    )
    result = split_scalar_type_aliases(
        content,
        types_module="codexed.models.v2_types",
        header=header,
    )
    TYPES_OUTPUT_FILE.write_text(result.types_source)
    OUTPUT_FILE.write_text(result.models_source)
    print(
        f"  Extracted {len(result.extracted_names)} scalar/literal aliases to {TYPES_OUTPUT_FILE}"
    )


def write_init() -> None:
    """Write __init__.py for the reference package if it doesn't exist."""
    init_file = OUTPUT_DIR / "__init__.py"
    if not init_file.exists():
        init_file.write_text(
            '"""Reference models generated from the Codex app-server JSON Schema.\n'
            "\n"
            "These models are auto-generated and should not be edited manually.\n"
            "Re-generate with: python scripts/generate_codex_reference_models.py\n"
            '"""\n'
        )
        print(f"  Created {init_file}")


def verify_output() -> None:
    """Verify the generated file exists and has content."""
    if not OUTPUT_FILE.exists():
        print(f"Error: Output file {OUTPUT_FILE} not found!", file=sys.stderr)
        sys.exit(1)

    content = OUTPUT_FILE.read_text()
    lines = content.count("\n")
    model_count = content.count("class ")
    print(f"  Verified: {lines} lines, {model_count} model classes")


def main() -> None:
    """Main entry point."""
    print("=" * 60)
    print("Codex App-Server Reference Model Generation")
    print("=" * 60)

    try:
        codex = check_codex_cli()
        codex_version = get_codex_version(codex)

        with tempfile.TemporaryDirectory(prefix="codex-schema-") as tmpdir:
            schema_path = generate_schema(codex, Path(tmpdir))
            generate_models(schema_path)
            primitive_aliases = find_primitive_aliases(schema_path)
            snake_case_models = find_snake_case_models(schema_path)
            underscore_properties = find_underscore_properties(schema_path)

        post_process(primitive_aliases, snake_case_models, underscore_properties, codex_version)
        split_types()
        write_init()
        verify_output()

        print("\n" + "=" * 60)
        print("Success! Reference models generated.")
        print("=" * 60)
        print(f"\nOutput: {OUTPUT_FILE}")

    except subprocess.CalledProcessError as e:
        print(f"\nError: Command failed: {e}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:  # noqa: BLE001
        print(f"\nUnexpected error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
