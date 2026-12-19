"""Find, install, start, and configure a local Ollama server.

The web UI uses this module when the user picks a local (Ollama) model and the
server or the model is missing. Each step runs only when the user clicks it.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_BASE = "http://localhost:11434"
DOWNLOAD_URL = "https://ollama.com/download"
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}

_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()


def base_url(api_base: str | None = None) -> str:
    base = (api_base or "").strip() or os.environ.get("OLLAMA_API_BASE") or DEFAULT_BASE
    if "://" not in base:
        base = "http://" + base
    return base.rstrip("/")


def is_loopback(base: str) -> bool:
    return (urlparse(base).hostname or "").lower() in _LOOPBACK


def model_name(model: str) -> str:
    """``ollama/llama3`` -> ``llama3`` (the name the Ollama server uses)."""
    model = (model or "").strip()
    for prefix in ("ollama_chat/", "ollama/"):
        if model.lower().startswith(prefix):
            return model[len(prefix):]
    return model


def find_binary() -> str | None:
    """Path of the ``ollama`` program, or ``None`` if it is not installed."""
    found = shutil.which("ollama")
    if found:
        return found
    candidates = []
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Programs" / "Ollama" / "ollama.exe")
        for env in ("ProgramFiles", "ProgramW6432"):
            if os.environ.get(env):
                candidates.append(Path(os.environ[env]) / "Ollama" / "ollama.exe")
    elif platform.system() == "Darwin":
        candidates += [Path("/Applications/Ollama.app/Contents/Resources/ollama"),
                       Path("/opt/homebrew/bin/ollama"), Path("/usr/local/bin/ollama")]
    else:
        candidates += [Path("/usr/local/bin/ollama"), Path("/usr/bin/ollama")]
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def list_local_models(base: str, timeout: float = 3.0) -> list[str] | None:
    """Names of the pulled models, or ``None`` if the server does not answer."""
    try:
        with urllib.request.urlopen(base + "/api/tags", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return [m.get("name", "") for m in data.get("models", []) if m.get("name")]


def has_model(models: list[str], name: str) -> bool:
    if not name:
        return False
    want = name if ":" in name else name + ":latest"
    return any(m == name or m == want for m in models)


def install_plan() -> dict:
    """How this computer can install Ollama: a command, or a manual download."""
    system = platform.system()
    if system == "Windows" and shutil.which("winget"):
        return {"auto": True, "tool": "winget",
                "command": ["winget", "install", "-e", "--id", "Ollama.Ollama",
                            "--accept-source-agreements",
                            "--accept-package-agreements", "--silent"]}
    if system == "Darwin" and shutil.which("brew"):
        return {"auto": True, "tool": "brew", "command": ["brew", "install", "ollama"]}
    hint = ("curl -fsSL https://ollama.com/install.sh | sh"
            if system == "Linux" else "")
    return {"auto": False, "tool": None, "command": None, "manual": hint}


def status(model: str = "", api_base: str | None = None) -> dict:
    base = base_url(api_base)
    name = model_name(model)
    binary = find_binary()
    models = list_local_models(base)
    plan = install_plan()
    return {
        "base": base, "local": is_loopback(base), "binary": binary,
        "installed": bool(binary) or models is not None,
        "running": models is not None, "models": models or [],
        "model": name, "model_present": has_model(models or [], name),
        "can_install": plan["auto"], "install_tool": plan["tool"],
        "manual_command": plan.get("manual", ""), "download_url": DOWNLOAD_URL,
        "platform": platform.system(),
    }


# --- background jobs -------------------------------------------------------

def _new_job(kind: str) -> dict:
    job = {"id": uuid.uuid4().hex[:12], "kind": kind, "status": "running",
           "lines": [], "progress": None, "error": None}
    with _JOBS_LOCK:
        _JOBS[job["id"]] = job
    return job


def _log(job: dict, line: str) -> None:
    line = (line or "").rstrip()
    if line:
        job["lines"] = (job["lines"] + [line])[-40:]


def get_job(job_id: str) -> dict | None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        return dict(job) if job else None


def running_job(kind: str) -> dict | None:
    with _JOBS_LOCK:
        for job in _JOBS.values():
            if job["kind"] == kind and job["status"] == "running":
                return dict(job)
    return None


def _run_install(job: dict, command: list[str]) -> None:
    try:
        _log(job, "$ " + " ".join(command))
        proc = subprocess.Popen(command, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace")
        assert proc.stdout is not None
        for line in proc.stdout:
            _log(job, line)
        code = proc.wait()
        if code != 0 and not find_binary():
            raise RuntimeError(f"The installer stopped with exit code {code}.")
        job["status"] = "done"
    except Exception as exc:  # noqa: BLE001 - report every failure to the UI
        job["status"], job["error"] = "error", str(exc)


def start_install() -> dict:
    """Install Ollama in the background with winget or Homebrew."""
    current = running_job("install")
    if current:
        return current
    plan = install_plan()
    if not plan["auto"]:
        raise RuntimeError("This computer has no supported package manager. "
                           f"Download Ollama from {DOWNLOAD_URL}.")
    job = _new_job("install")
    threading.Thread(target=_run_install, args=(job, plan["command"]),
                     daemon=True).start()
    return dict(job)


def start_server(api_base: str | None = None, wait: float = 20.0) -> dict:
    """Start ``ollama serve`` in the background and wait until it answers."""
    base = base_url(api_base)
    if list_local_models(base) is not None:
        return {"started": False, "running": True}
    if not is_loopback(base):
        raise RuntimeError(f"Cannot start a server at {base}. "
                           "Only a server on this computer can start from here.")
    binary = find_binary()
    if not binary:
        raise RuntimeError("Ollama is not installed.")
    env = dict(os.environ)
    port = urlparse(base).port
    if port and port != 11434:
        env["OLLAMA_HOST"] = f"127.0.0.1:{port}"
    kwargs: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                    "stdin": subprocess.DEVNULL, "env": env}
    if os.name == "nt":
        kwargs["creationflags"] = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
                                   | getattr(subprocess, "DETACHED_PROCESS", 0))
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen([binary, "serve"], **kwargs)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if list_local_models(base, timeout=1.0) is not None:
            return {"started": True, "running": True}
        time.sleep(0.5)
    raise RuntimeError(f"Ollama started, but {base} did not answer in {int(wait)} s.")


def _run_pull(job: dict, base: str, name: str) -> None:
    try:
        req = urllib.request.Request(
            base + "/api/pull", data=json.dumps({"model": name, "stream": True}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        last = ""
        with urllib.request.urlopen(req, timeout=60) as resp:
            for raw in resp:
                try:
                    msg = json.loads(raw.decode("utf-8"))
                except ValueError:
                    continue
                if msg.get("error"):
                    raise RuntimeError(msg["error"])
                state = msg.get("status", "")
                total, done = msg.get("total"), msg.get("completed")
                if total and done is not None:
                    job["progress"] = round(100 * done / total, 1)
                if state and state != last:
                    _log(job, state)
                    last = state
        if not has_model(list_local_models(base) or [], name):
            raise RuntimeError(f"The pull ended, but '{name}' is not in the model list.")
        job["progress"], job["status"] = 100.0, "done"
    except Exception as exc:  # noqa: BLE001
        job["status"], job["error"] = "error", str(exc)


def start_pull(model: str, api_base: str | None = None) -> dict:
    """Download ``model`` into the Ollama server in the background."""
    name = model_name(model)
    if not name:
        raise RuntimeError("No model name to download.")
    base = base_url(api_base)
    if list_local_models(base) is None:
        raise RuntimeError(f"The Ollama server at {base} does not answer. Start it first.")
    current = running_job("pull")
    if current:
        return current
    job = _new_job("pull")
    _log(job, f"Downloading {name} …")
    threading.Thread(target=_run_pull, args=(job, base, name), daemon=True).start()
    return dict(job)
