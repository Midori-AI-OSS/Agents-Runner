from __future__ import annotations

from typing import cast

from .model import AgentConfig
from agents_runner.persistence import load_state


def _as_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    d = cast(dict[object, object], value)
    return {str(k): v for k, v in d.items()}


def load_agent_configs(state_path: str) -> list[AgentConfig]:
    payload = load_state(state_path)
    raw = payload.get("agent_configs")
    if not isinstance(raw, list):
        return []

    configs: list[AgentConfig] = []
    raw_items: list[object] = raw  # pyright: ignore[reportUnknownVariableType]
    for item in raw_items:
        item_dict = _as_dict(item)
        if item_dict is None:
            continue
        config_id = str(item_dict.get("config_id") or "").strip()
        if not config_id:
            continue
        configs.append(
            AgentConfig(
                config_id=config_id,
                agent_cli=str(item_dict.get("agent_cli") or "").strip(),
                config_dir=str(item_dict.get("config_dir") or "").strip(),
                cli_flags=str(item_dict.get("cli_flags") or "").strip(),
                agent=str(item_dict.get("agent", "") or "").strip(),
                model=str(item_dict.get("model", "") or "").strip(),
                variant=str(item_dict.get("variant", "") or "").strip(),
            )
        )
    return configs
