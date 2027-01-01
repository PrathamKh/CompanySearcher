"""Local-only inference: runtime discovery, hardware-aware routing and clients.

Only loopback endpoints are contacted. Proxy environment variables are ignored, redirects are
refused and cloud-hosted models are filtered out, so prompts and personal data stay on the machine.
"""

from __future__ import annotations

import contextlib
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ValidationError

from companysearcher.config import Settings, data_dir, get_settings
from companysearcher.domain import LLMTask
from companysearcher.errors import (
    CompanySearcherError,
    ConfigError,
    LLMConnectionError,
    ModelUnavailableError,
)
from companysearcher.interfaces import LLMClient, LLMStatus

DEFAULT_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("ollama", "http://127.0.0.1:11434"),
    ("lmstudio", "http://127.0.0.1:1234"),
    ("llama.cpp", "http://127.0.0.1:8080"),
    ("vllm", "http://127.0.0.1:8000"),
    ("jan", "http://127.0.0.1:1337"),
)
PORT_RUNTIMES = {11434: "ollama", 1234: "lmstudio", 8080: "llama.cpp", 8000: "vllm", 1337: "jan"}
PROBE_TIMEOUT = httpx.Timeout(3.0, connect=0.75)
REQUEST_TIMEOUT = httpx.Timeout(600.0, connect=3.0)
NUM_CTX = 8192
STRUCTURED_RETRIES = 2
EMBEDDING_DEFAULT = "bge-m3"
TASK_ROLES: dict[LLMTask, str] = {
    LLMTask.extract: "fast",
    LLMTask.classify: "fast",
    LLMTask.score: "fast",
    LLMTask.draft: "writer",
    LLMTask.translate: "writer",
    LLMTask.proofread: "proofreader",
    LLMTask.embed: "embedding",
}

_CLOUD = re.compile(
    r"[-:]cloud(?:$|[:/-])|-latest$"
    r"|(?:^|/)(?:gpt-?[345]|chatgpt|o[134](?:-|$)|claude|gemini|text-embedding-(?:3|ada)|grok-\d)"
    r"|^(?:anthropic|azure|bedrock|vertex(?:_ai)?|openrouter|groq|together(?:_ai)?"
    r"|fireworks(?:_ai)?|cohere|xai|perplexity|gemini)/",
    re.IGNORECASE,
)
_EMBED = re.compile(
    r"embed|bge|(?:^|[/:_-])(?:multilingual-)?e5(?:[/:_.-]|$)|(?:^|[/:_-])gte"
    r"|minilm|mxbai|arctic|jina|nomic|sentence-|paraphrase",
    re.IGNORECASE,
)
_EMBED_FAMILIES = {"bert", "nomic-bert", "xlm-roberta", "jina-bert-v2"}
_EMBED_PREFERENCE = (
    "bge-m3",
    "qwen3-embedding",
    "multilingual-e5",
    "arctic-embed2",
    "granite-embedding",
    "nomic-embed-text-v2",
    "paraphrase-multilingual",
)
_SKIP = re.compile(r"rerank|mmproj|whisper|tts", re.IGNORECASE)
_MULTILINGUAL = re.compile(
    r"^(?:[^/]+/)?(?:qwen|gemma|mistral|mixtral|ministral|llama-?3|aya|command-r|glm|gpt-oss)",
    re.IGNORECASE,
)
_PARAMS = re.compile(r"(?<![a-z0-9.])[ea]?(\d+(?:\.\d+)?)([bm])(?![a-z0-9])", re.IGNORECASE)
_QUANT = re.compile(
    r"(?<![a-z0-9])(i?q[2-8](?:_[a-z0-9]+)*|bf16|fp16|f16|fp32|f32|fp8|int8|int4)(?![a-z0-9])",
    re.IGNORECASE,
)
_BLACKWELL = re.compile(r"RTX\s*50\d0|Blackwell", re.IGNORECASE)
_THINK = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


# --- loopback guard -------------------------------------------------------------------------


def is_loopback_host(host: str | None) -> bool:
    name = (host or "").strip().strip("[]").rstrip(".").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def require_loopback(url: str) -> str:
    """Normalize a local endpoint URL to its root (without /v1) or raise ConfigError."""
    raw = url.strip()
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise ConfigError(
            "Refusing LLM endpoint: invalid loopback URL.", "Check COMPANYSEARCHER_LLM_BASE_URL"
        ) from exc
    if (
        parts.scheme not in ("http", "https")
        or "@" in parts.netloc
        or parts.query
        or parts.fragment
        or port == 0
        or not is_loopback_host(parts.hostname)
    ):
        raise ConfigError(
            "Refusing LLM endpoint: only loopback addresses (127.0.0.1, ::1, localhost) "
            "are allowed. Cloud and remote endpoints are never used.",
            "Unset COMPANYSEARCHER_LLM_BASE_URL or point it at a local server, "
            "for example http://127.0.0.1:11434",
        )
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    path = parts.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[:-3]
    return f"{parts.scheme}://{host}{f':{port}' if port else ''}{path}"


def _guard(request: httpx.Request) -> None:
    if not is_loopback_host(request.url.host):
        raise LLMConnectionError(
            f"Blocked a request to non-loopback host '{request.url.host}'. Inference stays local."
        )


def _http(root: str, timeout: httpx.Timeout, api_key: str | None = None) -> httpx.Client:
    return httpx.Client(
        base_url=require_loopback(root),
        timeout=timeout,
        headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
        trust_env=False,
        follow_redirects=False,
        event_hooks={"request": [_guard]},
    )


def _is_cloud(name: str, meta: dict[str, Any] | None = None) -> bool:
    meta = meta or {}
    return bool(meta.get("remote_host") or meta.get("remote_model") or _CLOUD.search(name))


