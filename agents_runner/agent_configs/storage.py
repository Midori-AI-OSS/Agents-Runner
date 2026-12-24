import os
import tempfile

from collections.abc import Iterable
from typing import Any, cast

import tomli_w

from agents_runner.persistence import load_state
from agents_runner.persistence import strip_none_for_toml

from .model import AgentConfig


def _atomic_write_state_payload(state_path: str, payload: dict[str, Any]) -> None:
    path = str(state_path or "").strip()
    if not path:
        return
    base_dir = os.path.dirname(path) or os.getcwd()
    os.makedirs(base_dir, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix="state-", suffix=".toml", dir=base_dir)
    try:
        with os.fdopen(fd, "wb") as f:
            tomli_w.dump(strip_none_for_toml(payload), f)
        os.replace(tmp_path, path)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except Exception:
            pass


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


def resolve_agent_config(config_id: str, agent_configs: dict[str, AgentConfig]) -> AgentConfig | None:
    """Look up an AgentConfig by config_id.

    Returns ``None`` when ``config_id`` is empty or missing from ``agent_configs``.
    """

    target = str(config_id or "").strip()
    if not target:
        return None
    config = agent_configs.get(target)
    if not isinstance(config, AgentConfig):
        return None
    return config


def save_agent_config(state_path: str, config: AgentConfig) -> None:
    config_id = str(getattr(config, "config_id", "") or "").strip()
    if not config_id:
        return

    payload = load_state(state_path)
    raw_configs = payload.get("agent_configs")
    items: list[dict[str, Any]] = []
    if isinstance(raw_configs, list):
        raw_configs_items: list[object] = raw_configs  # pyright: ignore[reportUnknownVariableType]
        for item in raw_configs_items:
            item_dict = _as_dict(item)
            if item_dict is None:
                continue
            existing_id = str(item_dict.get("config_id") or "").strip()
            if not existing_id or existing_id == config_id:
                continue
            items.append(dict(item_dict))

    items.append(
        {
            "config_id": config_id,
            "agent_cli": str(getattr(config, "agent_cli", "") or "").strip(),
            "config_dir": str(getattr(config, "config_dir", "") or "").strip(),
            "cli_flags": str(getattr(config, "cli_flags", "") or "").strip(),
            "agent": str(getattr(config, "agent", "") or "").strip(),
            "model": str(getattr(config, "model", "") or "").strip(),
            "variant": str(getattr(config, "variant", "") or "").strip(),
        }
    )
    payload["agent_configs"] = items
    _atomic_write_state_payload(state_path, payload)


def delete_agent_config(state_path: str, config_id: str) -> None:
    target = str(config_id or "").strip()
    if not target:
        return

    payload = load_state(state_path)
    raw_configs = payload.get("agent_configs")
    if not isinstance(raw_configs, list) or not raw_configs:
        return

    keep: list[dict[str, Any]] = []
    raw_configs_items: list[object] = raw_configs  # pyright: ignore[reportUnknownVariableType]
    for item in raw_configs_items:
        item_dict = _as_dict(item)
        if item_dict is None:
            continue
        existing_id = str(item_dict.get("config_id") or "").strip()
        if existing_id and existing_id != target:
            keep.append(dict(item_dict))

    payload["agent_configs"] = keep
    _atomic_write_state_payload(state_path, payload)


def find_envs_referencing_config(state_path: str, config_id: str) -> list[str]:
    target = str(config_id or "").strip()
    if not target:
        return []

    path = str(state_path or "").strip()
    if not path:
        return []

    from agents_runner.environments.storage import load_environments

    data_dir = os.path.dirname(path) or os.getcwd()
    envs = load_environments(data_dir)
    referenced: list[str] = []
    seen: set[str] = set()

    for env in envs.values():
        env_id = str(getattr(env, "env_id", "") or "").strip()
        if not env_id or env_id in seen:
            continue

        selection = getattr(env, "agent_selection", None)
        agents: list[object] = selection.agents if selection is not None else []
        if any(str(getattr(agent, "config_id", "") or "").strip() == target for agent in agents):
            referenced.append(env_id)
            seen.add(env_id)

    return referenced


def count_envs_referencing_configs(state_path: str, config_ids: Iterable[str]) -> dict[str, int]:
    targets = {str(config_id or "").strip() for config_id in config_ids}
    targets.discard("")
    counts = dict.fromkeys(targets, 0)
    path = str(state_path or "").strip()
    if not targets or not path:
        return counts

    from agents_runner.environments.storage import load_environments

    data_dir = os.path.dirname(path) or os.getcwd()
    envs = load_environments(data_dir)
    seen: set[str] = set()

    for env in envs.values():
        env_id = str(getattr(env, "env_id", "") or "").strip()
        if not env_id or env_id in seen:
            continue
        seen.add(env_id)

        selection = getattr(env, "agent_selection", None)
        agents: list[object] = selection.agents if selection is not None else []
        referenced = {str(getattr(agent, "config_id", "") or "").strip() for agent in agents}
        for config_id in targets.intersection(referenced):
            counts[config_id] += 1

    return counts
