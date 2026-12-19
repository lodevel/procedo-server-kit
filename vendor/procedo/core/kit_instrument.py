"""``procedo-kit instrument``: the AI talks to a real instrument only after the user's checkpoint.

``checkpoint`` records the case the user approved for one address (OpenCode asks the user
before running it: the app folder's ``opencode.json``); ``query``, ``send`` and ``run`` talk to
that address only with a checkpoint of this OpenCode session, ``end`` clears it; with the lock
off (``instrument_guard.LOCK``) they need none. Each command is logged as a read or a setting.
``guard`` adds the instrument guard (``instrument_guard``) to a Python environment, so a script
opening the instrument itself meets the same rule; ``env`` makes a driver's own environment with it.
Neither ever writes into the environment the kit runs in.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

from procedo.core import atomic_write, instrument_guard, project_local_state

#: Queries that change the instrument although they end in ``?``.
_NOT_READS = frozenset({"*TST?", "*CAL?"})
_GUARD_MODULE = "procedo_instrument_guard"


def _log(kind: str, address: str, text: str = "") -> None:
    lock = " lock=off" if instrument_guard.lock_off() else ""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    line = f"{stamp} run={instrument_guard.run_id()}{lock} {kind} {address} {text}"
    log = instrument_guard.state_dir() / "log.txt"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as stream:
        stream.write(line.rstrip() + "\n")


def _approved(address: str, *, setting: bool) -> None:
    reason = instrument_guard.refusal(address, reads_only=not setting)
    if reason is not None:
        raise ValueError(reason)


def _in_a_session() -> None:
    reason = instrument_guard.no_session()
    if reason is not None:
        raise ValueError(reason)


def checkpoint(address: str, case: str, limits: str | None) -> int:
    _in_a_session()
    if case == "wired-allowed" and not limits:
        raise ValueError("A wired instrument tested in place needs the user's --limits.")
    checkpoints = instrument_guard.read_checkpoints()
    entry = {"address": address, "case": case, "limits": limits or "", "time": time.time()}
    checkpoints[instrument_guard.address_key(address)] = entry
    path = instrument_guard.checkpoints_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write.write_json(path, checkpoints)
    _log("checkpoint", address, case + (f" limits: {limits}" if limits else ""))
    allowed = "query only" if case == "read-only" else "query, send and run"
    print(f"Checkpoint for {address}: {case}" + (f", limits: {limits}" if limits else "") + ".")
    if instrument_guard.lock_off():
        print(
            f"The instrument lock is off ({instrument_guard.LOCK}): query, send and run need no "
            "checkpoint."
        )
    else:
        print(f"Allowed until `procedo-kit instrument end {address}`: {allowed}.")
    return 0


def end(address: str) -> int:
    _in_a_session()
    checkpoints = instrument_guard.read_checkpoints()
    if checkpoints.pop(instrument_guard.address_key(address), None) is None:
        print(f"No checkpoint for {address}.")
        return 0
    path = instrument_guard.checkpoints_file()
    if checkpoints:
        atomic_write.write_json(path, checkpoints)
    else:
        path.unlink()
    _log("end", address)
    print(f"Checkpoint for {address} ended.")
    return 0


def _check_reads_only(command: str) -> None:
    if "\n" in command or "\r" in command:
        raise ValueError("A query is one line: a line break would send a second command.")
    for part in command.split(";"):
        words = part.split()
        if not words or not words[0].endswith("?"):
            raise ValueError(f"Only queries ending in ? are read: {part.strip()!r} is not one.")
        if words[0].upper() in _NOT_READS:
            raise ValueError(f"{words[0]} changes the instrument: it is never sent as a read.")


def _talk(address: str, action):
    """``action(resource)`` on the instrument opened past the guard: the kit checked its
    checkpoint itself. A VISA failure (no instrument, a timeout) is one line."""
    try:
        import pyvisa
    except ModuleNotFoundError as exc:
        raise ValueError("PyVISA is not installed in the app's Python.") from exc
    guard = sys.modules.get(_GUARD_MODULE)
    try:
        with guard.checked() if guard is not None else contextlib.nullcontext():
            resource = pyvisa.ResourceManager().open_resource(address)
        try:
            resource.timeout = 5000
            resource.read_termination = "\n"
            resource.write_termination = "\n"
            return action(resource)
        finally:
            resource.close()
    except pyvisa.Error as exc:
        raise ValueError(f"{address}: {exc}") from exc


def query(address: str, command: str) -> int:
    _approved(address, setting=False)
    _check_reads_only(command)
    _log("read", address, command)
    print(_talk(address, lambda resource: resource.query(command)).strip())
    return 0


def send(address: str, command: str) -> int:
    _approved(address, setting=True)
    _log("setting", address, command)
    _talk(address, lambda resource: resource.write(command))
    print(f"Sent to {address}: {command}")
    return 0


def run(address: str, python: Path, script: Path, arguments: list[str]) -> int:
    _approved(address, setting=True)
    if not script.is_file():
        raise ValueError(f"No script at {script}.")
    _log("setting", address, f"run {script}")
    environment = {**os.environ, "PROCEDO_INSTRUMENT_ADDRESS": address}
    return subprocess.call([str(python), str(script), *arguments], env=environment)


def install_guard(site_packages: Path) -> None:
    """Write the guard module and the line that starts it."""
    source = Path(instrument_guard.__file__).read_bytes()
    atomic_write.write_bytes(site_packages / f"{_GUARD_MODULE}.py", source)
    atomic_write.write_text(
        site_packages / f"{_GUARD_MODULE}.pth",
        f"import {_GUARD_MODULE}; {_GUARD_MODULE}.activate()\n",
    )


# What a Python says of itself for :func:`driver_site_packages`: its packages' folder, whether it is a
# virtual environment, whether it holds Procedo (the app's or the kit's environment).
_DESCRIBE = (
    "import importlib.util, json, sys, sysconfig; print(json.dumps([sysconfig.get_paths()['purelib'], "
    "sys.prefix != sys.base_prefix, importlib.util.find_spec('procedo') is not None]))"
)


def driver_site_packages(python: Path) -> Path:
    """Where ``python`` installs its packages, when it is a driver's own environment: a virtual
    environment without Procedo, never the one the kit runs in. Else ValueError, saying why."""
    try:
        done = subprocess.run(
            [str(python), "-I", "-c", _DESCRIBE], check=True, capture_output=True, text=True
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(f"{python} did not run: {getattr(exc, 'stderr', '') or exc}") from exc
    folder, virtual, procedo = json.loads(done.stdout)
    make = 'make one with `procedo-kit instrument env "<new folder in the system\'s temporary folder>"`'
    if Path(folder).resolve() == Path(sysconfig.get_paths()["purelib"]).resolve() or procedo:
        raise ValueError(
            f"{python} is the Python of procedo-kit or of the app: the guard goes into the "
            f"driver's own environment only; {make}."
        )
    if not virtual:
        raise ValueError(
            f"{python} is a base or system Python, shared by everything on this PC: the guard "
            f"goes into the driver's own environment only; {make}."
        )
    return Path(folder)


def install_app_guard() -> None:
    """The guard in the Python running this, the app's own: run by the app's installers only, as
    ``python -I -m procedo.core.kit_instrument`` (scripts/windows_setup, scripts/build_install_image), never by
    ``procedo-kit``."""
    install_guard(Path(sysconfig.get_paths()["purelib"]))


def guard(python: Path) -> int:
    """Add the guard to a driver's own environment (:func:`driver_site_packages`)."""
    folder = driver_site_packages(python)
    install_guard(folder)
    print(f"Instrument guard added to {folder}")
    return 0