# --- hardware ---------------------------------------------------------------------------------


@dataclass
class Hardware:
    gpu: str | None = None
    vram_total_mb: int | None = None
    vram_free_mb: int | None = None
    driver: str | None = None
    cuda: str | None = None
    ram_total_mb: int | None = None
    ram_free_mb: int | None = None
    problems: list[tuple[str, str | None]] = field(default_factory=list)

    @property
    def vram_gb(self) -> float:
        return (self.vram_total_mb or 0) / 1024

    @property
    def ram_gb(self) -> float | None:
        return self.ram_total_mb / 1024 if self.ram_total_mb else None

    def describe(self) -> list[str]:
        if self.gpu:
            gpu = f"GPU: {self.gpu}, {self.vram_gb:.1f} GB VRAM"
            if self.vram_free_mb is not None:
                gpu += f" ({self.vram_free_mb / 1024:.1f} GB free)"
            gpu += f", driver {self.driver or 'unknown'}, CUDA {self.cuda or 'unknown'}"
        else:
            gpu = "GPU: no NVIDIA GPU detected, models run on the CPU"
        ram = "RAM: unknown"
        if self.ram_total_mb:
            ram = f"RAM: {self.ram_total_mb / 1024:.1f} GB"
            if self.ram_free_mb is not None:
                ram += f" ({self.ram_free_mb / 1024:.1f} GB free)"
        return [gpu, ram]


def _tool(name: str) -> str | None:
    return shutil.which(name)


