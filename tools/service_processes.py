"""Start and stop only service trees created by this repository's launcher."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import time

import psutil


ROOT = Path(__file__).resolve().parent.parent
SERVICES = {
    "server": ("CX-O-SERVER", 8000, []),
    "voice": ("CX-O-VoiceWorkStation", 8200, []),
    "model": ("CXO-ModelStation", 8300, []),
    "frontend": ("APP-Frontend", 3100, ["browser"]),
}
# Services whose directory may be absent from this repository snapshot. They stay
# registered above so existing manifests remain stoppable, but a missing directory
# is reported and skipped instead of failing the whole launcher.
OPTIONAL_SERVICES = frozenset({"model"})
_STARTED = time.monotonic()
# Launcher log rotation: each service keeps at most this many backups as
# ``<service>-launcher.log.1`` .. ``<service>-launcher.log.3``.
LAUNCHER_LOG_MAX_BYTES = 10 * 1024 * 1024
LAUNCHER_LOG_BACKUPS = 3


def log(message: str, error: bool = False) -> None:
    """Print launcher diagnostics without command/environment contents."""
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] "
          f"[{'ERROR' if error else 'INFO'}] [{time.monotonic() - _STARTED:.2f}s] {message}")


def rotate_launcher_log(path: Path, max_bytes: int = LAUNCHER_LOG_MAX_BYTES,
                        backups: int = LAUNCHER_LOG_BACKUPS) -> list[Path]:
    """Rotate an oversized launcher log into numbered backups.

    Must run while no handle is open on ``path`` (the previous child has exited),
    so Windows sharing violations cannot block the rename. The oldest backup is
    dropped first, keeping at most ``backups`` files ``path.1`` .. ``path.N``.
    Returns the paths touched by the rotation, oldest first.
    """
    if max_bytes <= 0 or backups <= 0:
        raise ValueError("max_bytes and backups must be positive")
    if not path.is_file() or path.stat().st_size < max_bytes:
        return []
    touched = []
    overflow = path.with_name(f"{path.name}.{backups}")
    if overflow.exists():
        overflow.unlink()
        touched.append(overflow)
    for index in range(backups - 1, 0, -1):
        source = path.with_name(f"{path.name}.{index}")
        if source.exists():
            source.replace(path.with_name(f"{path.name}.{index + 1}"))
    path.replace(path.with_name(f"{path.name}.1"))
    touched.append(path.with_name(f"{path.name}.1"))
    return touched


@contextmanager
def manifest_lock(root: Path):
    """Serialize separate start/stop invocations using a Windows file lock."""
    import msvcrt

    directory = root / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "service-processes.lock").open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        deadline = time.monotonic() + 10
        while True:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Another launcher operation is still running")
                time.sleep(0.1)
        try:
            yield directory / "service-processes.json"
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def load_records(path: Path, root: Path) -> list[dict]:
    """Reject corrupt or foreign manifests; never adopt legacy bare PID files."""
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or data.get("version") != 1
            or data.get("root") != str(root) or not isinstance(data.get("records"), list)
            or any(not isinstance(record, dict) for record in data["records"])):
        raise ValueError("Invalid service manifest; no process was adopted")
    return data["records"]


def save_records(path: Path, root: Path, records: list[dict]) -> None:
    """Publish a complete manifest atomically while holding manifest_lock."""
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps({"version": 1, "root": str(root), "records": records}),
                             encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def verified_process(record: dict, root: Path):
    """Require PID, birth time and exact command identity before managing a process."""
    if not isinstance(record, dict) or record.get("service") not in SERVICES:
        return None
    command = record.get("command")
    script = str(root / SERVICES[record["service"]][0] / "start.bat")
    if (not isinstance(command, list) or not all(isinstance(s, str) for s in command)
            or script.casefold() not in " ".join(command).casefold()
            or not isinstance(record.get("pid"), int) or record["pid"] <= 0
            or not isinstance(record.get("created"), (int, float))):
        return None
    try:
        process = psutil.Process(record["pid"])
        if (process.create_time() == record["created"] and process.cmdline() == command
                and process.is_running()):
            return process
    except psutil.NoSuchProcess:
        return None
    # AccessDenied propagates: retain the record for a later stop attempt.
    return None


def existing_process(record: dict):
    """Return the process holding the record's PID, ignoring identity checks.

    ``None`` means the PID no longer exists (or the process already exited), so the
    record can be dropped safely. A process object means the PID is alive but
    ownership still has to be confirmed by :func:`verified_process`.
    """
    pid = record.get("pid") if isinstance(record, dict) else None
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        process = psutil.Process(pid)
        return process if process.is_running() else None
    except psutil.Error:
        return None


def listeners(port: int) -> set[int]:
    """Check all local TCP listeners, including IPv6 and non-loopback binds."""
    return {c.pid for c in psutil.net_connections(kind="tcp")
            if c.status == psutil.CONN_LISTEN and c.laddr.port == port and c.pid is not None}


def stop_tree(process) -> None:
    """Stop the verified root and its current descendants using psutil identity checks."""
    children = process.children(recursive=True)
    targets = list(reversed(children)) + [process]
    for target in targets:
        try:
            target.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(targets, timeout=5)
    for target in alive:
        try:
            target.kill()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(alive, timeout=5)
    if alive:
        raise RuntimeError("Some owned service processes could not be stopped")


def start_service(service: str, root: Path, timeout: float = 30) -> bool:
    """Register the process we spawn before waiting; ports never establish ownership.

    Services listed in OPTIONAL_SERVICES whose directory is absent are skipped with a
    notice and reported as successful, so the launcher exit code stays zero.
    """
    directory, port, arguments = SERVICES[service]
    script = root / directory / "start.bat"
    if not script.is_file():
        if service in OPTIONAL_SERVICES:
            log(f"{service}: {directory} not shipped with this repository; skipped (port {port})")
            return True
        raise FileNotFoundError(script)
    with manifest_lock(root) as path:
        records = load_records(path, root)
        record = next((r for r in records if r.get("service") == service
                       and verified_process(r, root) is not None), None)
        if record is not None:
            log(f"{service}: rechecking existing launcher readiness")
        else:
            if listeners(port):
                log(f"{service}: port {port} is already occupied; existing process left unmanaged", True)
                return False
            comspec = os.environ.get("COMSPEC", "cmd.exe")
            suffix = " " + " ".join(arguments) if arguments else ""
            command = f'"{comspec}" /d /s /c ""{script}"{suffix}"'
            log_path = root / "logs" / f"{service}-launcher.log"
            try:
                if rotate_launcher_log(log_path):
                    log(f"{service}: rotated previous launcher log")
            except OSError as exc:
                # Rotation is best effort: a stale foreign handle must not block startup.
                log(f"{service}: launcher log rotation skipped ({exc.__class__.__name__})", True)
            with log_path.open("ab") as output:
                process = psutil.Popen(
                    command, cwd=str(script.parent), stdin=subprocess.DEVNULL,
                    stdout=output, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            try:
                record = {"service": service, "pid": process.pid,
                          "created": process.create_time(), "command": process.cmdline()}
                records = [r for r in records if r.get("service") != service]
                save_records(path, root, [*records, record])
            except BaseException:
                stop_tree(process)
                raise

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        owned = verified_process(record, root)
        if owned is None:
            break
        try:
            family = {owned.pid, *(child.pid for child in owned.children(recursive=True))}
        except psutil.NoSuchProcess:
            break
        if listeners(port) & family:
            log(f"{service}: ready on port {port}")
            return True
        time.sleep(0.25)
    log(f"{service}: not ready; see logs/{service}-launcher.log. Owned process remains recorded.", True)
    return False


def stop_services(root: Path) -> bool:
    """Stop only verified process trees; never discard a record that may still own one.

    A record is dropped only when its PID is gone. A live PID that fails the identity
    check keeps its record and is reported as an error, because the service may still
    be running and a later stop must still be able to reach it.
    """
    success = True
    with manifest_lock(root) as path:
        records = load_records(path, root)
        remaining = []
        for record in records:
            label = (record.get("service") if isinstance(record, dict) else None) or "unknown"
            try:
                process = verified_process(record, root)
                if process is None:
                    if existing_process(record) is None:
                        log(f"{label}: process no longer exists; stale record discarded")
                    else:
                        remaining.append(record)
                        log(f"{label}: live PID does not match the recorded identity; "
                            f"ownership unconfirmed, stop skipped and record retained", True)
                    continue
                stop_tree(process)
                log(f"{record['service']}: stopped owned process tree")
            except (psutil.Error, OSError, RuntimeError) as exc:
                remaining.append(record)
                success = False
                log(f"Unable to stop owned process ({type(exc).__name__}); record retained", True)
        save_records(path, root, remaining)
    return success


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["start", "stop"])
    parser.add_argument("service", choices=list(SERVICES), nargs="?")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("This launcher is for Windows batch entry points")
    if args.action == "start" and args.service is None:
        parser.error("start requires a service")
    try:
        return 0 if (start_service(args.service, ROOT) if args.action == "start"
                     else stop_services(ROOT)) else 1
    except (OSError, ValueError, psutil.Error, RuntimeError) as exc:
        log(f"Launcher failed ({type(exc).__name__}); inspect service logs and manifest", True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
