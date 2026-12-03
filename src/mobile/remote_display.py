"""Short-lived, loopback-only Xvfb/VNC/noVNC display for approved intervention flows."""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from contextlib import AbstractContextManager
from pathlib import Path


class RemoteDisplayError(RuntimeError):
    pass


def _free_display() -> int:
    # This probes X11's TCP port only to avoid collisions; Xvfb itself disables TCP.
    for display in range(90, 120):
        path = Path(f"/tmp/.X{display}-lock")
        if not path.exists():
            return display
    raise RemoteDisplayError("Aucun display Xvfb libre dans la plage prévue.")


class RemoteDisplay(AbstractContextManager):
    """Start the graphical stack only for a bounded, explicitly authorized session."""

    def __init__(self, *, password_file: str | Path, novnc_root: str | Path = "/usr/share/novnc",
                 lifetime_seconds: int = 900):
        self.password_file = Path(password_file).expanduser()
        self.novnc_root = Path(novnc_root)
        self.lifetime_seconds = max(60, min(900, lifetime_seconds))
        self.display = _free_display()
        self.processes: list[subprocess.Popen] = []
        self._old_display = os.environ.get("DISPLAY")
        self.started_at = 0.0

    @staticmethod
    def _available(name: str) -> str:
        executable = shutil.which(name)
        if not executable:
            raise RemoteDisplayError(f"Composant graphique absent: {name}.")
        return executable

    def __enter__(self):
        xvfb = self._available("Xvfb")
        x11vnc = self._available("x11vnc")
        websockify = self._available("websockify")
        timeout = self._available("timeout")
        if not (self.novnc_root / "vnc.html").is_file():
            raise RemoteDisplayError("Fichiers noVNC absents.")
        try:
            mode = self.password_file.stat().st_mode & 0o777
        except OSError as exc:
            raise RemoteDisplayError("Fichier de mot de passe VNC absent.") from exc
        if mode & 0o077:
            raise RemoteDisplayError("Le fichier de mot de passe VNC doit être privé (chmod 600).")
        self.started_at = time.monotonic()
        try:
            self._start([timeout, "--signal=TERM", "900s", xvfb, f":{self.display}",
                         "-screen", "0", "1280x800x24", "-nolisten", "tcp"])
            os.environ["DISPLAY"] = f":{self.display}"
            self._start([timeout, "--signal=TERM", "900s", x11vnc, "-display", f":{self.display}",
                         "-localhost", "-rfbauth", str(self.password_file), "-rfbport", "5900",
                         "-forever", "-shared", "-noxdamage"])
            self._start([timeout, "--signal=TERM", "900s", websockify, "--web",
                         str(self.novnc_root), "127.0.0.1:6081", "127.0.0.1:5900"])
            # Give each child a moment to fail fast (bad options, occupied ports, etc.).
            time.sleep(0.25)
            if any(proc.poll() is not None for proc in self.processes):
                raise RemoteDisplayError("Le service de bureau distant n'a pas démarré.")
        except Exception:
            self.close()
            raise
        return self

    def _start(self, command: list[str]) -> None:
        self.processes.append(subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                               close_fds=True, start_new_session=True))

    def ensure_active(self) -> None:
        if time.monotonic() - self.started_at > self.lifetime_seconds:
            raise RemoteDisplayError("La session distante a expiré.")
        if any(proc.poll() is not None for proc in self.processes):
            raise RemoteDisplayError("Un service du bureau distant s'est arrêté.")

    def close(self) -> None:
        for proc in reversed(self.processes):
            if proc.poll() is None:
                proc.terminate()
        for proc in reversed(self.processes):
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        self.processes.clear()
        if self._old_display is None:
            os.environ.pop("DISPLAY", None)
        else:
            os.environ["DISPLAY"] = self._old_display

    def __exit__(self, *_exc):
        self.close()
        return False