def _run(args: list[str]) -> str | None:
    try:
        done = subprocess.run(
            args,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _ram_mb() -> tuple[int | None, int | None]:
    if os.name == "nt":
        import ctypes

        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(MemoryStatus)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.ullTotalPhys // 2**20, status.ullAvailPhys // 2**20
        return None, None
    page = os.sysconf("SC_PAGE_SIZE")
    total = os.sysconf("SC_PHYS_PAGES") * page // 2**20
    try:
        free = os.sysconf("SC_AVPHYS_PAGES") * page // 2**20
    except (OSError, ValueError):
        free = None
    return total, free


def _version(text: str | None) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", text or "")[:3])


def probe_hardware() -> Hardware:
    """Read GPU (nvidia-smi) and RAM facts. Never raises."""
    hw = Hardware()
    try:
        hw.ram_total_mb, hw.ram_free_mb = _ram_mb()
    except (OSError, AttributeError, ValueError):
        hw.problems.append(
            ("Unable to measure RAM. Verify available memory before loading models.", None)
        )
    exe = _tool("nvidia-smi")
    if not exe:
        hw.problems.append(
            (
                "nvidia-smi not found: no NVIDIA GPU driver detected, so models run on the CPU "
                "(slow).",
                "Install the current NVIDIA driver (570+ for RTX 50-series), "
                "then run companysearcher doctor",
            )
        )
        return hw
    query = "--query-gpu=name,memory.total,memory.free,driver_version"
    rows: list[tuple[str, int, int, str]] = []
    for line in (_run([exe, query, "--format=csv,noheader,nounits"]) or "").splitlines():
        cells = [c.strip() for c in line.split(",")]
        if len(cells) >= 4:
            with contextlib.suppress(ValueError):
                rows.append((cells[0], int(float(cells[1])), int(float(cells[2])), cells[3]))
    if not rows:
        hw.problems.append(
            (
                "nvidia-smi did not report a GPU; the NVIDIA driver may be broken.",
                "Reinstall the NVIDIA driver, reboot, then run nvidia-smi and "
                "companysearcher doctor",
            )
        )
        return hw
    hw.gpu, hw.vram_total_mb, hw.vram_free_mb, hw.driver = max(rows, key=lambda r: r[1])
    if match := re.search(r"CUDA Version:\s*([\d.]+)", _run([exe]) or ""):
        hw.cuda = match.group(1)
    old_cuda = hw.cuda is not None and _version(hw.cuda) < (12, 8)
    if _BLACKWELL.search(hw.gpu) and (_version(hw.driver) < (570,) or old_cuda):
        hw.problems.append(
            (
                f"{hw.gpu} (Blackwell) needs NVIDIA driver 570+ with CUDA 12.8+; found driver "
                f"{hw.driver}, CUDA {hw.cuda or 'unknown'}.",
                "Update the NVIDIA driver (NVIDIA App or nvidia.com/drivers), reboot, "
                "then run companysearcher doctor",
            )
        )
    return hw


# --- models and routing ----------------------------------------------------------------------


def _params(text: str | None) -> float | None:
    values = [
        float(n) / (1000 if unit.lower() == "m" else 1) for n, unit in _PARAMS.findall(text or "")
    ]
    return max(values) if values else None


def _quant(text: str | None) -> str | None:
    match = _QUANT.search(text or "")
    return match.group(1).upper() if match else None


def _bytes_per_param(quant: str | None) -> float:
    q = (quant or "Q4").upper()
    if q.startswith("IQ"):
        q = q[1:]
    if "32" in q:
        return 4.0
    if "16" in q:
        return 2.0
    if q in ("FP8", "INT8") or q.startswith("Q8"):
        return 1.07
    for prefix, value in (("Q6", 0.82), ("Q5", 0.7), ("Q4", 0.6), ("Q3", 0.48), ("Q2", 0.38)):
        if q.startswith(prefix):
            return value
    return 0.6


@dataclass(frozen=True)
class ModelInfo:
    name: str
    size_bytes: int | None = None
    params_b: float | None = None
    quant: str | None = None
    embedding: bool = False

    @property
    def weights_gb(self) -> float:
        if self.size_bytes:
            return self.size_bytes / 2**30
        return (self.params_b or 7.0) * _bytes_per_param(self.quant)

    @property
    def need_gb(self) -> float:
        return self.weights_gb * 1.1 + 0.5

    @property
    def billions(self) -> float:
        return self.params_b or self.weights_gb / 0.6


def _fits_gpu(model: ModelInfo, hw: Hardware) -> bool:
    return hw.vram_gb > 0 and model.need_gb <= hw.vram_gb * 0.95 - 0.3


def _fits_memory(model: ModelInfo, hw: Hardware) -> bool:
    return hw.ram_gb is None or model.need_gb <= hw.vram_gb + hw.ram_gb * 0.6


def _key(name: str) -> str:
    return name.strip().lower().removesuffix(":latest")


def _find(models: Iterable[ModelInfo], name: str) -> ModelInfo | None:
    target = _key(name)
    return next((m for m in models if _key(m.name) == target), None)


def _embed_rank(name: str) -> int:
    lowered = name.lower()
    return next(
        (i for i, pref in enumerate(_EMBED_PREFERENCE) if pref in lowered), len(_EMBED_PREFERENCE)
    )


@dataclass(frozen=True)
class Routes:
    fast: str
    writer: str
    proofreader: str
    embedding: str | None = None

    def for_task(self, task: LLMTask | str) -> str | None:
        return getattr(self, TASK_ROLES[LLMTask(task)])

    def used(self) -> list[str]:
        names = (self.writer, self.fast, self.proofreader, self.embedding)
        return list(dict.fromkeys(n for n in names if n))

    def describe(self) -> list[str]:
        return [
            f"extract/classify/score -> {self.fast}",
            f"draft/translate -> {self.writer}",
            f"proofread -> {self.proofreader}",
            f"embed -> {self.embedding or 'none'}",
        ]


def recommended_models(hw: Hardware) -> dict[str, str]:
    """Starting points for fix commands; the router uses whatever is installed."""
    if hw.vram_gb >= 14:
        chat = ("qwen3:14b", "qwen3:8b", "gemma3:12b")
    elif hw.vram_gb >= 7 or (hw.vram_gb == 0 and (hw.ram_gb or 0) >= 16):
        chat = ("qwen3:8b", "qwen3:4b", "gemma3:4b")
    else:
        chat = ("qwen3:4b", "qwen3:1.7b", "gemma3:4b")
    return {
        "writer": chat[0],
        "fast": chat[1],
        "proofreader": chat[2],
        "embedding": EMBEDDING_DEFAULT,
    }


def _ollama_install() -> str:
    if os.name == "nt":
        return "winget install Ollama.Ollama"
    if sys.platform == "darwin":
        return "brew install ollama"
    return "curl -fsSL https://ollama.com/install.sh | sh"


def install_command(runtime: str, models: Iterable[str]) -> str:
    names = list(dict.fromkeys(models))
    if runtime == "ollama":
        return " ; ".join(f"ollama pull {m}" for m in names)
    if runtime == "lmstudio":
        return " ; ".join(f"lms get {m.replace(':', '-')}" for m in names)
    if runtime == "gguf":
        return (
            f"Download a GGUF build of {', '.join(names)} and set COMPANYSEARCHER_GGUF_PATH to it"
        )
    pulls = " ; ".join(f"ollama pull {m}" for m in names)
    return f"Load {', '.join(names)} in {runtime}, or use Ollama: {_ollama_install()} ; {pulls}"


def start_command(runtime: str) -> str:
    start = {
        "ollama": "Start the Ollama app or run: ollama serve",
        "lmstudio": "lms server start",
        "llama.cpp": "llama-server -m <model.gguf> --host 127.0.0.1 --port 8080",
        "vllm": "vllm serve <model> --host 127.0.0.1 --port 8000",
        "jan": "Start Jan and enable its Local API Server on 127.0.0.1:1337",
    }.get(runtime, "Start the local model server")
    return f"{start} ; companysearcher doctor"


def route(
    models: list[ModelInfo],
    hw: Hardware,
    *,
    preferred: str | None = None,
    embedding: str | None = None,
    runtime: str = "ollama",
) -> Routes:
    """Assign installed local models to task roles based on the detected hardware."""
    usable = [m for m in models if not _SKIP.search(m.name) and not _is_cloud(m.name)]
    chat = [m for m in usable if not m.embedding]
    embedders = [m for m in usable if m.embedding]
    rec = recommended_models(hw)

    def fit(m: ModelInfo) -> tuple[bool, bool]:
        return _fits_gpu(m, hw), _fits_memory(m, hw)

    def writer_key(m: ModelInfo) -> tuple[Any, ...]:
        size = m.billions if _fits_gpu(m, hw) else -abs(m.billions - 8)
        return (*fit(m), size, bool(_MULTILINGUAL.search(m.name)), -m.need_gb)

    if preferred:
        match = _find(usable, preferred)
        if match is None:
            raise ModelUnavailableError(
                f"Model '{preferred}' (COMPANYSEARCHER_LLM_MODEL) is not installed in {runtime}.",
                install_command(runtime, [preferred]),
            )
        if match.embedding:
            raise ModelUnavailableError(
                f"'{preferred}' is an embedding model; COMPANYSEARCHER_LLM_MODEL needs a chat "
                "model.",
                install_command(runtime, [rec["writer"]]),
            )
        writer = fast = proofreader = match
    elif not chat:
        raise ModelUnavailableError(
            f"{runtime} is running but has no local chat model installed.",
            install_command(runtime, [rec["writer"], rec["fast"]]),
        )
    else:
        writer = max(chat, key=writer_key)
        fast = max(chat, key=lambda m: (*fit(m), -abs(m.billions - 8), -m.need_gb))
        others = [
            m
            for m in chat
            if m.name != writer.name
            and fit(m) >= fit(writer)
            and m.billions >= max(3.0, writer.billions * 0.5)
        ]
        proofreader = max(others, key=writer_key) if others else writer

    if embedding:
        chosen = _find(usable, embedding)
        if chosen is None:
            raise ModelUnavailableError(
                f"Embedding model '{embedding}' (COMPANYSEARCHER_EMBEDDING_MODEL) is not installed "
                f"in {runtime}.",
                install_command(runtime, [embedding]),
            )
        if not chosen.embedding and _key(chosen.name) in {
            _key(m.name) for m in (writer, fast, proofreader)
        }:
            raise ModelUnavailableError(
                "The embedding override selects the same model used for chat.",
                install_command(runtime, [rec["embedding"]]),
            )
        embed_name: str | None = chosen.name
    elif embedders:
        embed_name = min(embedders, key=lambda m: (_embed_rank(m.name), m.need_gb)).name
    else:
        embed_name = None
    selected = Routes(fast.name, writer.name, proofreader.name, embed_name)
    for item in usable:
        if item.name in selected.used() and not _fits_memory(item, hw):
            raise ModelUnavailableError(
                f"Model {item.name} requires about {item.need_gb:.1f} GB, exceeding "
                "the estimated usable GPU and system memory. Select a smaller model.",
                install_command(runtime, [rec["fast"]]),
            )
    return selected


# --- endpoint discovery ----------------------------------------------------------------------


@dataclass
class Probe:
    source: str
    root: str
    runtime: str
    kind: Literal["ollama", "openai"] | None = None
    version: str | None = None
    models: list[ModelInfo] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    api_key: str | None = None
    error: str | None = None

    def describe(self) -> str:
        where = f"{self.runtime} {self.root}"
        if self.source != self.runtime:
            where += f" [{self.source}]"
        if self.kind is None:
            return f"{where}: not running ({self.error or 'no answer'})"
        text = f"{where}: up{f' {self.version}' if self.version else ''}"
        text += f", {len(self.models)} local model(s)"
        if self.ignored:
            text += f", ignored cloud/remote: {', '.join(self.ignored)}"
        return text


@dataclass
class _Report:
    probes: list[Probe] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    gguf_files: list[Path] = field(default_factory=list)
    gguf_note: str | None = None


def _get_json(client: httpx.Client, path: str) -> Any:
    response = client.get(path)
    if response.status_code != 200:
        return None
    try:
        return response.json()
    except ValueError:
        return None


def _model_info(name: str, meta: dict[str, Any]) -> ModelInfo:
    details = meta.get("details") if isinstance(meta.get("details"), dict) else {}
    families = {str(details.get("family") or "").lower()}
    families.update(str(f).lower() for f in details.get("families") or [])
    size = meta.get("size")
    return ModelInfo(
        name=name,
        size_bytes=size if isinstance(size, int) and size > 0 else None,
        params_b=_params(str(details.get("parameter_size") or "")) or _params(name),
        quant=_quant(str(details.get("quantization_level") or "")) or _quant(name),
        embedding=bool(_EMBED.search(name) or families & _EMBED_FAMILIES),
    )


def _add_model(probe: Probe, name: str, meta: dict[str, Any]) -> None:
    if not name:
        return
    if _is_cloud(name, meta):
        probe.ignored.append(name)
    else:
        probe.models.append(_model_info(name, meta))


def _probe(source: str, root: str, api_key: str | None = None) -> Probe:
    runtime = PORT_RUNTIMES.get(urlsplit(root).port or 0, "openai-compatible")
    probe = Probe(source=source, root=root, runtime=runtime, api_key=api_key)
    try:
        with _http(root, PROBE_TIMEOUT, api_key) as client:
            version = _get_json(client, "/api/version")
            if isinstance(version, dict) and "version" in version:
                tags = _get_json(client, "/api/tags")
                if not isinstance(tags, dict):
                    probe.error = "Ollama answered but /api/tags failed"
                    return probe
                probe.kind, probe.runtime, probe.version = (
                    "ollama",
                    "ollama",
                    str(version["version"]),
                )
                for item in tags.get("models") or []:
                    if isinstance(item, dict):
                        _add_model(probe, str(item.get("name") or item.get("model") or ""), item)
                return probe
            listing = _get_json(client, "/v1/models")
            if not isinstance(listing, dict) or not isinstance(listing.get("data"), list):
                probe.error = "no Ollama or OpenAI-compatible API (redirects are refused)"
                return probe
            probe.kind = "openai"
            for item in listing["data"]:
                if not isinstance(item, dict):
                    continue
                owner = str(item.get("owned_by") or "").lower()
                probe.runtime = {"llamacpp": "llama.cpp", "vllm": "vllm"}.get(owner, probe.runtime)
                _add_model(probe, str(item.get("id") or ""), item)
    except httpx.HTTPError as exc:
        probe.error = type(exc).__name__
    except LLMConnectionError as exc:
        probe.error = exc.message
    return probe


def _openclaw_config_paths() -> list[Path]:
    if path := os.environ.get("OPENCLAW_CONFIG_PATH"):
        return [Path(path)]
    if state := os.environ.get("OPENCLAW_STATE_DIR"):
        return [Path(state) / "openclaw.json"]
    return [Path.home() / ".openclaw" / "openclaw.json"]


def _openclaw_providers() -> list[tuple[str, str, str | None]]:
    """Model providers configured in OpenClaw as (name, baseUrl, apiKey)."""
    found: list[tuple[str, str, str | None]] = []
    for path in _openclaw_config_paths():
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            # JSON5 (comments, unquoted keys): only the base URLs are needed.
            pattern = r"""["']?baseUrl["']?\s*:\s*["']([^"']+)["']"""
            found.extend(("openclaw", url, None) for url in re.findall(pattern, text))
            continue
        models = data.get("models") if isinstance(data, dict) else None
        providers = models.get("providers") if isinstance(models, dict) else None
        if not isinstance(providers, dict):
            continue
        for name, cfg in providers.items():
            if isinstance(cfg, dict) and isinstance(cfg.get("baseUrl"), str):
                key = cfg.get("apiKey")
                literal = isinstance(key, str) and bool(key) and "${" not in key
                found.append((str(name), cfg["baseUrl"], key if literal else None))
    return found


def _root_key(root: str) -> tuple[str, int, str]:
    parts = urlsplit(root)
    host = parts.hostname or ""
    host = "127.0.0.1" if host == "localhost" else host
    return host, parts.port or (443 if parts.scheme == "https" else 80), parts.path


def _candidate_endpoints(report: _Report) -> list[tuple[str, str, str | None]]:
    out: list[tuple[str, str, str | None]] = []
    seen: set[tuple[str, int, str]] = set()
    candidates = [(f"openclaw:{n}", url, key) for n, url, key in _openclaw_providers()]
    candidates += [(name, url, None) for name, url in DEFAULT_ENDPOINTS]
    for source, url, key in candidates:
        try:
            root = require_loopback(url)
        except ConfigError:
            try:
                parts = urlsplit(url)
                display = f"{parts.scheme}://{parts.hostname}" if parts.hostname else "invalid URL"
                if parts.path in ("/", "/v1"):
                    display += parts.path
            except ValueError:
                display = "invalid URL"
            report.ignored.append(f"{source} {display} (not loopback)")
            continue
        if _root_key(root) not in seen:
            seen.add(_root_key(root))
            out.append((source, root, key))
    return out


# --- clients -----------------------------------------------------------------------------------


def _clean(text: str) -> str:
    return _THINK.sub("", text or "").strip()


def _json_text(text: str) -> str:
    text = _clean(text)
    if match := _FENCE.match(text):
        text = match.group(1)
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if 0 <= start < end else text


def _summarize(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(map(str, e['loc'])) or 'root'}: {e['msg']}" for e in exc.errors()[:5]
    )


