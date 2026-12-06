"""Multi-node replica resolution and owner-based task deduplication."""
from __future__ import annotations

import os
from pathlib import Path

from checkin_core.dispatch import convention_node_for_site

NODE_REPLICAS_ENV = "DAILY_CHECKIN_NODE_REPLICAS"


def node_replicas() -> dict[str, Path]:
    raw = os.environ.get(NODE_REPLICAS_ENV, "")
    out: dict[str, Path] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part or "=" not in part:
            continue
        node, _, path = part.partition("=")
        node = node.strip()
        path = path.strip()
        if node and path:
            out[node] = Path(path)
    return out


def _dedupe_tasks_by_owner(
    rows: list[dict], pinned: dict[str, str],
) -> list[dict]:
    """Collapse multi-node task rows so each site name appears exactly once."""
    node_names_by_site: dict[str, set[str]] = {}
    for task in rows:
        name = str(task.get("name") or "")
        node = str(task.get("node") or "")
        if name and node:
            node_names_by_site.setdefault(name, set()).add(node)

    def _prefers(new: dict, cur: dict, new_is_owner: bool, cur_is_owner: bool) -> bool:
        na = str(new.get("updated_at") or "")
        ua = str(cur.get("updated_at") or "")
        if na and ua:
            if na > ua:
                return True
            if na < ua:
                return False
            return new_is_owner and not cur_is_owner
        return not (cur_is_owner and not new_is_owner)

    chosen: dict[str, dict] = {}
    owner_seen: set[str] = set()
    for task in rows:
        name = str(task.get("name") or "")
        if not name:
            continue
        owner = pinned.get(name) or convention_node_for_site(name)
        is_owner = bool(owner) and str(task.get("node")) == owner
        current = chosen.get(name)
        if current is None:
            chosen[name] = task
            if is_owner:
                owner_seen.add(name)
            continue
        if _prefers(task, current, is_owner, name in owner_seen):
            chosen[name] = task
        if is_owner:
            owner_seen.add(name)

    tagged: list[dict] = []
    for name, task in chosen.items():
        competing = node_names_by_site.get(name) or set()
        if len(competing) > 1:
            task = dict(task)
            task["cross_node_conflict"] = True
            task["competing_nodes"] = sorted(competing)
        tagged.append(task)

    return tagged
