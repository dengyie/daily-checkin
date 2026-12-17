"""Shared runtime state, facade attribute sync, and env reload helpers."""
from __future__ import annotations

import importlib
import os
import threading
import types
import weakref
from typing import Any

_MODULES: list[types.ModuleType] = []
_FACADES: weakref.WeakSet[types.ModuleType] = weakref.WeakSet()
_SYNC_GUARD = threading.local()
_LAST_SITES_YAML: str | None = None

SUBMODULE_NAMES: tuple[str, ...] = (
    "checkin_runner.config",
    "checkin_runner.models",
    "checkin_runner.predicates",
    "checkin_runner.accounts",
    "checkin_runner.builtin_catalog",
    "checkin_runner.cdp",
    "checkin_runner.confirm",
    "checkin_runner.catalog",
    "checkin_runner.cf_solver",
    "checkin_runner.balance",
    "checkin_runner.task_projection",
    "checkin_runner.dom_helpers",
    "checkin_runner.sso",
    "checkin_runner.adapters.oauth_newapi",
    "checkin_runner.adapters.relayfor_nexa",
    "checkin_runner.adapters.spin_and_web",
    "checkin_runner.adapters.slider_captcha",
    "checkin_runner.slider_station",
    "checkin_runner.adapters.direct_api",
    "checkin_runner.engine",
)


class _SyncedFacadeModule(types.ModuleType):
    """Module subclass propagating monkeypatches from a facade into submodules."""

    def __setattr__(self, name: str, value: Any) -> None:
        types.ModuleType.__setattr__(self, name, value)
        if getattr(_SYNC_GUARD, "active", False):
            return
        if name.startswith("__") and name.endswith("__"):
            return
        if name in {"_rt", "_runtime"}:
            return
        sync_symbol(name, value, exclude_facade=self)

    def __delattr__(self, name: str) -> None:
        types.ModuleType.__delattr__(self, name)
        if getattr(_SYNC_GUARD, "active", False):
            return
        if name.startswith("__") and name.endswith("__"):
            return
        _SYNC_GUARD.active = True
        try:
            for mod in list(_MODULES):
                if name in mod.__dict__:
                    delattr(mod, name)
        finally:
            _SYNC_GUARD.active = False


def register_module(mod: types.ModuleType) -> None:
    if mod not in _MODULES:
        _MODULES.append(mod)


def register_facade(mod: types.ModuleType) -> None:
    if not isinstance(mod, _SyncedFacadeModule):
        mod.__class__ = _SyncedFacadeModule
    _FACADES.add(mod)


def load_all_submodules() -> list[types.ModuleType]:
    for mod_name in SUBMODULE_NAMES:
        mod = importlib.import_module(mod_name)
        register_module(mod)
    return list(_MODULES)


def sync_symbol(
    name: str,
    value: Any,
    *,
    exclude_facade: types.ModuleType | None = None,
) -> None:
    """Propagate an attribute update to all registered submodules and active facades."""
    if getattr(_SYNC_GUARD, "active", False):
        return
    _SYNC_GUARD.active = True
    try:
        for mod in list(_MODULES):
            if name in mod.__dict__:
                setattr(mod, name, value)
        for facade in list(_FACADES):
            if facade is exclude_facade:
                continue
            if name in facade.__dict__:
                types.ModuleType.__setattr__(facade, name, value)
    finally:
        _SYNC_GUARD.active = False


def reload_env() -> None:
    """Refresh env-driven knobs/paths across submodules and sync changes."""
    global _LAST_SITES_YAML
    load_all_submodules()
    cfg = importlib.import_module("checkin_runner.config")
    tp = importlib.import_module("checkin_runner.task_projection")
    acc = importlib.import_module("checkin_runner.accounts")
    cat = importlib.import_module("checkin_runner.catalog")

    updates: dict[str, Any] = {}
    updates.update(cfg.reload_env_knobs())
    updates.update(tp.reload_task_projection_env())

    # Clear cached accounts doc if ACCOUNTS_FILE changed or during explicit reload
    updates["_ACCOUNTS_CACHE"] = None

    yaml_env = os.environ.get("DAILY_CHECKIN_SITES_YAML", "")
    if _LAST_SITES_YAML is None:
        _LAST_SITES_YAML = yaml_env
    elif yaml_env != _LAST_SITES_YAML:
        _LAST_SITES_YAML = yaml_env
        updates["SITE_ADAPTERS"] = cat.load_sites_from_yaml()

    for key, val in updates.items():
        sync_symbol(key, val)


def bind_all_exports(target_globals: dict[str, Any]) -> None:
    """Bind all public & runner-internal symbols from submodules onto a facade dict."""
    mods = load_all_submodules()
    for mod in mods:
        for name, val in mod.__dict__.items():
            if name.startswith("__") and name.endswith("__"):
                continue
            if name in ("annotations", "_rt", "_runtime"):
                continue
            target_globals[name] = val