def _vectors(items: Any, runtime: str) -> list[list[float]]:
    try:
        return [[float(x) for x in item] for item in items]
    except (TypeError, ValueError) as exc:
        raise LLMConnectionError(
            f"{runtime} returned malformed embeddings.", "companysearcher doctor"
        ) from exc


class _LocalClient:
    """Shared complete/embed/healthcheck logic for every local runtime."""

    runtime = "local"
    base_url: str | None = None

    def __init__(self, models: list[ModelInfo], routes: Routes, hardware: Hardware) -> None:
        self.infos = {m.name: m for m in models}
        self.models = list(self.infos)
        self.routes = routes
        self.hardware = hardware
        self.retries = STRUCTURED_RETRIES
        self.can_embed = routes.embedding is not None

    def _chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int | None,
        schema: dict[str, Any] | None,
    ) -> str:
        raise NotImplementedError

    def _embed(self, model: str, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError

    def _list(self) -> list[str]:
        raise NotImplementedError

    def close(self) -> None:
        return None

    def complete(
        self,
        task: LLMTask,
        system: str,
        user: str,
        *,
        schema: type[BaseModel] | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> str | BaseModel:
        task = LLMTask(task)
        model = self.routes.for_task(task)
        if task is LLMTask.embed or model is None:
            raise ValueError("Use embed() for embeddings.")
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        if schema is None:
            return _clean(self._chat(model, messages, temperature, max_tokens, None))
        json_schema = schema.model_json_schema()
        messages[0]["content"] = (
            f"{system}\n\nReply with a single JSON object and nothing else. It must match this "
            f"JSON schema:\n{json.dumps(json_schema, ensure_ascii=False)}"
        )
        problem = ""
        for attempt in range(self.retries + 1):
            heat = temperature if attempt == 0 else min(temperature, 0.1)
            raw = self._chat(model, messages, heat, max_tokens, json_schema)
            try:
                return schema.model_validate_json(_json_text(raw))
            except ValidationError as exc:
                problem = _summarize(exc)
            messages = [
                *messages,
                {"role": "assistant", "content": raw[:4000]},
                {
                    "role": "user",
                    "content": f"That reply did not match the schema ({problem}). "
                    "Reply again with only the corrected JSON object.",
                },
            ]
        raise CompanySearcherError(
            f"Local model '{model}' ({self.runtime}) returned invalid {schema.__name__} output for "
            f"the {task} task after {self.retries + 1} attempts: {problem}",
            "Set COMPANYSEARCHER_LLM_MODEL to a larger local instruct model (for example "
            f"{recommended_models(self.hardware)['writer']}), then run companysearcher doctor",
        )

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        if not self.routes.embedding:
            raise ModelUnavailableError(
                f"No local embedding model is available in {self.runtime}.",
                install_command(self.runtime, [EMBEDDING_DEFAULT]),
            )
        vectors = self._embed(self.routes.embedding, list(texts))
        if len(vectors) != len(texts):
            raise LLMConnectionError(
                f"{self.runtime} returned {len(vectors)} embeddings for {len(texts)} texts.",
                "companysearcher doctor",
            )
        return vectors

    def healthcheck(self) -> LLMStatus:
        status = {"runtime": self.runtime, "base_url": self.base_url}
        try:
            available = self._list()
        except CompanySearcherError as exc:
            return LLMStatus(ok=False, models=self.models, message=str(exc), **status)
        keys = {_key(n) for n in available}
        missing = [m for m in self.routes.used() if _key(m) not in keys]
        if missing:
            message = (
                f"Missing models: {', '.join(missing)}. "
                f"Fix: {install_command(self.runtime, missing)}"
            )
            return LLMStatus(ok=False, models=available, message=message, **status)
        message = "; ".join(self.routes.describe())
        return LLMStatus(ok=True, models=available, message=message, **status)


class _HTTPClient(_LocalClient):
    def __init__(
        self,
        runtime: str,
        base_url: str,
        models: list[ModelInfo],
        routes: Routes,
        hardware: Hardware,
        api_key: str | None = None,
    ) -> None:
        super().__init__(models, routes, hardware)
        self.runtime = runtime
        self.base_url = require_loopback(base_url)
        self._http = _http(self.base_url, REQUEST_TIMEOUT, api_key)
        self._schema_ok = True

    def close(self) -> None:
        self._http.close()

    def _send(self, method: str, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
        try:
            return self._http.request(method, path, json=body)
        except httpx.HTTPError as exc:
            raise LLMConnectionError(
                f"{self.runtime} at {self.base_url} is not reachable ({type(exc).__name__}).",
                start_command(self.runtime),
            ) from exc

    def _json(self, response: httpx.Response, model: str | None) -> dict[str, Any]:
        if response.is_redirect:
            raise LLMConnectionError(
                f"{self.runtime} at {self.base_url} answered with a redirect; redirects are "
                "refused so inference stays local.",
                "Point COMPANYSEARCHER_LLM_BASE_URL directly at the local server",
            )
        if response.status_code == 404 and model:
            raise ModelUnavailableError(
                f"Model '{model}' is not available in {self.runtime}.",
                install_command(self.runtime, [model]),
            )
        if response.status_code >= 400:
            raise LLMConnectionError(
                f"{self.runtime} returned HTTP {response.status_code}.",
                "companysearcher doctor",
            )
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise LLMConnectionError(
                f"{self.runtime} returned invalid JSON.", "companysearcher doctor"
            )
        return data


class OllamaClient(_HTTPClient):
    def __init__(
        self,
        base_url: str,
        models: list[ModelInfo],
        routes: Routes,
        hardware: Hardware,
        api_key: str | None = None,
    ) -> None:
        super().__init__("ollama", base_url, models, routes, hardware, api_key)

    def _chat(self, model, messages, temperature, max_tokens, schema) -> str:
        options: dict[str, Any] = {"temperature": temperature, "num_ctx": NUM_CTX}
        if max_tokens:
            options["num_predict"] = max_tokens
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": options,
        }
        if schema is not None:
            body["format"] = schema if self._schema_ok else "json"
        response = self._send("POST", "/api/chat", body)
        if response.status_code == 400 and schema is not None and self._schema_ok:
            # Older Ollama versions only understand format="json".
            self._schema_ok = False
            body["format"] = "json"
            response = self._send("POST", "/api/chat", body)
        message = self._json(response, model).get("message")
        return str((message if isinstance(message, dict) else {}).get("content") or "")

    def _embed(self, model: str, texts: list[str]) -> list[list[float]]:
        data = self._json(self._send("POST", "/api/embed", {"model": model, "input": texts}), model)
        return _vectors(data.get("embeddings") or [], self.runtime)

    def _list(self) -> list[str]:
        data = self._json(self._send("GET", "/api/tags"), None)
        return [str(m.get("name")) for m in data.get("models") or [] if isinstance(m, dict)]


class OpenAICompatibleClient(_HTTPClient):
    """LM Studio, llama.cpp server, Jan, vLLM or any other local OpenAI-style server."""

    def _chat(self, model, messages, temperature, max_tokens, schema) -> str:
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "stream": False,
        }
        if max_tokens:
            body["max_tokens"] = max_tokens
        if schema is not None and self._schema_ok:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "response", "schema": schema},
            }
        response = self._send("POST", "/v1/chat/completions", body)
        if response.status_code in (400, 422) and "response_format" in body:
            # Server without json_schema support: rely on the prompt plus validation and retry.
            self._schema_ok = False
            del body["response_format"]
            response = self._send("POST", "/v1/chat/completions", body)
        choices = self._json(response, model).get("choices") or [{}]
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        return str((message if isinstance(message, dict) else {}).get("content") or "")

    def _embed(self, model: str, texts: list[str]) -> list[list[float]]:
        body = {"model": model, "input": texts}
        data = self._json(self._send("POST", "/v1/embeddings", body), model).get("data") or []
        items = sorted((d for d in data if isinstance(d, dict)), key=lambda d: d.get("index", 0))
        return _vectors([d.get("embedding") for d in items], self.runtime)

    def _list(self) -> list[str]:
        data = self._json(self._send("GET", "/v1/models"), None)
        return [str(m.get("id")) for m in data.get("data") or [] if isinstance(m, dict)]


