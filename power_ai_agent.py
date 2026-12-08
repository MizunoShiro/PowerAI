from __future__ import annotations

import argparse
import contextlib
import http.client
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import ThreadingHTTPServer
from pathlib import Path

import uvicorn

from backend.main import app
from gateway import ANALYZER_PORT, GatewayHandler, HISTORIAN_PORT, HOST, PORT


ROOT = Path(__file__).resolve().parent
HISTORIAN_DIR = ROOT / "historian"
HISTORIAN_EXE = HISTORIAN_DIR / "battery-historian-win.exe"
HISTORIAN_ZONEINFO = HISTORIAN_DIR / "zoneinfo"


class ReusableGatewayServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        error = sys.exc_info()[1]
        if isinstance(error, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


def endpoint_ready(port: int) -> bool:
    connection = http.client.HTTPConnection(HOST, port, timeout=2)
    try:
        connection.request("GET", "/", headers={"Connection": "close"})
        response = connection.getresponse()
        response.read(1024)
        return 200 <= response.status < 500
    except OSError:
        return False
    finally:
        connection.close()


def occupied_ports() -> list[int]:
    occupied = []
    for port in (ANALYZER_PORT, HISTORIAN_PORT, PORT):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.5)
            if probe.connect_ex((HOST, port)) == 0:
                occupied.append(port)
    return occupied


class PowerAIAgent:
    def __init__(self, open_browser: bool, startup_timeout: float) -> None:
        self.open_browser = open_browser
        self.startup_timeout = startup_timeout
        self.historian: subprocess.Popen[bytes] | None = None
        self.analyzer_server: uvicorn.Server | None = None
        self.analyzer_thread: threading.Thread | None = None
        self.gateway_server: ReusableGatewayServer | None = None
        self.gateway_thread: threading.Thread | None = None

    def start(self) -> None:
        if not HISTORIAN_EXE.exists():
            raise FileNotFoundError(f"Battery Historian executable not found: {HISTORIAN_EXE}")
        occupied = occupied_ports()
        if occupied:
            ports = ", ".join(str(port) for port in occupied)
            raise RuntimeError(
                f"Power AI ports already in use: {ports}. Close the previous Power AI window before starting a new one."
            )

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        # The Windows Go build has no system tz database, so time.LoadLocation
        # fails and Historian falls back to UTC. Point it at the bundled
        # zoneinfo directory (copied from the Python tzdata package).
        historian_env = dict(os.environ)
        if HISTORIAN_ZONEINFO.is_dir():
            historian_env["ZONEINFO"] = str(HISTORIAN_ZONEINFO)
        self.historian = subprocess.Popen(
            [str(HISTORIAN_EXE), "-port", str(HISTORIAN_PORT)],
            cwd=HISTORIAN_DIR,
            creationflags=creation_flags,
            env=historian_env,
        )

        config = uvicorn.Config(
            app,
            host=HOST,
            port=ANALYZER_PORT,
            log_level="warning",
            access_log=False,
        )
        self.analyzer_server = uvicorn.Server(config)
        self.analyzer_thread = threading.Thread(
            target=self.analyzer_server.run,
            name="power-ai-analyzer",
            daemon=True,
        )
        self.analyzer_thread.start()

        self.gateway_server = ReusableGatewayServer((HOST, PORT), GatewayHandler)
        self.gateway_thread = threading.Thread(
            target=self.gateway_server.serve_forever,
            name="power-ai-gateway",
            daemon=True,
        )
        self.gateway_thread.start()

        self._wait_until_ready()
        url = f"http://localhost:{PORT}/"
        print(f"Power AI is ready: {url}")
        print("Battery Historian, Power Analyzer, and Feedback Analyzer are managed by one agent.")
        print("Press Ctrl+C or close this window to stop the agent.")
        if self.open_browser:
            webbrowser.open(url)

    def _wait_until_ready(self) -> None:
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if self.historian and self.historian.poll() is not None:
                raise RuntimeError(
                    f"Battery Historian exited during startup with code {self.historian.returncode}"
                )
            if self.analyzer_thread and not self.analyzer_thread.is_alive():
                raise RuntimeError("Power Analyzer stopped during startup")
            if self.gateway_thread and not self.gateway_thread.is_alive():
                raise RuntimeError("Power AI gateway stopped during startup")
            if endpoint_ready(HISTORIAN_PORT) and endpoint_ready(ANALYZER_PORT) and endpoint_ready(PORT):
                return
            time.sleep(0.4)
        raise TimeoutError(
            f"Power AI did not become ready within {self.startup_timeout:.0f} seconds "
            f"(ports {ANALYZER_PORT}, {HISTORIAN_PORT}, {PORT})."
        )

    def run_forever(self) -> None:
        while True:
            if self.historian and self.historian.poll() is not None:
                raise RuntimeError(f"Battery Historian stopped with code {self.historian.returncode}")
            if self.analyzer_thread and not self.analyzer_thread.is_alive():
                raise RuntimeError("Power Analyzer stopped unexpectedly")
            if self.gateway_thread and not self.gateway_thread.is_alive():
                raise RuntimeError("Power AI gateway stopped unexpectedly")
            time.sleep(1)

    def stop(self) -> None:
        if self.gateway_server:
            with contextlib.suppress(Exception):
                self.gateway_server.shutdown()
                self.gateway_server.server_close()
        if self.analyzer_server:
            self.analyzer_server.should_exit = True
        if self.analyzer_thread:
            self.analyzer_thread.join(timeout=5)
        if self.historian and self.historian.poll() is None:
            with contextlib.suppress(Exception):
                self.historian.terminate()
                self.historian.wait(timeout=5)
            if self.historian.poll() is None:
                with contextlib.suppress(Exception):
                    self.historian.kill()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the unified Power AI agent")
    parser.add_argument("--no-browser", action="store_true", help="Do not open the web UI")
    parser.add_argument("--startup-timeout", type=float, default=45)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    agent = PowerAIAgent(not args.no_browser, args.startup_timeout)
    try:
        agent.start()
        agent.run_forever()
    except KeyboardInterrupt:
        print("\nStopping Power AI...")
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    finally:
        agent.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
