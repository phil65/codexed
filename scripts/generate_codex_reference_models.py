"""Generate Pydantic models from the JSON Schema of the Codex app-server.

Writes ``v2_protocol.py`` and ``v2_types.py`` in ``src/codexed/models``. The schema comes from the
``codex`` CLI on ``PATH``: its version is the protocol version the models follow.

Usage:
    uv run python scripts/generate_codex_reference_models.py
"""

from pathlib import Path
import re
import subprocess
import tempfile

import oxmodel


MODELS_DIR = Path(__file__).parent.parent / "src" / "codexed" / "models"
SCHEMA_FILENAME = "codex_app_server_protocol.v2.schemas.json"


def generate_models(schema_path: Path) -> tuple[str, str]:
    """Generate the module with the models and that with the literals and scalars."""
    generated = oxmodel.generate(
        schema_path,
        alias_config=False,
        base_class="codexed.models.base.WireNameModel",
        constant_defaults=True,
        line_length=100,
        snake_case=True,
        types_module="codexed.models.v2_types",
    )
    for warning in generated.warnings:
        print(f"Warning: {warning}")
    # A notification (method + params) that is called like its params: `ErrorNotification` are the
    # params, `ErrorMessage` is the notification.
    code = re.sub(r"\bServerNotification(\w+)Notification\b", r"\1Message", generated.code)
    assert generated.types is not None
    return code.replace("ThreadCompactedNotification", "ThreadCompactedMessage"), generated.types


def main() -> None:
    """Generate both modules."""
    version = subprocess.check_output(["codex", "--version"], text=True).strip()
    with tempfile.TemporaryDirectory(prefix="codex-schema-") as tmp:
        command = ["codex", "app-server", "generate-json-schema", "--experimental", "--out", tmp]
        subprocess.run(command, check=True)
        models, types = generate_models(Path(tmp, SCHEMA_FILENAME))

    # The types can be imported without the models.
    docstring = '"""Scalar and literal types of the Codex app-server protocol."""\n'
    for name, code, more in (("v2_types", types, f"\n{docstring}"), ("v2_protocol", models, "")):
        header, code = code.split("\n", 1)
        header += f"\n#   codex:     {version} (codex --version)\n"
        (MODELS_DIR / f"{name}.py").write_text(f"{header}{more}{code}")
    print(f"Generated the models of {version}")


if __name__ == "__main__":
    main()