def _llama_available() -> bool:
    return importlib.util.find_spec("llama_cpp") is not None


def _new_llama(path: Path, *, embedding: bool, n_gpu_layers: int) -> Any:
    from llama_cpp import Llama

    return Llama(
        model_path=str(path),
        n_ctx=NUM_CTX,
        n_gpu_layers=n_gpu_layers,
        embedding=embedding,
        verbose=False,
    )


class GGUFClient(_LocalClient):
    """In-process fallback through llama-cpp-python when no local server is running."""

    runtime = "gguf"

    def __init__(
        self, files: dict[str, Path], models: list[ModelInfo], routes: Routes, hardware: Hardware
    ) -> None:
        super().__init__(models, routes, hardware)
        self.files = files
        self._loaded: dict[tuple[str, bool], Any] = {}
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            self._loaded.clear()

    def _load(self, name: str, embedding: bool = False) -> Any:
        key = (name, embedding)
        if key not in self._loaded:
            self._loaded.clear()
            layers = -1 if _fits_gpu(self.infos[name], self.hardware) else 0
            try:
                self._loaded[key] = _new_llama(
                    self.files[name], embedding=embedding, n_gpu_layers=layers
                )
            except Exception as exc:
                raise ModelUnavailableError(
                    f"Could not load GGUF model {self.files[name]}: {exc}",
                    f'"{sys.executable}" -m pip install --upgrade llama-cpp-python',
                ) from exc
        return self._loaded[key]

    def _chat(self, model, messages, temperature, max_tokens, schema) -> str:
        kwargs: dict[str, Any] = {
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if schema is not None:
            kwargs["response_format"] = {"type": "json_object", "schema": schema}
        with self._lock:
            out = self._load(model).create_chat_completion(**kwargs)
        return str(out["choices"][0]["message"].get("content") or "")

    def _embed(self, model: str, texts: list[str]) -> list[list[float]]:
        with self._lock:
            out = self._load(model, embedding=True).create_embedding(texts)
        items = sorted(out["data"], key=lambda d: d.get("index", 0))
        return _vectors([d["embedding"] for d in items], self.runtime)

    def _list(self) -> list[str]:
        return [name for name, path in self.files.items() if path.is_file()]


def _gguf_dirs() -> list[Path]:
    home = Path.home()
    return [
        data_dir() / "models",
        home / ".lmstudio" / "models",
        home / ".cache" / "lm-studio" / "models",
    ]


def _gguf_files(configured: str | None) -> list[Path]:
    roots = [Path(configured).expanduser()] if configured else _gguf_dirs()
    found: list[Path] = []
    for root in roots:
        try:
            if root.is_file():
                candidates = [root] if root.suffix.lower() == ".gguf" else []
            elif root.is_dir():
                candidates = sorted(root.rglob("*.gguf"))
            else:
                continue
        except OSError:
            continue
        for path in candidates:
            name = path.name.lower()
            shard = re.search(r"-(\d{5})-of-\d{5}\.gguf$", name)
            if "mmproj" not in name and (not shard or shard.group(1) == "00001"):
                found.append(path)
    return found


def _gguf_client(settings: Settings, hw: Hardware, report: _Report) -> GGUFClient | None:
    if settings.llm_base_url and not settings.gguf_path:
        return None
    files = _gguf_files(settings.gguf_path)
    report.gguf_files = files
    if not files:
        if settings.gguf_path:
            report.gguf_note = f"No .gguf file found at {settings.gguf_path}."
        return None
    if not _llama_available():
        report.gguf_note = f"Found {len(files)} GGUF file(s) but llama-cpp-python is not installed."
        return None
    paths: dict[str, Path] = {}
    infos: list[ModelInfo] = []
    for path in files:
        if path.name in paths:
            continue
        try:
            size: int | None = path.stat().st_size
        except OSError:
            size = None
        paths[path.name] = path
        embedding = bool(_EMBED.search(path.name))
        infos.append(ModelInfo(path.name, size, _params(path.name), _quant(path.name), embedding))
    try:
        routes = route(
            infos,
            hw,
            runtime="gguf",
            preferred=settings.llm_model,
            embedding=settings.embedding_model,
        )
    except ModelUnavailableError as exc:
        report.gguf_note = exc.message
        return None
    return GGUFClient(paths, infos, routes, hw)


def _no_runtime(settings: Settings, hw: Hardware, report: _Report) -> LLMConnectionError:
    rec = recommended_models(hw)
    pulls = " ; ".join(f"ollama pull {rec[r]}" for r in ("writer", "fast", "embedding"))
    pip = f'"{sys.executable}" -m pip install llama-cpp-python'
    if settings.gguf_path and report.gguf_note:
        fix = (
            pip
            if "llama-cpp-python" in report.gguf_note
            else install_command("gguf", [rec["writer"]])
        )
        return LLMConnectionError(
            "No local LLM server answered and the GGUF fallback is unavailable: "
            f"{report.gguf_note}",
            fix,
        )
    if settings.llm_base_url:
        root = require_loopback(settings.llm_base_url)
        runtime = PORT_RUNTIMES.get(urlsplit(root).port or 0, "openai-compatible")
        return LLMConnectionError(
            f"No local LLM server answered at {root} (COMPANYSEARCHER_LLM_BASE_URL).",
            start_command(runtime),
        )
    if _tool("ollama"):
        return LLMConnectionError(
            "Ollama is installed but not running on 127.0.0.1:11434.", start_command("ollama")
        )
    if _tool("lms"):
        return LLMConnectionError(
            "LM Studio is installed but its local server is not running.",
            start_command("lmstudio"),
        )
    message = (
        "No local LLM server detected on loopback (Ollama 11434, LM Studio 1234, llama.cpp 8080, "
        "vLLM 8000, Jan 1337)."
    )
    if report.gguf_note:
        message += f" {report.gguf_note} Alternative: {pip}"
    return LLMConnectionError(message, f"{_ollama_install()} ; {pulls} ; companysearcher doctor")


def _discover(
    settings: Settings, hw: Hardware, report: _Report, *, probe_all: bool = False
) -> _LocalClient:
    for name in (settings.llm_model, settings.embedding_model):
        if name and _is_cloud(name):
            raise ConfigError(
                f"'{name}' is a cloud-hosted model; CompanySearcher only uses local models.",
                "Set COMPANYSEARCHER_LLM_MODEL and COMPANYSEARCHER_EMBEDDING_MODEL to local "
                f"models, for example {recommended_models(hw)['writer']} and {EMBEDDING_DEFAULT}",
            )
    if settings.llm_base_url:
        configured = require_loopback(settings.llm_base_url)
        endpoints = [("COMPANYSEARCHER_LLM_BASE_URL", configured, None)]
    else:
        endpoints = _candidate_endpoints(report)

    def run(endpoint: tuple[str, str, str | None]) -> Probe:
        probe = _probe(*endpoint)
        report.probes.append(probe)
        return probe

    probes: Iterable[Probe] = [run(e) for e in endpoints] if probe_all else map(run, endpoints)
    model_error: ModelUnavailableError | None = None
    for probe in probes:
        if probe.kind is None:
            continue
        try:
            routes = route(
                probe.models,
                hw,
                preferred=settings.llm_model,
                embedding=settings.embedding_model,
                runtime=probe.runtime,
            )
        except ModelUnavailableError as exc:
            model_error = model_error or exc
            continue
        if probe.kind == "ollama":
            return OllamaClient(probe.root, probe.models, routes, hw, probe.api_key)
        return OpenAICompatibleClient(
            probe.runtime, probe.root, probe.models, routes, hw, probe.api_key
        )
    if client := _gguf_client(settings, hw, report):
        return client
    if model_error:
        raise model_error
    raise _no_runtime(settings, hw, report)


def discover() -> LLMClient:
    """Return a client for the first usable local runtime, or raise with a fix command."""
    return _discover(get_settings(), probe_hardware(), _Report())


@contextlib.contextmanager
def local_client(
    enabled: bool = True, existing: LLMClient | None = None
) -> Iterator[LLMClient | None]:
    """Dispose clients owned by this operation, but not an enclosing scheduled scan's client."""
    if not enabled or existing is not None:
        yield existing if enabled else None
        return
    client = discover()
    try:
        yield client
    finally:
        if isinstance(client, _LocalClient):
            client.close()


def _placement(info: ModelInfo | None, hw: Hardware) -> str:
    if info is None:
        return ""
    if _fits_gpu(info, hw):
        return f" (GPU, ~{info.need_gb:.1f} GB)"
    if hw.vram_gb:
        return f" (~{info.need_gb:.1f} GB exceeds VRAM: partial CPU offload, slow)"
    return f" (CPU, ~{info.need_gb:.1f} GB)"


def _describe_client(
    client: _LocalClient, hw: Hardware, lines: list[str], fixes: list[str]
) -> None:
    rec = recommended_models(hw)
    where = f" at {client.base_url}" if client.base_url else ""
    lines.append(f"Inference: OK via {client.runtime}{where}")
    lines.append("Models: " + (", ".join(client.models) or "none"))
    lines.append("Roles:")
    r = client.routes
    for label, model in (
        ("extract/classify/score", r.fast),
        ("draft/translate", r.writer),
        ("proofread", r.proofreader),
        ("embed", r.embedding),
    ):
        placement = _placement(client.infos.get(model), hw) if model else ""
        lines.append(f"  {label} -> {model or 'none'}{placement}")
    if not client.can_embed:
        lines.append(
            "Warning: no local embedding model, semantic matching is off (can_embed=False)."
        )
        fixes.append(install_command(client.runtime, [rec["embedding"]]))
    writer = client.infos.get(r.writer)
    if writer and hw.vram_gb and not _fits_gpu(writer, hw):
        lines.append(f"Warning: {r.writer} does not fit in VRAM and will be slow.")
        if _key(rec["writer"]) != _key(r.writer):
            fixes.append(f"Optional: {install_command(client.runtime, [rec['writer']])}")
    if r.writer == r.proofreader and client.runtime in ("ollama", "lmstudio"):
        lines.append("Note: proofreading reuses the drafting model; a second model is better.")
        fixes.append(f"Optional: {install_command(client.runtime, [rec['proofreader']])}")


def _diagnose(lines: list[str], fixes: list[str]) -> None:
    try:
        hw = probe_hardware()
    except Exception as exc:
        hw = Hardware()
        lines.append(f"Hardware probe failed: {type(exc).__name__}: {exc}")
    lines.extend(hw.describe())
    for problem, fix in hw.problems:
        lines.append(f"Warning: {problem}")
        if fix:
            fixes.append(fix)
    rec = recommended_models(hw)
    lines.append("Recommended for this hardware: " + ", ".join(f"{k} {v}" for k, v in rec.items()))
    report = _Report()
    client: _LocalClient | None = None
    error: Exception | None = None
    try:
        client = _discover(get_settings(), hw, report, probe_all=True)
    except Exception as exc:
        error = exc
    if report.probes or report.ignored:
        lines.append("Endpoints:")
        lines.extend(f"  {p.describe()}" for p in report.probes)
        lines.extend(f"  ignored {item}" for item in report.ignored)
    if report.gguf_files or report.gguf_note:
        note = f"; {report.gguf_note}" if report.gguf_note else ""
        lines.append(f"GGUF fallback: {len(report.gguf_files)} file(s){note}")
        if "llama-cpp-python" in note:
            fixes.append(f'"{sys.executable}" -m pip install llama-cpp-python')
    if client is None:
        if isinstance(error, CompanySearcherError):
            lines.append(f"Inference: UNAVAILABLE. {error.message}")
            if error.fix_command:
                fixes.append(error.fix_command)
        else:
            lines.append(f"Inference: UNAVAILABLE. {type(error).__name__}: {error}")
            fixes.append("Check the COMPANYSEARCHER_* settings, then run companysearcher doctor")
        return
    try:
        _describe_client(client, hw, lines, fixes)
    finally:
        client.close()


def diagnostics() -> str:
    """Human-readable inference report with fix commands. Never raises."""
    lines = ["Local inference (loopback only; cloud models, proxies and redirects are refused)"]
    fixes: list[str] = []
    try:
        _diagnose(lines, fixes)
    except Exception as exc:
        lines.append(f"Diagnostics failed: {type(exc).__name__}: {exc}")
    if fixes:
        lines.append("Fixes:")
        lines.extend(f"  - {fix}" for fix in dict.fromkeys(fixes))
    return "\n".join(lines)
