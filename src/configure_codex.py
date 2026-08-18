import json
import os
import re
from pathlib import Path


def toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def configure_from_env() -> None:
    api_key = os.getenv("OPENAI_API_KEY")
    base_url = os.getenv("OPENAI_BASE_URL")
    if not api_key and not base_url:
        return

    config_home = Path(os.getenv("CODEX_CONFIG_HOME", "/root/.codex"))
    config_home.mkdir(parents=True, exist_ok=True)

    if api_key:
        auth_file = config_home / "auth.json"
        auth_file.write_text(
            json.dumps({"OPENAI_API_KEY": api_key}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        auth_file.chmod(0o600)

    if base_url:
        # This is an internal Codex config key, not a user-facing API protocol.
        provider = os.getenv("CODEX_MODEL_PROVIDER", "openai_compatible")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", provider):
            raise ValueError("CODEX_MODEL_PROVIDER may only contain letters, numbers, _ and -")
        model = os.getenv("CODEX_MODEL", "gpt-5")
        effort = os.getenv("CODEX_REASONING_EFFORT", "medium")
        config = f"""\
model_provider = {toml_string(provider)}
model = {toml_string(model)}
model_reasoning_effort = {toml_string(effort)}
disable_response_storage = true
preferred_auth_method = "apikey"

[model_providers.{provider}]
name = {toml_string(provider)}
base_url = {toml_string(base_url)}
wire_api = "responses"
"""
        (config_home / "config.toml").write_text(config, encoding="utf-8")


if __name__ == "__main__":
    configure_from_env()