def environment(folder: Path) -> int:
    """A new Python environment for a driver at ``folder``, made by uv with pip, given the guard; its Python
    printed."""
    if folder.exists() and any(folder.iterdir()):
        raise ValueError(f"{folder} is not empty: give a new folder for the driver's environment.")
    made = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "uv",
            "--no-config",
            "venv",
            "--seed",
            "--python",
            sys.executable,
            str(folder),
        ],
        capture_output=True,
        text=True,
    )
    if made.returncode:
        raise ValueError(f"No Python environment could be made at {folder}: {made.stderr.strip()}")
    python = project_local_state.venv_python(folder)
    install_guard(driver_site_packages(python))
    print(
        f'Driver environment made at {folder}, with the instrument guard. Its Python ("<env python>"): {python}'
    )
    return 0


def add_parser(commands) -> None:
    instrument = commands.add_parser(
        "instrument", help="talk to a real instrument after its checkpoint (unless the lock is off)"
    )
    actions = instrument.add_subparsers(dest="action", required=True)
    point = actions.add_parser("checkpoint", help="record the case the user approved")
    point.add_argument("address")
    point.add_argument("--case", required=True, choices=instrument_guard.CASES)
    point.add_argument("--limits", help="the user's limits (wired-allowed)")
    read = actions.add_parser("query", help="send one query (each part ends in ?)")
    read.add_argument("address")
    read.add_argument("text")
    write = actions.add_parser("send", help="send one setting (not read-only)")
    write.add_argument("address")
    write.add_argument("text")
    script = actions.add_parser("run", help="run a driver script on the instrument")
    script.add_argument("address")
    script.add_argument(
        "--python", type=Path, required=True, help="the driver environment's Python"
    )
    script.add_argument("script", type=Path)
    script.add_argument("arguments", nargs="*")
    actions.add_parser("end", help="end the checkpoint").add_argument("address")
    guarded = actions.add_parser(
        "guard", help="add the instrument guard to a driver's Python environment"
    )
    guarded.add_argument(
        "--python", type=Path, required=True, help="the driver environment's Python"
    )
    made = actions.add_parser(
        "env", help="make a driver's Python environment, with pip and the instrument guard"
    )
    made.add_argument("folder", type=Path, help="a new folder, in the system's temporary folder")


def main(args) -> int:
    if args.action == "checkpoint":
        return checkpoint(args.address, args.case, args.limits)
    if args.action == "query":
        return query(args.address, args.text)
    if args.action == "send":
        return send(args.address, args.text)
    if args.action == "run":
        return run(args.address, args.python, args.script, args.arguments)
    if args.action == "end":
        return end(args.address)
    if args.action == "env":
        return environment(args.folder)
    return guard(args.python)


if __name__ == "__main__":  # the app's installers, with the app's own Python
    install_app_guard()
