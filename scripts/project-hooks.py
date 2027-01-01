#!/usr/bin/env python3
"""Manage opt-in project hooks for the existing Agent Continuity journal."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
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
                and state.get("format", "json") in ("json", "toml")
                and (host == "codex" or state.get("format", "json") == "json")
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


def parse_toml(text: str, path: Path) -> dict:
    try:
        import tomllib
    except ImportError as error:
        raise ValueError(f"Python 3.11+ is required to inspect Codex TOML at {path}") from error
    try:
        return tomllib.loads(text)
    except ValueError as error:
        raise ValueError(f"invalid TOML at {path}: {error}") from error


def select_registry(project: Path, host: str, state: dict) -> tuple[tuple[Path, ...], str]:
    paths = config_paths(project, host)
    if any(path.is_symlink() or not path.parent.resolve().is_relative_to(project) or (path.exists() and not path.is_file()) for path in paths):
        raise ValueError("configuration paths must be regular files inside the project and cannot be symlinks")
    inline = host == "codex" and paths[1].is_file() and "hooks" in parse_toml(paths[1].read_text(encoding="utf-8"), paths[1])
    if inline and paths[0].exists():
        raise ValueError(f"competing hook registries: {paths[0]} and {paths[1]}")
    format = "toml" if inline else "json"
    if state and state.get("format", "json") != format:
        raise ValueError("managed registration format changed; preserve and reconcile it before proceeding")
    return ((paths[1], paths[0]) if inline else paths), format


def inline_markers(event: str) -> tuple[str, str]:
    return f"\n# BEGIN Agent Continuity managed {event}\n", f"# END Agent Continuity managed {event}\n"


def inline_block(event: str, group: dict) -> str:
    start, end = inline_markers(event)
    command = json.dumps(group["hooks"][0]["command"], ensure_ascii=False)
    return start + f"[[hooks.{event}]]\n[[hooks.{event}.hooks]]\ntype = \"command\"\ncommand = {command}\n" + end


def inline_edit(path: Path, original: str, settings: dict, old: dict | None, new: dict | None, repair: bool) -> str:
    expected = updated(settings, old, new, repair)
    candidate = original
    for event in EVENTS:
        start, end = inline_markers(event)
        marker_present = start.strip() in original or end.strip() in original
        existing = inline_block(event, old) if old is not None else None
        if marker_present:
            if existing is None or original.count(existing) != 1 or original.count(start.strip()) != 1 or original.count(end.strip()) != 1:
                raise ValueError(f"edited or unproven managed inline {event} hook in {path}")
            candidate = candidate.replace(existing, inline_block(event, new) if new is not None else "", 1)
        elif old is not None and (groups(settings, event).count(old) or not repair):
            raise ValueError(f"missing exact managed inline {event} block in {path}; reconcile before changing")
        elif new is not None:
            candidate += inline_block(event, new)
    expected_hooks = expected.get("hooks", {})
    parsed = parse_toml(candidate, path)
    # Empty inline hook tables may disappear after removing the last managed block.
    if not expected_hooks and not parsed.get("hooks", {}):
        expected = {key: value for key, value in expected.items() if key != "hooks"}
        parsed = {key: value for key, value in parsed.items() if key != "hooks"}
    if parsed != expected:
        raise ValueError(f"cannot edit inline hooks losslessly in {path}; preserve the file")
    return candidate


def atomic_text(path: Path, expected: str, value: str) -> None:
    if expected == value:
        return
    if path.is_symlink() or path.read_bytes().decode("utf-8") != expected:
        raise ValueError(f"configuration changed while planning: {path}")
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(value)
    try:
        os.chmod(temporary, path.stat().st_mode & 0o777)
        if path.is_symlink() or path.read_bytes().decode("utf-8") != expected:
            raise ValueError(f"configuration changed while preparing: {path}")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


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


def receipt_git_status(project: Path, marker: Path, repair: bool = False) -> str:
    """Maintain only this machine-local receipt's repository-local exclusion."""
    if shutil.which("git") is None:
        if any((parent / ".git").exists() for parent in (project, *project.parents)):
            raise ValueError("Git is required to verify the project receipt's local exclusion")
        return "not-git"

    def git(*arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(project), *arguments], capture_output=True,
                              env={**os.environ, "LC_ALL": "C"})

    def checked(result: subprocess.CompletedProcess) -> bytes:
        if result.returncode:
            raise ValueError(result.stderr.decode("utf-8", errors="replace").strip() or "Git receipt check failed")
        return result.stdout

    top = git("rev-parse", "--show-toplevel")
    if top.returncode and b"not a git repository" in top.stderr:
        return "not-git"
    relative = marker.relative_to(Path(os.fsdecode(checked(top).rstrip(b"\n")))).as_posix()
    local = marker.relative_to(project).as_posix()
    tracked = git("--literal-pathspecs", "ls-files", "-z", "--", local)
    if checked(tracked):
        return "tracked"

    def ignored() -> bool:
        result = git("check-ignore", "-q", "--", local)
        if result.returncode not in (0, 1):
            checked(result)
        return result.returncode == 0

    if ignored():
        return "excluded"
    if not repair:
        return "missing"

    # Anchor against the Git worktree root (the project may be a subdirectory).
    # Escape literal path characters so a project name cannot create a glob.
    if any(character in relative for character in ("\n", "\r")):
        raise ValueError("Cannot safely exclude the receipt: its path contains a newline")
    pattern = "/" + "".join("\\" + character if character in "\\*?[] " else character for character in relative)
    exclude = Path(os.fsdecode(checked(git("rev-parse", "--path-format=absolute", "--git-path", "info/exclude")).rstrip(b"\n")))
    if exclude.is_symlink() or exclude.parent.is_symlink() or (exclude.exists() and not exclude.is_file()):
        raise ValueError(f"Cannot safely update Git's local exclusion file: {exclude}")
    exclude.parent.mkdir(parents=True, exist_ok=True)
    before = exclude.read_bytes() if exclude.exists() else b""
    rule = os.fsencode(pattern)
    if rule not in before.splitlines():
        # Use Git's conventional exclusive lock and preserve existing bytes/mode.
        lock = exclude.with_name(exclude.name + ".lock")
        handle = lock.open("xb")
        try:
            with handle:
                handle.write(before + (b"\n" if before and not before.endswith(b"\n") else b"") + rule + b"\n")
            if exclude.exists():
                os.chmod(lock, exclude.stat().st_mode & 0o777)
            if exclude.is_symlink() or (exclude.read_bytes() if exclude.exists() else b"") != before:
                raise ValueError(f"Git local exclusions changed while planning: {exclude}; retry registration")
            os.replace(lock, exclude)
        except (OSError, ValueError):
            lock.unlink(missing_ok=True)
            raise
    if not ignored():
        raise ValueError(f"Receipt exclusion is overridden for {relative}; reconcile the conflicting Git ignore rule and retry")
    return "excluded"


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
    marker = project / ".agent-continuity" / f"project-hooks-{args.host}.json"
    if marker.is_symlink() or not marker.parent.resolve().is_relative_to(project):
        raise ValueError("settings and registration paths must remain inside the project and cannot be symlinks")
    state = read_object(marker)
    if state and not valid_state(state, args.host, project):
        raise ValueError(f"unrecognized managed state: {marker}")
    paths, format = select_registry(project, args.host, state)
    raw = paths[0].read_bytes().decode("utf-8") if format == "toml" else ""
    settings = parse_toml(raw, paths[0]) if format == "toml" else read_object(paths[0])
    old = state.get("entry")

    def write_settings(new: dict | None, repair: bool) -> str | None:
        if format == "toml":
            candidate = inline_edit(paths[0], raw, settings, old, new, repair)
            atomic_text(paths[0], raw, candidate)
            return candidate
        atomic_write(paths[0], updated(settings, old, new, repair))
        return None
    if args.action == "inspect":
        if format == "toml":
            inline_edit(paths[0], raw, settings, old, old, True)
        count = {event: groups(settings, event).count(old) if old else 0 for event in EVENTS}
        return {"host": args.host, "settings": str(paths[0]), "registered": bool(state), "receipt_git_status": receipt_git_status(project, marker), "entries": count, "disabled_in_settings": settings.get("disableAllHooks") is True, "trust": "Host trust and policy must be checked in the host."}
    validate_other_sources(paths)
    if args.action != "install" and not state:
        raise ValueError("no managed registration found")
    if args.action == "remove":
        candidate = write_settings(None, False)
        try:
            marker.unlink()
        except OSError:
            if candidate is not None:
                atomic_text(paths[0], candidate, raw)
            else:
                atomic_write(paths[0], settings)
            raise
        return {"status": "removed", "host": args.host, "trust": "Host may require remaining hooks to be reviewed again."}
    root = args.root if args.root is not None else state.get("root")
    if (not isinstance(root, str) or not root or Path(root).is_absolute()
            or not safe_directory(project, project / root)):
        raise ValueError("--root must be a relative journal path within the project with no symlinks")
    if args.action == "install" and state:
        if args.root != state.get("root") or old != entry(args.host, project, args.root):
            raise ValueError("existing registration differs; use upgrade or repair")
        if format == "toml":
            inline_edit(paths[0], raw, settings, old, old, False)
        else:
            updated(settings, old, old, False)
        git_status = receipt_git_status(project, marker, repair=True)
        return {"status": "already-installed", "host": args.host, "settings": str(paths[0]), "receipt_git_status": git_status}
    if not BRIDGE.is_file():
        raise ValueError(f"missing lifecycle bridge: {BRIDGE}")
    new = entry(args.host, project, root)
    # Validate the registration before changing any Git metadata. The exact
    # local exclusion is safe to retain if a later receipt write needs retry.
    repair = args.action == "repair"
    if format == "toml":
        inline_edit(paths[0], raw, settings, old, new, repair)
    else:
        updated(settings, old, new, repair)
    git_status = receipt_git_status(project, marker, repair=True)
    candidate = write_settings(new, repair)
    try:
        atomic_write(marker, {"schema": 1, "host": args.host, "root": root, "entry": new, **({"format": "toml"} if format == "toml" else {})})
    except OSError:
        if candidate is not None:
            atomic_text(paths[0], candidate, raw)
        else:
            atomic_write(paths[0], settings)
        raise
    return {"status": {"install": "installed", "repair": "repaired", "upgrade": "upgraded"}[args.action], "host": args.host, "settings": str(paths[0]), "receipt_git_status": git_status, "trust": "Review and trust hooks in the host; policy may disable them."}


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
