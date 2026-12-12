#!/usr/bin/env python3

import fcntl
import http.client
import json
import os
import socket
import subprocess
import sys
import time
import uuid

from pathlib import Path

os.umask(0o077)

ROOT = Path.home() / ".local/share/aift-server"
STATE = ROOT / "control"
STATE.mkdir(parents=True, exist_ok=True)

SHA = "ebc2ff6654a8c9c662bb40aafb264bc622b12ff2"

RELEASE = ROOT / "releases/20261204T142409Z"

APP = RELEASE / "apps/aift-dashboard/.next/standalone"

PORT = 3000

LOCK = STATE / "dashboard.lock"
STATUS = STATE / "dashboard-status.json"
SCRIPT = Path(__file__).resolve()


def save(data):
    temp = STATE / ("status-" + uuid.uuid4().hex)
    temp.write_text(json.dumps(data, indent=2))
    os.replace(temp, STATUS)


def read():
    try:
        return json.loads(STATUS.read_text())
    except (OSError, ValueError):
        return {}


def health():
    conn = http.client.HTTPConnection(
        "127.0.0.1", PORT, timeout=4
    )

    try:
        conn.request("GET", "/api/health")
        response = conn.getresponse()

        if response.status != 200:
            return None

        data = json.loads(response.read(262144))

        if (
            data.get("ok") is True
            and data.get("commit") == SHA
        ):
            return data

    except (OSError, ValueError, http.client.HTTPException):
        return None

    finally:
        conn.close()

    return None


def port_free():
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", PORT))
            return True
        except OSError:
            return False


def managed():
    with LOCK.open("a") as lock:
        try:
            fcntl.flock(
                lock, fcntl.LOCK_EX | fcntl.LOCK_NB
            )
            return False
        except BlockingIOError:
            return True


def environment():
    allowed = (
        "PATH", "PREFIX", "LD_PRELOAD",
        "LD_LIBRARY_PATH", "ANDROID_ROOT",
        "ANDROID_DATA", "SSL_CERT_FILE"
    )

    env = {
        k: os.environ[k]
        for k in allowed if k in os.environ
    }

    env.update({
        "HOME": str(ROOT / "build-home"),
        "TMPDIR": str(ROOT / "tmp"),
        "LANG": "C.UTF-8",
        "NODE_ENV": "production",
        "NEXT_TELEMETRY_DISABLED": "1",
        "HOSTNAME": "127.0.0.1",
        "PORT": str(PORT),
        "AIFT_COMMIT_SHA": SHA,
        "AIFT_ENABLE_LOCAL_EXEC_ROUTES": "0",
        "AIFT_LOG_PATH": str(ROOT / "logs"),
        "AIFT_USER_SECRETS_PATH":
            str(ROOT / "secrets/users")
    })

    for variable, name in (
        ("AIFT_REGISTRY_PATH", "apps"),
        ("AIFT_NODES_PATH", "nodes"),
        ("AIFT_TEMPLATES_PATH", "templates"),
        ("AIFT_BUILDS_PATH", "builds"),
        ("AIFT_DEPLOYMENTS_PATH", "deployments")
    ):
        env[variable] = str(
            ROOT / "registry" / (name + ".yml")
        )

    # Load only the private local dashboard credential.
    token_path = ROOT / "secrets/dashboard.token"
    import stat
    import re

    fd = os.open(token_path, os.O_RDONLY | os.O_NOFOLLOW)

    with os.fdopen(fd, "r") as handle:
        info = os.fstat(handle.fileno())

        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise RuntimeError("Unsafe dashboard token file")

        token = handle.read(128).strip()

    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise RuntimeError("Invalid dashboard token")

    env["AIFT_DASHBOARD_TOKEN"] = token
    return env


def stop_child(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=15)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=10)


def supervise(run):
    stop_file = STATE / (run + ".stop")

    with LOCK.open("a") as lock:

        try:
            fcntl.flock(
                lock, fcntl.LOCK_EX | fcntl.LOCK_NB
            )
        except BlockingIOError:
            return 2

        data = {
            "run": run,
            "node": "sacramento-node-001",
            "source": SHA,
            "url": "http://127.0.0.1:3000",
            "supervisor_pid": os.getpid(),
            "public_exposure": False
        }

        def update(state, **extra):
            data.update(extra)
            data["state"] = state
            data["observed_at"] = time.time()
            save(data)

        for attempt in range(1, 4):

            if stop_file.exists():
                update("stopped")
                return 0

            if not port_free():
                update("blocked", reason="port occupied")
                return 2

            update("starting", attempt=attempt)

            with (ROOT / "logs/dashboard.log").open("a") as log:

                child = subprocess.Popen(
                    ["node", "server.js"],
                    cwd=APP,
                    env=environment(),
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT
                )

                try:
                    ready = False
                    deadline = time.monotonic() + 60

                    while time.monotonic() < deadline:

                        if stop_file.exists():
                            break

                        if child.poll() is not None:
                            break

                        result = health()

                        if result:
                            ready = True
                            break

                        time.sleep(2)

                    while (
                        ready
                        and child.poll() is None
                        and not stop_file.exists()
                    ):

                        result = health()

                        update(
                            "online" if result else "degraded",
                            health=result.get("status")
                                if result else "unavailable",
                            dashboard_pid=child.pid
                        )

                        # Remain responsive to stop requests.
                        for _ in range(10):
                            if stop_file.exists():
                                break
                            if child.poll() is not None:
                                break
                            time.sleep(1)

                finally:
                    stop_child(child)

            if stop_file.exists():
                update("stopped")
                return 0

            update("recovering")
            time.sleep(3)

        update(
            "failed",
            reason="restart limit reached"
        )

        return 1


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else "status"

    if action == "_supervise":
        return supervise(sys.argv[2])

    if action == "start":

        if managed():
            print("Dashboard already managed.")
            return 0

        if not (APP / "server.js").is_file():
            print("Verified release directory not found:", APP)
            return 2

        if not port_free():
            print("Port 3000 is occupied.")
            print("Stop the original foreground dashboard first.")
            return 2

        run = uuid.uuid4().hex

        with (ROOT / "logs/supervisor.log").open("a") as log:

            subprocess.Popen(
                [sys.executable, "-B", str(SCRIPT),
                 "_supervise", run],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True
            )

        deadline = time.monotonic() + 65

        while time.monotonic() < deadline:
            data = read()

            if data.get("run") == run:

                if data.get("state") == "online":
                    print(json.dumps(data, indent=2))
                    return 0

                if data.get("state") in ("failed", "blocked"):
                    print(json.dumps(data, indent=2))
                    return 2

            time.sleep(1)

        print("Startup not yet verified. Check status.")
        return 2

    if action == "stop":

        if not managed():
            print("No managed dashboard running.")
            return 0

        run = read().get("run", "")

        if (
            len(run) != 32
            or any(c not in "0123456789abcdef" for c in run)
        ):
            print("Cannot verify supervisor identity.")
            return 2

        (STATE / (run + ".stop")).touch()

        for _ in range(35):
            if not managed():
                print("Managed dashboard stopped.")
                return 0
            time.sleep(1)

        print("Shutdown not yet confirmed.")
        return 2

    if action == "status":

        data = read()
        active = managed()
        live = health()

        data["supervisor_active"] = active
        data["live_health_verified"] = live is not None

        if not active:
            data["state"] = (
                "unmanaged_service" if live
                else "stopped"
            )

        print(json.dumps(data, indent=2))

        return 0 if active and live else 1

    print("Usage: start | stop | status")
    return 2


if __name__ == "__main__":
    sys.exit(main())

