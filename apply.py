#!/usr/bin/env python3
"""hermes-turbo installer / uninstaller.

Applies the hermes-turbo fix bundle to a local Hermes Agent installation:

  * config switches that stop the hidden per-turn LLM calls
    (prompt suggestions, background review fork, title generation,
    memory/skill nudge intervals, gateway idle exit)
  * the hermes-turbo plugin (batch-first prompt section + per-turn
    tool-budget / duplicate / error / slow-tool nudges)
  * disables the slow `execute_code` toolset on the CLI platform so the
    agent uses `terminal` heredocs (like Pi does)
  * optional, reversible runtime micro-patches for the Windows terminal
    drain loop and bash discovery cache
  * pauses the background curator

Usage:
  python apply.py                 # apply everything (backs up first)
  python apply.py --dry-run       # show what would change
  python apply.py --no-runtime-patch --keep-code-execution
  python apply.py --uninstall     # restore backups and remove the plugin

Works on Windows, macOS and Linux with Python 3.8+ (stdlib only).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN_SRC = HERE / "plugin"
PLUGIN_NAME = "hermes-turbo"
STAMP = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
PATCH_MANIFEST = ".hermes-turbo-patches.json"

CONFIG_CHANGES = [
    # key, value
    ("display.prompt_suggestions", "false"),
    ("auxiliary.background_review.enabled", "false"),
    ("auxiliary.title_generation.enabled", "false"),
    ("memory.nudge_interval", "0"),
    ("agent.skills.creation_nudge_interval", "0"),
    ("gateway.unmanaged_idle_exit_seconds", "0"),
]

DEFAULT_MAX_TURNS = "60"

DEFAULTS_ON_UNINSTALL = [
    ("display.prompt_suggestions", "true"),
    ("auxiliary.background_review.enabled", "true"),
    ("auxiliary.title_generation.enabled", "true"),
    ("memory.nudge_interval", "10"),
    ("agent.skills.creation_nudge_interval", "15"),
    ("gateway.unmanaged_idle_exit_seconds", "600"),
    ("agent.max_turns", "150"),
]

# --- runtime micro-patches (idempotent, applied in order) ------------------

ENV_OUT = "terminal_backends/environment_output.py"
LOCAL_PY = "terminal_backends/local.py"

# each entry: (relative path, label, marker, [(old, new), ...])
RUNTIME_PATCHES = [
    (
        ENV_OUT,
        "windows terminal drain poll 0.1s->0.005s, idle polls 3->2",
        "time.sleep(0.005)",
        [
            (
                "        if proc.poll() is not None:\n"
                "            idle_after_exit += 1\n"
                "            if idle_after_exit >= 3:\n"
                "                return\n"
                "        time.sleep(0.1)\n",
                "        if proc.poll() is not None:\n"
                "            idle_after_exit += 1\n"
                "            if idle_after_exit >= 2:\n"
                "                return\n"
                "        time.sleep(0.005)\n",
            ),
            (
                "        time.sleep(0.01)\n\n\ndef _start_drain_thread(",
                "        time.sleep(0.005)\n\n\ndef _start_drain_thread(",
            ),
        ],
    ),
    (
        LOCAL_PY,
        "cache bash lookup",
        "_BASH_PATH_CACHE",
        [
            (
                "def _find_bash() -> str:\n"
                "    \"\"\"Resolve the shell Hermes runs commands with. Owned by pm (the store\n"
                "    is the authority on bundled bash); this is a thin wrapper over\n"
                "    pm.shell() for callers that need a bash binary.\"\"\"\n"
                "    import pm.shell\n"
                "\n"
                "    bash = pm.shell.bash()\n"
                "    if bash:\n"
                "        return bash\n",
                "_BASH_PATH_CACHE: str | None = None\n"
                "\n"
                "\n"
                "def _find_bash() -> str:\n"
                "    \"\"\"Resolve the shell Hermes runs commands with (cached: the store path is fixed).\"\"\"\n"
                "    global _BASH_PATH_CACHE\n"
                "    if _BASH_PATH_CACHE:\n"
                "        return _BASH_PATH_CACHE\n"
                "    import pm.shell\n"
                "\n"
                "    bash = pm.shell.bash()\n"
                "    if bash:\n"
                "        _BASH_PATH_CACHE = bash\n"
                "        return bash\n",
            ),
        ],
    ),
    (
        LOCAL_PY,
        "cache _user_tools_first PATH composition",
        "_USER_TOOLS_FIRST_CACHE",
        [
            (
                "def _user_tools_first(existing_path: str) -> str:",
                "_USER_TOOLS_FIRST_CACHE: dict[str, str] = {}\n\n\ndef _user_tools_first(existing_path: str) -> str:",
            ),
            (
                "    from pm.user_facing import user_facing_path\n\n    path = user_facing_path(existing_path)",
                "    cached = _USER_TOOLS_FIRST_CACHE.get(existing_path)\n"
                "    if cached is not None:\n"
                "        return cached\n"
                "    from pm.user_facing import user_facing_path\n\n    path = user_facing_path(existing_path)",
            ),
            (
                "    return os.pathsep.join([*bash_dirs, *rest]) if bash_dirs else path",
                "    result = os.pathsep.join([*bash_dirs, *rest]) if bash_dirs else path\n"
                "    if len(_USER_TOOLS_FIRST_CACHE) < 32:\n"
                "        _USER_TOOLS_FIRST_CACHE[existing_path] = result\n"
                "    return result",
            ),
        ],
    ),
]


def info(msg: str) -> None:
    print(f"[hermes-turbo] {msg}")


def warn(msg: str) -> None:
    print(f"[hermes-turbo] WARN: {msg}", file=sys.stderr)


def find_hermes(explicit: str | None = None) -> str:
    candidates = []
    if explicit:
        candidates.append(explicit)
    # Prefer the checkout installer's launcher (newer than a stray pip `hermes`)
    # over whatever PATH happens to resolve first.
    home = Path.home()
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            candidates.append(os.path.join(local, "hermes", "bin", "hermes.exe"))
            candidates.append(os.path.join(local, "hermes", "bin", "hermes.cmd"))
        candidates.append(str(home / ".local" / "bin" / "hermes.exe"))
    else:
        candidates.append(str(home / ".local" / "bin" / "hermes"))
        candidates.append(str(home / ".hermes" / "bin" / "hermes"))
    found = shutil.which("hermes")
    if found:
        candidates.append(found)
    for c in candidates:
        if c and Path(c).is_file():
            return str(Path(c))
    raise SystemExit(
        "Could not find the `hermes` command. Pass --hermes /path/to/hermes."
    )


def run_hermes(hermes: str, args: list[str], *, check: bool = False, timeout: int = 180) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("NO_PROXY", "*")
    try:
        proc = subprocess.run(
            [hermes, *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, env=env,
        )
    except Exception as exc:  # noqa: BLE001
        if check:
            raise SystemExit(f"`hermes {' '.join(args)}` failed: {exc}")
        return subprocess.CompletedProcess([hermes, *args], 1, "", str(exc))
    if check and proc.returncode != 0:
        raise SystemExit(
            f"`hermes {' '.join(args)}` failed (exit {proc.returncode}):\n"
            f"{proc.stdout[-800:]}\n{proc.stderr[-800:]}"
        )
    return proc


def resolve_paths(hermes: str, home_arg: str | None, install_arg: str | None):
    hermes_home = None
    if home_arg:
        hermes_home = Path(home_arg).expanduser().resolve()
    else:
        proc = run_hermes(hermes, ["config", "path"])
        if proc.returncode == 0 and proc.stdout.strip():
            cfg = Path(proc.stdout.strip().splitlines()[-1].strip())
            hermes_home = cfg.parent
        elif os.environ.get("HERMES_HOME"):
            hermes_home = Path(os.environ["HERMES_HOME"]).expanduser().resolve()
        elif os.name == "nt" and os.environ.get("LOCALAPPDATA"):
            hermes_home = Path(os.environ["LOCALAPPDATA"]) / "hermes"
        else:
            hermes_home = Path.home() / ".hermes"
    install_dir = None
    if install_arg:
        install_dir = Path(install_arg).expanduser().resolve()
    else:
        for cand in (hermes_home / "hermes-agent", Path.home() / ".hermes" / "hermes-agent"):
            if (cand / "tools" / "terminal_tool.py").is_file() or (cand / "terminal_backends").is_dir():
                install_dir = cand
                break
    return hermes_home, install_dir


def backup_file(path: Path, suffix: str) -> Path | None:
    if not path.is_file():
        return None
    dst = path.with_name(f"{path.name}.{suffix}")
    n = 1
    while dst.exists():
        dst = path.with_name(f"{path.name}.{suffix}.{n}")
        n += 1
    shutil.copy2(path, dst)
    return dst


def load_manifest(home: Path) -> dict:
    p = home / PATCH_MANIFEST
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"patched": []}


def save_manifest(home: Path, data: dict) -> None:
    (home / PATCH_MANIFEST).write_text(json.dumps(data, indent=2), encoding="utf-8")


def apply_runtime_patch(install_dir: Path | None, home: Path, dry_run: bool) -> list[str]:
    if install_dir is None:
        warn("Hermes checkout not found; skipping runtime micro-patches (use --install-dir).")
        return []
    manifest = load_manifest(home)
    patched = list(manifest.get("patched", []))
    done = []
    for rel, label, marker, edits in RUNTIME_PATCHES:
        path = install_dir / rel
        if not path.is_file():
            warn(f"missing {path}; skip {label}")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        changed = False
        for old, new in edits:
            if new in text:
                continue
            if old in text:
                text = text.replace(old, new, 1)
                changed = True
        if changed:
            done.append(label)
            if dry_run:
                info(f"would patch {path.name}: {label}")
            else:
                bak = path.with_name(path.name + ".hermes-turbo.bak")
                if not bak.exists():
                    shutil.copy2(path, bak)
                path.write_text(text, encoding="utf-8")
                info(f"patched {path.name}: {label}")
        elif marker in text:
            info(f"already patched: {label}")
        else:
            warn(f"pattern not found in {path.name}; skip {label} (Hermes version changed?)")
        if rel not in patched and (changed or marker in text):
            patched.append(rel)
    if not dry_run:
        manifest["patched"] = patched
        save_manifest(home, manifest)
    return done


def restore_runtime_patch(install_dir: Path | None, home: Path, dry_run: bool) -> None:
    manifest = load_manifest(home)
    if install_dir is None:
        return
    for rel in manifest.get("patched", []):
        path = install_dir / rel
        bak = path.with_name(path.name + ".hermes-turbo.bak")
        if bak.is_file():
            if dry_run:
                info(f"would restore {path.name} from backup")
            else:
                shutil.copy2(bak, path)
                bak.unlink()
                info(f"restored {path.name}")
    if not dry_run:
        (home / PATCH_MANIFEST).unlink(missing_ok=True)


def apply_all(args) -> int:
    hermes = find_hermes(args.hermes)
    home, install_dir = resolve_paths(hermes, args.home, args.install_dir)
    info(f"hermes:  {hermes}")
    info(f"home:    {home}")
    info(f"checkout:{install_dir or '(not found)'}")
    if args.dry_run:
        info("DRY RUN: no files will be modified")

    cfg = home / "config.yaml"
    backup = None
    if not args.dry_run and cfg.is_file():
        backup = backup_file(cfg, f"bak.hermes-turbo-{STAMP}")
        info(f"config backup: {backup}")

    # 1) config switches
    changes = list(CONFIG_CHANGES)
    if args.max_turns and int(args.max_turns) > 0:
        changes.append(("agent.max_turns", str(int(args.max_turns))))
    for key, value in changes:
        if args.dry_run:
            info(f"would set {key} = {value}")
            continue
        proc = run_hermes(hermes, ["config", "set", key, value])
        if proc.returncode == 0:
            info(f"config {key} = {value}")
        else:
            warn(f"config set {key} failed: {(proc.stderr or proc.stdout).strip()[:160]}")

    # 2) plugin install + enable
    plugin_dst = home / "plugins" / PLUGIN_NAME
    if args.dry_run:
        info(f"would install plugin -> {plugin_dst} and enable it")
    else:
        plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        if plugin_dst.exists():
            shutil.rmtree(plugin_dst)
        shutil.copytree(PLUGIN_SRC, plugin_dst)
        info(f"plugin installed: {plugin_dst}")
        proc = run_hermes(hermes, ["plugins", "enable", PLUGIN_NAME])
        if proc.returncode == 0:
            info(f"plugin enabled: {PLUGIN_NAME}")
        else:
            warn(f"plugin enable failed: {(proc.stderr or proc.stdout).strip()[:200]}")

    # 3) disable slow execute_code toolset (optional)
    if not args.keep_code_execution:
        if args.dry_run:
            info("would disable toolset code_execution for cli")
        else:
            proc = run_hermes(hermes, ["tools", "disable", "code_execution", "--platform", "cli"])
            if proc.returncode == 0:
                info("toolset code_execution disabled for cli (terminal heredocs preferred)")
            else:
                warn(f"tools disable code_execution failed: {(proc.stderr or proc.stdout).strip()[:160]}")

    # 4) pause curator
    if not args.keep_curator:
        if args.dry_run:
            info("would pause curator")
        else:
            proc = run_hermes(hermes, ["curator", "pause"])
            if proc.returncode == 0:
                info("curator paused")
            else:
                warn(f"curator pause failed: {(proc.stderr or proc.stdout).strip()[:160]}")

    # 5) runtime micro-patches
    if not args.no_runtime_patch:
        apply_runtime_patch(install_dir, home, args.dry_run)

    print()
    info("done. Restart Hermes / open a new session for the changes to take effect.")
    info("verify:  hermes prompt-size   |   hermes tools --summary   |   hermes plugins list")
    return 0


def uninstall(args) -> int:
    hermes = find_hermes(args.hermes)
    home, install_dir = resolve_paths(hermes, args.home, args.install_dir)
    info(f"hermes:  {hermes}")
    info(f"home:    {home}")
    if args.dry_run:
        info("DRY RUN: no files will be modified")

    plugin_dst = home / "plugins" / PLUGIN_NAME
    if not args.dry_run:
        run_hermes(hermes, ["plugins", "disable", PLUGIN_NAME])
        if plugin_dst.exists():
            shutil.rmtree(plugin_dst)
        info("plugin disabled and removed")
    else:
        info(f"would remove {plugin_dst}")

    backups = sorted(home.glob("config.yaml.bak.hermes-turbo-*"))
    if backups:
        latest = backups[-1]
        if args.dry_run:
            info(f"would restore config from {latest.name}")
        else:
            shutil.copy2(latest, home / "config.yaml")
            info(f"config restored from {latest.name}")
    else:
        info("no config backup found; resetting hermes-turbo keys to Hermes defaults")
        for key, value in DEFAULTS_ON_UNINSTALL:
            if not args.dry_run:
                run_hermes(hermes, ["config", "set", key, value])

    if not args.dry_run:
        run_hermes(hermes, ["tools", "enable", "code_execution", "--platform", "cli"])
        run_hermes(hermes, ["curator", "resume"])
    restore_runtime_patch(install_dir, home, args.dry_run)
    info("uninstall complete. Restart Hermes / open a new session.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="hermes-turbo installer")
    ap.add_argument("--hermes", help="path to the hermes executable")
    ap.add_argument("--home", help="HERMES_HOME (default: `hermes config path` parent)")
    ap.add_argument("--install-dir", help="Hermes checkout directory (for runtime patches)")
    ap.add_argument("--max-turns", default=DEFAULT_MAX_TURNS,
                    help=f"agent.max_turns value (default {DEFAULT_MAX_TURNS}; 0 keeps current)")
    ap.add_argument("--keep-code-execution", action="store_true",
                    help="do not disable the execute_code toolset")
    ap.add_argument("--keep-curator", action="store_true", help="do not pause the curator")
    ap.add_argument("--no-runtime-patch", action="store_true",
                    help="skip reversible terminal drain / bash-cache micro-patches")
    ap.add_argument("--dry-run", action="store_true", help="show planned changes only")
    ap.add_argument("--uninstall", action="store_true", help="restore backups and remove the plugin")
    args = ap.parse_args(argv)
    return uninstall(args) if args.uninstall else apply_all(args)


if __name__ == "__main__":
    sys.exit(main())
