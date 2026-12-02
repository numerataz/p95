"""Server management for automatically starting the p95 viewer."""

from __future__ import annotations

import atexit
import os
import platform
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Optional

from p95.exceptions import ServerError


class ServerManager:
    """
    Manages the p95 server lifecycle.

    Handles discovering, starting, and stopping the pnf binary
    for viewing training metrics in real-time.

    Usage:
        manager = ServerManager(logdir="./logs")
        manager.start()
        # ... do training ...
        manager.stop()  # or let it auto-cleanup on exit
    """

    BINARY_NAME = "pnf"
    DEFAULT_PORT = 6767
    DEFAULT_HOST = "localhost"
    HEALTH_CHECK_TIMEOUT = 10  # seconds
    HEALTH_CHECK_INTERVAL = 0.2  # seconds

    def __init__(
        self,
        logdir: str,
        port: int = DEFAULT_PORT,
        host: str = DEFAULT_HOST,
        open_browser: bool = True,
        open_tui: bool = False,
        binary_path: Optional[str] = None,
        keep_running: bool = False,
        project: Optional[str] = None,
        run_id: Optional[str] = None,
    ):
        """
        Initialize the server manager.

        Args:
            logdir: Directory containing the logs to serve
            port: Port to run the server on
            host: Host to bind the server to
            open_browser: Whether to open the browser automatically
            open_tui: Whether to open the TUI in a new terminal window instead of
                the browser. When True, open_browser is ignored and no HTTP server
                is started (the TUI manages its own internal server).
            binary_path: Explicit path to the pnf binary (auto-discovered if not provided)
            keep_running: If True, don't stop the server when the manager is garbage collected
            project: Project name (used as fallback if run_id not provided)
            run_id: Run ID to open in the browser (opens specific run view)
        """
        self.logdir = logdir
        self.port = port
        self.host = host
        self.open_browser = open_browser
        self.open_tui = open_tui
        self.binary_path = binary_path
        self.keep_running = keep_running
        self.project = project
        self.run_id = run_id

        self._process: Optional[subprocess.Popen] = None
        self._started = False
        self._we_started_server = False  # Track if we started it vs reusing existing

    def start(self) -> str:
        """
        Start the server (or TUI).

        When open_tui=True, launches the TUI in a new terminal window and returns
        a placeholder URL. The TUI manages its own internal server so no HTTP
        server is started.

        Returns:
            The URL where the HTTP server is running, or a logdir:// URI when
            open_tui=True

        Raises:
            ServerError: If the binary cannot be found or the server fails to start
        """
        if self._started:
            return self.url

        # Find the binary (needed for both serve and tui paths)
        binary = self._find_binary()
        if not binary:
            raise ServerError(
                "Could not find 'pnf' binary. Please ensure it's installed and in your PATH, "
                "or specify the path explicitly with server_binary='/path/to/pnf'"
            )

        # TUI path: open a new terminal window running `pnf tui` and return early.
        # The TUI starts its own internal server so we don't need to start pnf serve.
        if self.open_tui:
            self._open_tui(binary)
            self._started = True
            print(f"p95: Launched TUI for {self.logdir}")
            return self.url

        # Check if a server is already running on this port
        if self._is_port_in_use():
            # Server already running - just set the active run so UI navigates
            self._set_active_run()
            if self.open_browser:
                self._open_browser()
            print(f"p95: Navigating to run in existing viewer at {self.url}")
            self._started = True
            return self.url

        # Build the command (we handle browser opening ourselves for project-specific URLs)
        cmd = [
            binary,
            "serve",
            f"--logdir={self.logdir}",
            f"--port={self.port}",
            f"--host={self.host}",
            "--open=false",  # We'll open the browser ourselves with the right URL
        ]

        # Start the server process
        try:
            # Use DEVNULL for stdin to prevent the process from waiting for input
            # Redirect stdout/stderr to suppress server logs in the training output
            self._process = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,  # Detach from parent process group
            )
        except OSError as e:
            raise ServerError(f"Failed to start server: {e}")

        # Wait for the server to be ready
        if not self._wait_for_health():
            # Server didn't start properly - get error output
            if self._process.poll() is not None:
                _, stderr = self._process.communicate()
                error_msg = stderr.decode().strip() if stderr else "Unknown error"
                raise ServerError(f"Server failed to start: {error_msg}")
            else:
                self._process.terminate()
                raise ServerError(
                    f"Server did not respond within {self.HEALTH_CHECK_TIMEOUT}s"
                )

        self._started = True
        self._we_started_server = True

        # Register cleanup handler (unless keep_running is True)
        if not self.keep_running:
            atexit.register(self.stop)

        # Set active run so UI navigates to it
        self._set_active_run()

        # Open browser to the project-specific URL
        if self.open_browser:
            self._open_browser()

        print(f"p95: Server started at {self.url}")
        return self.url

    def stop(self) -> None:
        """Stop the server if it was started by this manager."""
        if not self._we_started_server:
            return  # Don't stop a server we didn't start

        if self._process is not None and self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._process.kill()
            self._process = None
            self._we_started_server = False
            print("p95: Server stopped")

    @property
    def url(self) -> str:
        """Return the server URL."""
        return f"http://{self.host}:{self.port}"

    @property
    def run_url(self) -> str:
        """Return the URL to open in the browser."""
        if self.run_id:
            return f"{self.url}/runs/{self.run_id}"
        if self.project:
            return f"{self.url}/projects/{self.project}"
        return f"{self.url}/projects"

    def _open_browser(self) -> None:
        """Open the browser to the run URL."""
        import webbrowser

        webbrowser.open(self.run_url)

    def _open_tui(self, binary: str) -> None:
        """Launch `pnf tui` in the current terminal (blocks until the user exits)."""
        logdir = os.path.abspath(self.logdir)
        cmd_parts = [binary, "tui", f"--logdir={logdir}"]
        subprocess.run(cmd_parts)

    def _set_active_run(self) -> None:
        """Tell the server about the active run so the UI can navigate to it."""
        if not self.run_id:
            return

        import urllib.request
        import urllib.error
        import json

        url = f"{self.url}/api/v1/active-run"
        data = json.dumps({"run_id": self.run_id}).encode("utf-8")

        try:
            req = urllib.request.Request(
                url,
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=2):
                pass
        except (urllib.error.URLError, OSError):
            # Server might not support this endpoint yet, ignore
            pass

    @property
    def is_running(self) -> bool:
        """Check if the server is running."""
        if self._process is not None:
            return self._process.poll() is None
        # Check if something else is running on the port
        return self._is_port_in_use()

    def _find_binary(self) -> Optional[str]:
        """
        Find the pnf binary.

        Search order:
        1. Explicit binary_path if provided
        2. P95_BINARY environment variable
        3. Bundled binary inside the Python package
        4. System PATH
        5. Common installation locations
        """
        # Check explicit path
        if self.binary_path:
            if os.path.isfile(self.binary_path) and os.access(
                self.binary_path, os.X_OK
            ):
                return self.binary_path
            raise ServerError(
                f"Specified binary not found or not executable: {self.binary_path}"
            )

        # Check environment variable
        env_binary = os.environ.get("P95_BINARY")
        if env_binary:
            if os.path.isfile(env_binary) and os.access(env_binary, os.X_OK):
                return env_binary
            raise ServerError(f"P95_BINARY points to invalid path: {env_binary}")

        # Check bundled binary in the package
        bundled_binary = self._bundled_binary_path()
        if bundled_binary:
            return bundled_binary

        binary_name = (
            f"{self.BINARY_NAME}.exe"
            if platform.system() == "Windows"
            else self.BINARY_NAME
        )

        # Check ./bin/<binary> relative to CWD before PATH — in development the Go
        # binary is built to ./bin/pnf, and the Python entry-point script of the
        # same name would otherwise shadow it via shutil.which.
        cwd_bin_binary = os.path.join(os.getcwd(), "bin", binary_name)
        if os.path.isfile(cwd_bin_binary) and os.access(cwd_bin_binary, os.X_OK):
            return cwd_bin_binary

        # Check system PATH
        path_binary = shutil.which(binary_name)
        if path_binary:
            return path_binary

        # Check current working directory (for local development)
        cwd_binary = os.path.join(os.getcwd(), binary_name)
        if os.path.isfile(cwd_binary) and os.access(cwd_binary, os.X_OK):
            return cwd_binary

        # Check common installation locations
        common_paths = self._get_common_paths()
        for path in common_paths:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path

        return None

    def _bundled_binary_path(self) -> Optional[str]:
        """Return the path to a bundled binary inside the package, if present."""
        platform_id = self._platform_id()
        if not platform_id:
            return None

        binary_name = (
            f"{self.BINARY_NAME}.exe"
            if platform.system() == "Windows"
            else self.BINARY_NAME
        )
        base_dir = Path(__file__).resolve().parent
        candidate = base_dir / "bin" / platform_id / binary_name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        return None

    def _platform_id(self) -> Optional[str]:
        """Return platform identifier used for bundled binaries."""
        system = platform.system().lower()
        machine = platform.machine().lower()

        if machine in {"x86_64", "amd64"}:
            arch = "amd64"
        elif machine in {"aarch64", "arm64"}:
            arch = "arm64"
        else:
            return None

        if system == "darwin":
            return f"darwin-{arch}"
        if system == "linux":
            return f"linux-{arch}"
        if system == "windows":
            return f"windows-{arch}"
        return None

    def _get_common_paths(self) -> list[str]:
        """Get common installation paths based on platform."""
        system = platform.system()
        home = Path.home()

        if system == "Darwin":
            return [
                "/usr/local/bin/pnf",
                "/opt/homebrew/bin/pnf",
                str(home / ".local" / "bin" / "pnf"),
                str(home / "bin" / "pnf"),
            ]
        elif system == "Windows":
            return [
                str(home / "AppData" / "Local" / "p95" / "pnf.exe"),
                str(home / "scoop" / "shims" / "pnf.exe"),
                "C:\\Program Files\\p95\\pnf.exe",
            ]
        else:  # Linux
            return [
                "/usr/local/bin/pnf",
                "/usr/bin/pnf",
                str(home / ".local" / "bin" / "pnf"),
                str(home / "bin" / "pnf"),
            ]

    def _is_port_in_use(self) -> bool:
        """Check if something is actually listening on the port."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            try:
                s.connect((self.host, self.port))
                return True  # Connection succeeded, something is listening
            except (OSError, ConnectionRefusedError):
                return False  # Nothing listening

    def _wait_for_health(self) -> bool:
        """Wait for the server to respond to health checks."""
        import urllib.request
        import urllib.error

        health_url = f"{self.url}/health"
        start_time = time.time()

        while time.time() - start_time < self.HEALTH_CHECK_TIMEOUT:
            # Check if process died
            if self._process is None or self._process.poll() is not None:
                return False

            try:
                req = urllib.request.Request(health_url, method="GET")
                with urllib.request.urlopen(req, timeout=1) as response:
                    if response.status == 200:
                        return True
            except (urllib.error.URLError, OSError):
                pass

            time.sleep(self.HEALTH_CHECK_INTERVAL)

        return False

    def __del__(self):
        """Cleanup on garbage collection."""
        if not self.keep_running and self._we_started_server:
            self.stop()


# Global server instance for standalone use
_global_server: Optional[ServerManager] = None


def start_server(
    logdir: Optional[str] = None,
    port: int = ServerManager.DEFAULT_PORT,
    host: str = ServerManager.DEFAULT_HOST,
    open_browser: bool = True,
) -> str:
    """
    Start the p95 viewer server.

    This starts a server that persists across multiple training runs.
    Unlike `Run(start_server=True)`, the server won't stop when a run ends.

    The server is started once and reused - calling this multiple times
    is safe and will just return the existing server URL.

    Args:
        logdir: Directory containing logs. Defaults to P95_LOGDIR or ~/.p95/logs
        port: Port to run on (default: 6767)
        host: Host to bind to (default: localhost)
        open_browser: Whether to open browser on first start (default: True)

    Returns:
        The server URL (e.g., "http://localhost:6767")

    Example:
        import p95

        # Start server once at the beginning
        p95.start_server()

        # Run multiple training stages - server stays alive
        with p95.Run(project="my-project") as run:
            ...

        resumed = p95.resume(run.id, config={...})
        with resumed:
            ...

        # Server is still running for viewing results
    """
    global _global_server

    # Determine logdir
    if logdir is None:
        logdir = os.environ.get("P95_LOGDIR", "~/.p95/logs")

    # Expand ~ in path
    logdir = os.path.expanduser(logdir)

    # If server already exists and matches config, just return URL
    if _global_server is not None and _global_server.is_running:
        return _global_server.url

    # Create and start new server
    _global_server = ServerManager(
        logdir=logdir,
        port=port,
        host=host,
        open_browser=open_browser,
        keep_running=True,  # Don't stop on cleanup
    )

    return _global_server.start()


def stop_server() -> None:
    """
    Stop the global p95 viewer server.

    This is optional - the server will keep running until the Python
    process exits, which is usually what you want for viewing results.
    """
    global _global_server

    if _global_server is not None:
        _global_server.keep_running = False  # Allow stopping
        _global_server.stop()
        _global_server = None


def get_server_url() -> Optional[str]:
    """
    Get the URL of the running server, if any.

    Returns:
        Server URL or None if no server is running
    """
    global _global_server

    if _global_server is not None and _global_server.is_running:
        return _global_server.url
    return None
