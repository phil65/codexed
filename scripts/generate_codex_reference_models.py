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
from schemez import split_scalar_type_aliases


MODELS_DIR = Path(__file__).parent.parent / "src" / "codexed" / "models"
SCHEMA_FILENAME = "codex_app_server_protocol.v2.schemas.json"


def generate_models(schema_path: Path) -> str:
    """Generate the module with all models."""
    generated = oxmodel.generate(
        schema_path,
        base_class="codexed.models.base.WireNameModel",
        constant_defaults=True,
        line_length=100,
        snake_case=True,
    )
    for warning in generated.warnings:
        print(f"Warning: {warning}")
    # `WireNameModel` has the config for aliases: like in the hand-written models, `model_dump()`
    # gives field names, and `by_alias=True` what goes over the wire.
    alias_config = r"(, )?(validate_by_name=True, )?serialize_by_alias=True"
    code = re.sub(alias_config, "", generated.code)
    code = code.replace("    model_config = ConfigDict()\n\n", "")
    # A notification (method + params) that is called like its params: `ErrorNotification` are the
    # params, `ErrorMessage` is the notification.
    code = re.sub(r"\bServerNotification(\w+)Notification\b", r"\1Message", code)
    return code.replace("ThreadCompactedNotification", "ThreadCompactedMessage")


def main() -> None:
    """Generate both modules."""
    version = subprocess.check_output(["codex", "--version"], text=True).strip()
    with tempfile.TemporaryDirectory(prefix="codex-schema-") as tmp:
        command = ["codex", "app-server", "generate-json-schema", "--experimental", "--out", tmp]
        subprocess.run(command, check=True)
        code = generate_models(Path(tmp, SCHEMA_FILENAME))

    # Literals and scalars in a module of their own: they can be imported without the models.
    header, code = code.split("\n", 1)
    header += f"\n#   codex:     {version} (codex --version)\n"
    split = split_scalar_type_aliases(
        header + code,
        types_module="codexed.models.v2_types",
        header=f'{header}\n"""Scalar and literal types of the Codex app-server protocol."""',
    )
    (MODELS_DIR / "v2_protocol.py").write_text(split.models_source)
    (MODELS_DIR / "v2_types.py").write_text(split.types_source)
    print(f"Generated the models of {version}")


if __name__ == "__main__":
    main()
