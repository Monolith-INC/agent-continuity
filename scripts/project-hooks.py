#!/usr/bin/env python3
"""Manage opt-in project hooks for the existing Agent Continuity journal."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import tempfile
from pathlib import Path

EVENTS = ("SessionStart", "Stop")
SOURCE = Path(__file__).resolve().parents[1]
BRIDGE = SOURCE / "skills/session-continue/scripts/lifecycle.py"
CONFLICTS = ("lifecycle.py", "codex-continuity.py")
sys.path.insert(0, str(SOURCE / "skills/session-continue/scripts"))
from session_store import safe_directory


def read_object(path: Path) -> dict:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value


def groups(settings: dict, event: str) -> list:
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict) or not isinstance(hooks.get(event, []), list):
        raise ValueError(f"invalid hooks.{event}")
    return hooks.get(event, [])


def entry(host: str, project: Path, root: str) -> dict:
    command = shlex.join(["python3", str(BRIDGE), "--project", str(project), "--root", root, "--host", host])
    return {"hooks": [{"type": "command", "command": command}]}


def valid_state(state: dict, host: str, project: Path) -> bool:
    try:
        command = state["entry"]["hooks"][0]["command"]
        parts = shlex.split(command)
        root = state["root"]
        return (state.get("schema") == 1 and state.get("host") == host
                and state["entry"] == {"hooks": [{"type": "command", "command": command}]}
                and len(parts) == 8 and parts[0] == "python3"
                and Path(parts[1]).as_posix().endswith("/skills/session-continue/scripts/lifecycle.py")
                and parts[2:] == ["--project", str(project), "--root", root, "--host", host])
    except (KeyError, IndexError, TypeError, ValueError):
        return False


def unmanaged_conflict(value: object) -> bool:
    text = json.dumps(value).lower()
    return any(token in text for token in CONFLICTS)


def config_paths(project: Path, host: str) -> tuple[Path, ...]:
    if host == "codex":
        return (project / ".codex/hooks.json", project / ".codex/config.toml")
    return (project / ".claude/settings.local.json", project / ".claude/settings.json")


def validate_other_sources(paths: tuple[Path, ...]) -> None:
    for path in paths[1:]:
        if path.is_file() and any(token in path.read_text(encoding="utf-8").lower() for token in CONFLICTS):
            raise ValueError(f"potential existing continuity hook in {path}; resolve it before proceeding")


def atomic_write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    if path.exists():
        os.chmod(temporary, path.stat().st_mode & 0o777)
    os.replace(temporary, path)


def updated(settings: dict, old: dict | None, new: dict | None, repair: bool) -> dict:
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("invalid hooks object")
    output = dict(hooks)
    for event in EVENTS:
        entries = groups(settings, event)
        count = entries.count(old) if old is not None else 0
        if count > 1 or (old is not None and count == 0 and not repair):
            raise ValueError(f"managed {event} hook is missing or duplicated; inspect before changing")
        remaining = [item for item in entries if old is None or item != old]
        if any(unmanaged_conflict(item) for item in remaining):
            raise ValueError(f"conflicting {event} continuity hook; resolve it before proceeding")
        replacement = ([new if item == old else item for item in entries if new is not None or item != old]
                       if count else remaining + ([new] if new is not None else []))
        if replacement:
            output[event] = replacement
        elif event in output:
            del output[event]
    return {**settings, "hooks": output} if output or "hooks" in settings else settings


def execute(args: argparse.Namespace) -> dict:
    project = Path(args.project).expanduser().resolve()
    if not project.is_dir():
        raise ValueError(f"project is not a directory: {project}")
    paths = config_paths(project, args.host)
    marker = project / ".agent-continuity" / f"project-hooks-{args.host}.json"
    if any(path.is_symlink() or not path.parent.resolve().is_relative_to(project) for path in (paths[0], marker)):
        raise ValueError("settings and registration paths must remain inside the project and cannot be symlinks")
    settings = read_object(paths[0])
    state = read_object(marker)
    if state and not valid_state(state, args.host, project):
        raise ValueError(f"unrecognized managed state: {marker}")
    old = state.get("entry")
    if args.action == "inspect":
        count = {event: groups(settings, event).count(old) if old else 0 for event in EVENTS}
        return {"host": args.host, "settings": str(paths[0]), "registered": bool(state), "entries": count, "disabled_in_settings": settings.get("disableAllHooks") is True, "trust": "Host trust and policy must be checked in the host."}
    validate_other_sources(paths)
    if args.action != "install" and not state:
        raise ValueError("no managed registration found")
    if args.action == "remove":
        result = updated(settings, old, None, False)
        atomic_write(paths[0], result)
        marker.unlink()
        return {"status": "removed", "host": args.host, "trust": "Host may require remaining hooks to be reviewed again."}
    root = args.root if args.root is not None else state.get("root")
    if (not isinstance(root, str) or not root or Path(root).is_absolute()
            or not safe_directory(project, project / root)):
        raise ValueError("--root must be a relative journal path within the project with no symlinks")
    if args.action == "install" and state:
        if args.root != state.get("root") or old != entry(args.host, project, args.root):
            raise ValueError("existing registration differs; use upgrade or repair")
        updated(settings, old, old, False)
        return {"status": "already-installed", "host": args.host, "settings": str(paths[0])}
    if not BRIDGE.is_file():
        raise ValueError(f"missing lifecycle bridge: {BRIDGE}")
    new = entry(args.host, project, root)
    result = updated(settings, old, new, args.action == "repair")
    atomic_write(paths[0], result)
    try:
        atomic_write(marker, {"schema": 1, "host": args.host, "root": root, "entry": new})
    except OSError:
        atomic_write(paths[0], settings)
        raise
    return {"status": {"install": "installed", "repair": "repaired", "upgrade": "upgraded"}[args.action], "host": args.host, "settings": str(paths[0]), "trust": "Review and trust hooks in the host; policy may disable them."}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "inspect", "repair", "upgrade", "remove"))
    parser.add_argument("--project", required=True)
    parser.add_argument("--host", choices=("codex", "claude"), required=True)
    parser.add_argument("--root", help="journal path relative to project (required for install)")
    try:
        print(json.dumps(execute(parser.parse_args())))
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
