"""Backups: list them and make one.

Backups belong to Home Assistant's backup integration. This module asks it
what the Backups page asks, over the `backup/*` WebSocket commands and as
the caller (see `ha_client`): which backups there are, and to make one.

Restoring and deleting backups and changing the backup settings are left
to the user, on the Backups page.
"""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.core import HomeAssistant

from .ha_client import connect as _connect

# Longest a request waits for a backup to finish, and how often it looks
MAX_WAIT = 300
_POLL = 2


def _backup(backup: dict) -> dict:
    """A backup as it is listed: where it is stored instead of the per-agent
    details, and its size once."""
    stored = backup.get("agents") or {}
    return {
        "backup_id": backup["backup_id"],
        "name": backup.get("name"),
        "date": backup.get("date"),
        "size": max((agent.get("size") or 0 for agent in stored.values()), default=0),
        "agent_ids": sorted(stored),
        "protected": any(agent.get("protected") for agent in stored.values()),
        "homeassistant_included": backup.get("homeassistant_included"),
        "homeassistant_version": backup.get("homeassistant_version"),
        "database_included": backup.get("database_included"),
        "addons": [addon.get("slug") for addon in backup.get("addons") or []],
        "folders": backup.get("folders") or [],
        "automatic": bool(backup.get("with_automatic_settings")),
        "failed_agent_ids": backup.get("failed_agent_ids") or [],
    }


def _overview(info: dict, agents: list[dict]) -> dict:
    return {
        # "idle", or what the backup manager is doing: "create_backup", ...
        "state": info.get("state"),
        "last_action_event": info.get("last_action_event"),
        "last_completed_automatic_backup": info.get("last_completed_automatic_backup"),
        "next_automatic_backup": info.get("next_automatic_backup"),
        "agents": agents,
        "agent_errors": info.get("agent_errors") or {},
        "backups": sorted(
            (_backup(backup) for backup in info.get("backups") or []),
            key=lambda backup: backup["date"] or "",
            reverse=True,
        ),
    }


async def list_backups(hass: HomeAssistant, token: str | None) -> dict:
    """The backups, newest first, with the places backups can be stored
    (`agents`) and what the backup manager is doing."""
    async with _connect(hass, token, ValueError) as send:
        return _overview(
            await send("backup/info"), (await send("backup/agents/info"))["agents"]
        )


async def create_backup(hass: HomeAssistant, token: str | None, config: Any) -> dict:
    """Start a backup; with `wait_seconds` wait that long for it to finish.

    `automatic` makes the backup of the backup settings: its locations, what
    it holds and its encryption. Otherwise the backup holds Home Assistant's
    configuration, with the database unless `include_database` is false, is
    not encrypted, and goes to `agent_ids`, by default the local storage.
    """
    config = config or {}
    allowed = ("name", "agent_ids", "include_database", "automatic", "wait_seconds")
    if not isinstance(config, dict) or set(config) - set(allowed):
        raise ValueError(f"a backup takes {list(allowed)}")
    automatic = config.get("automatic", False)
    include_database = config.get("include_database", True)
    if not isinstance(automatic, bool) or not isinstance(include_database, bool):
        raise ValueError("'automatic' and 'include_database' are true or false")
    if automatic and set(config) & {"name", "agent_ids", "include_database"}:
        raise ValueError("an automatic backup takes all its settings from the backup settings")
    try:
        wait = max(0.0, min(float(config.get("wait_seconds") or 0), MAX_WAIT))
    except (TypeError, ValueError):
        raise ValueError("'wait_seconds' must be a number") from None

    async with _connect(hass, token, ValueError) as send:
        before = {backup["backup_id"] for backup in (await send("backup/info"))["backups"]}
        if automatic:
            job = await send("backup/generate_with_automatic_settings")
        else:
            agents = [agent["agent_id"] for agent in (await send("backup/agents/info"))["agents"]]
            agent_ids = config.get("agent_ids") or [a for a in agents if a.endswith(".local")]
            if not isinstance(agent_ids, list) or not agent_ids or set(agent_ids) - set(agents):
                raise ValueError(f"'agent_ids' must be one or more of {agents}")
            name = config.get("name")
            job = await send(
                "backup/generate",
                agent_ids=agent_ids,
                include_database=include_database,
                **({"name": name} if name else {}),
            )
        result = {"status": "started", "backup_job_id": job["backup_job_id"]}
        waited = 0.0
        while waited < wait:
            await asyncio.sleep(_POLL)
            waited += _POLL
            info = await send("backup/info")
            if info.get("state") != "idle":
                continue
            # The manager is done: it either made the backup or gave up
            made = [_backup(b) for b in info["backups"] if b["backup_id"] not in before]
            event = info.get("last_action_event") or {}
            if made:  # where it could not be stored is in its `failed_agent_ids`
                return {**result, "status": "completed", "backup": made[0]}
            return {**result, "status": "failed", "reason": event.get("reason")}
    return result
