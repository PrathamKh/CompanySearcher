import json

import httpx
import pytest
import respx
from pydantic import BaseModel

from companysearcher import config
from companysearcher.domain import LLMTask
from companysearcher.errors import (
    CompanySearcherError,
    ConfigError,
    LLMConnectionError,
    ModelUnavailableError,
)
from companysearcher.interfaces import LLMClient
from companysearcher.llm import runtime as rt

OLLAMA = "http://127.0.0.1:11434"
REAL_PROBE = rt.probe_hardware
REAL_OPENCLAW_PATHS = rt._openclaw_config_paths


class Role(BaseModel):
    title: str
    years: int


def rtx5080() -> rt.Hardware:
    return rt.Hardware(
        gpu="NVIDIA GeForce RTX 5080 Laptop GPU",
        vram_total_mb=16303,
        vram_free_mb=15100,
        driver="576.02",
        cuda="12.9",
        ram_total_mb=32768,
        ram_free_mb=20480,
    )


def t1200() -> rt.Hardware:
    return rt.Hardware(
        gpu="NVIDIA T1200 Laptop GPU",
        vram_total_mb=4096,
        vram_free_mb=3900,
        driver="538.15",
        cuda="12.2",
        ram_total_mb=32479,
        ram_free_mb=16000,
    )


def tag(name, gb, params, family="qwen3", quant="Q4_K_M", **extra):
    details = {
        "family": family,
        "families": [family],
        "parameter_size": params,
        "quantization_level": quant,
    }
    return {"name": name, "model": name, "size": int(gb * 2**30), "details": details, **extra}


QWEN14 = tag("qwen3:14b", 9.3, "14.8B")
QWEN8 = tag("qwen3:8b", 5.2, "8.2B")
QWEN4 = tag("qwen3:4b", 2.5, "4.0B")
GEMMA12 = tag("gemma3:12b", 8.1, "12.2B", "gemma3")
BGE = tag("bge-m3:latest", 1.2, "566.70M", "bert", "F16")
CLOUD = tag(
    "gpt-oss:120b-cloud",
    0.0000004,
    "116.8B",
    "gptoss",
    remote_host="https://ollama.com:443",
    remote_model="gpt-oss:120b",
)


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for var in ("LLM_BASE_URL", "LLM_MODEL", "EMBEDDING_MODEL", "GGUF_PATH"):
        monkeypatch.delenv(f"COMPANYSEARCHER_{var}", raising=False)
    monkeypatch.setattr(rt, "probe_hardware", rtx5080)
    monkeypatch.setattr(rt, "_openclaw_config_paths", lambda: [])
    monkeypatch.setattr(rt, "_gguf_dirs", lambda: [])
    monkeypatch.setattr(rt, "_llama_available", lambda: False)
    monkeypatch.setattr(rt, "_tool", lambda name: None)
    config.get_settings.cache_clear()
    yield
    config.get_settings.cache_clear()


@pytest.fixture
def http():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def configure(monkeypatch, **values):
    for key, value in values.items():
        monkeypatch.setenv(f"COMPANYSEARCHER_{key.upper()}", str(value))
    config.get_settings.cache_clear()


def offline(mock):
    """Refuse every request not matched by an earlier route (respx matches in order)."""
    mock.route().mock(side_effect=httpx.ConnectError("connection refused"))


def serve_ollama(mock, *models, version="0.12.6"):
    mock.get(f"{OLLAMA}/api/version").respond(json={"version": version})
    return mock.get(f"{OLLAMA}/api/tags").respond(json={"models": list(models)})


def chat_reply(content):
    message = {"role": "assistant", "content": content}
    return httpx.Response(200, json={"model": "m", "message": message, "done": True})


def body(call):
    return json.loads(call.request.content)


def hosts(mock):
    return {c.request.url.host for c in mock.calls}


# --- discovery and routing ---------------------------------------------------------------------


def test_discovers_ollama_routes_roles_and_ignores_cloud_models(http):
    serve_ollama(http, QWEN14, QWEN8, GEMMA12, BGE, CLOUD)
    offline(http)

    client = rt.discover()

    assert isinstance(client, rt.OllamaClient)
    assert isinstance(client, LLMClient)
    assert client.base_url == OLLAMA
    assert client.routes == rt.Routes(
        fast="qwen3:8b", writer="qwen3:14b", proofreader="gemma3:12b", embedding="bge-m3:latest"
    )
    assert client.routes.for_task(LLMTask.extract) == "qwen3:8b"
    assert client.routes.for_task(LLMTask.translate) == "qwen3:14b"
    assert "gpt-oss:120b-cloud" not in client.models
    assert client.can_embed is True
    assert hosts(http) == {"127.0.0.1"}


def test_router_respects_small_gpu_and_cpu_only_hardware():
    models = [rt._model_info(t["name"], t) for t in (QWEN14, QWEN8, QWEN4, BGE)]

    small = rt.route(models, t1200())
    assert (small.writer, small.fast, small.proofreader) == ("qwen3:4b",) * 3
    assert small.embedding == "bge-m3:latest"

    cpu = rt.route(models, rt.Hardware(ram_total_mb=16384))
    assert cpu.writer == "qwen3:8b"

    assert rt.recommended_models(t1200())["writer"] == "qwen3:4b"
    assert rt.recommended_models(rtx5080()) == {
        "writer": "qwen3:14b",
        "fast": "qwen3:8b",
        "proofreader": "gemma3:12b",
        "embedding": "bge-m3",
    }


def test_llm_model_setting_pins_every_chat_role(http, monkeypatch):
    configure(monkeypatch, llm_model="qwen3:8b", embedding_model="bge-m3")
    serve_ollama(http, QWEN14, QWEN8, BGE)
    offline(http)

    routes = rt.discover().routes

    assert (routes.fast, routes.writer, routes.proofreader) == ("qwen3:8b",) * 3
    assert routes.embedding == "bge-m3:latest"


def test_missing_configured_models_raise_pull_commands(http, monkeypatch):
    serve_ollama(http, QWEN14, BGE)
    offline(http)

    configure(monkeypatch, llm_model="mistral-nemo")
    with pytest.raises(ModelUnavailableError) as err:
        rt.discover()
    assert err.value.fix_command == "ollama pull mistral-nemo"

    configure(monkeypatch, llm_model="qwen3:14b", embedding_model="nomic-embed-text")
    with pytest.raises(ModelUnavailableError) as err:
        rt.discover()
    assert err.value.fix_command == "ollama pull nomic-embed-text"


def test_runtime_without_chat_models_lists_every_pull(http):
    serve_ollama(http, BGE)
    offline(http)

    with pytest.raises(ModelUnavailableError) as err:
        rt.discover()

    assert isinstance(err.value, CompanySearcherError)
    assert "no local chat model" in err.value.message
    assert err.value.fix_command == "ollama pull qwen3:14b ; ollama pull qwen3:8b"


def test_no_runtime_raises_install_and_pull_fix(http):
    offline(http)

    with pytest.raises(LLMConnectionError) as err:
        rt.discover()

    fix = err.value.fix_command
    assert "No local LLM server detected" in err.value.message
    assert "ollama pull qwen3:14b" in fix and "ollama pull bge-m3" in fix
    assert fix.endswith("companysearcher doctor")
    assert hosts(http) == {"127.0.0.1"}
    assert {c.request.url.port for c in http.calls} == {11434, 1234, 8080, 8000, 1337}


def test_installed_but_stopped_ollama_suggests_starting_it(http, monkeypatch):
    monkeypatch.setattr(rt, "_tool", lambda name: "ollama.exe" if name == "ollama" else None)
    offline(http)

    with pytest.raises(LLMConnectionError) as err:
        rt.discover()

    assert "not running" in err.value.message
    assert "ollama serve" in err.value.fix_command


def test_configured_endpoint_down_suggests_starting_that_server(http, monkeypatch):
    configure(monkeypatch, llm_base_url="http://127.0.0.1:1234")
    offline(http)

    with pytest.raises(LLMConnectionError) as err:
        rt.discover()

    assert err.value.fix_command.startswith("lms server start")
    assert {c.request.url.port for c in http.calls} == {1234}


# --- local-only guarantees ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.1.5:11434",
        "https://api.openai.com/v1",
        "http://127.0.0.1@evil.example:11434",
        "http://localhost.evil.example:8080",
        "http://0.0.0.0:11434",
        "ftp://127.0.0.1:21",
        "http://127.0.0.1:11434/?next=https://evil.example",
    ],
)
def test_non_loopback_endpoints_are_rejected_before_any_request(url, http, monkeypatch):
    configure(monkeypatch, llm_base_url=url)

    with pytest.raises(ConfigError) as err:
        rt.discover()

    assert "loopback" in err.value.message
    assert err.value.fix_command
    assert not http.calls


def test_require_loopback_normalizes_local_urls():
    assert rt.require_loopback("http://127.0.0.1:11434/") == "http://127.0.0.1:11434"
    assert rt.require_loopback("localhost:1234/v1") == "http://localhost:1234"
    assert rt.require_loopback("http://[::1]:8080/v1/") == "http://[::1]:8080"


def test_cloud_models_are_recognized():
    cloud = (
        "gpt-4o",
        "gpt-5-mini",
        "o3-mini",
        "claude-3-5-sonnet-latest",
        "gemini-2.5-pro",
        "openrouter/meta-llama/llama-3-70b",
        "gpt-oss:120b-cloud",
        "qwen3-coder:480b-cloud",
        "text-embedding-3-small",
    )
    local = (
        "gpt-oss:20b",
        "openai/gpt-oss-20b",
        "gemma3:12b",
        "qwen3:14b",
        "bge-m3",
        "text-embedding-nomic-embed-text-v1.5",
        "llama3.1:8b",
    )
    assert all(rt._is_cloud(name) for name in cloud)
    assert not any(rt._is_cloud(name) for name in local)
    assert rt._is_cloud("qwen3:14b", {"remote_host": "https://ollama.com:443"})


def test_cloud_model_setting_is_refused(http, monkeypatch):
    configure(monkeypatch, llm_model="gpt-4o")

    with pytest.raises(ConfigError):
        rt.discover()

    assert not http.calls


def test_redirects_are_refused(http):
    serve_ollama(http, QWEN8)
    chat = http.post(f"{OLLAMA}/api/chat").respond(
        307, headers={"Location": "https://api.example.com/chat"}
    )
    offline(http)
    client = rt.discover()

    with pytest.raises(LLMConnectionError, match="redirect"):
        client.complete(LLMTask.draft, "s", "u")

    assert chat.call_count == 1
    assert hosts(http) == {"127.0.0.1"}


def test_probe_treats_redirecting_endpoint_as_down(http):
    elsewhere = {"Location": "https://ollama.com/"}
    http.get(f"{OLLAMA}/api/version").respond(302, headers=elsewhere)
    http.get(f"{OLLAMA}/v1/models").respond(302, headers=elsewhere)
    offline(http)

    with pytest.raises(LLMConnectionError):
        rt.discover()

    assert hosts(http) == {"127.0.0.1"}


def test_proxy_environment_is_ignored(http, monkeypatch):
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(var, "http://proxy.invalid:3128")
    serve_ollama(http, QWEN8)
    offline(http)

    client = rt.discover()

    assert client._http.trust_env is False
    assert client._http.follow_redirects is False
    assert client.healthcheck().ok is True
    assert hosts(http) == {"127.0.0.1"}


def test_request_guard_blocks_non_loopback_hosts():
    rt._guard(httpx.Request("GET", "http://[::1]:11434/api/tags"))
    rt._guard(httpx.Request("GET", "http://localhost:1234/v1/models"))
    with pytest.raises(LLMConnectionError):
        rt._guard(httpx.Request("GET", "https://api.openai.com/v1/models"))


# --- generation, structured output and embeddings -------------------------------------------


def test_structured_output_is_validated_and_retried(http):
    serve_ollama(http, QWEN14, QWEN8)
    chat = http.post(f"{OLLAMA}/api/chat").mock(
        side_effect=[
            chat_reply("<think>plan</think>not json"),
            chat_reply('```json\n{"title": "Dev"}\n```'),
            chat_reply('<think>ok</think>{"title": "Dev", "years": 3}'),
        ]
    )
    offline(http)

    result = rt.discover().complete(LLMTask.draft, "sys", "user", schema=Role)

    assert result == Role(title="Dev", years=3)
    assert chat.call_count == 3
    first, last = body(chat.calls[0]), body(chat.calls[2])
    assert first["model"] == "qwen3:14b"
    assert first["format"] == Role.model_json_schema()
    assert first["stream"] is False and first["options"]["num_ctx"] == rt.NUM_CTX
    assert "JSON schema" in first["messages"][0]["content"]
    assert len(last["messages"]) == 6
    assert "years" in last["messages"][-1]["content"]


def test_structured_output_gives_up_with_fix(http):
    serve_ollama(http, QWEN8)
    http.post(f"{OLLAMA}/api/chat").mock(return_value=chat_reply("sorry, no JSON"))
    offline(http)

    with pytest.raises(CompanySearcherError) as err:
        rt.discover().complete(LLMTask.extract, "s", "u", schema=Role)

    assert "after 3 attempts" in err.value.message
    assert "COMPANYSEARCHER_LLM_MODEL" in err.value.fix_command


def test_old_ollama_falls_back_to_json_mode(http):
    serve_ollama(http, QWEN8)
    chat = http.post(f"{OLLAMA}/api/chat").mock(
        side_effect=[
            httpx.Response(400, json={"error": "invalid format"}),
            chat_reply('{"title": "A", "years": 1}'),
        ]
    )
    offline(http)

    assert rt.discover().complete(LLMTask.extract, "s", "u", schema=Role) == Role(
        title="A", years=1
    )
    assert body(chat.calls[1])["format"] == "json"


def test_plain_completion_strips_reasoning(http):
    serve_ollama(http, QWEN8)
    chat = http.post(f"{OLLAMA}/api/chat").mock(return_value=chat_reply("<think>x</think>\nHello"))
    offline(http)
    client = rt.discover()

    assert client.complete(LLMTask.proofread, "s", "u", max_tokens=50) == "Hello"
    sent = body(chat.calls[0])
    assert "format" not in sent and sent["options"]["num_predict"] == 50
    with pytest.raises(ValueError):
        client.complete(LLMTask.embed, "s", "u")


def test_generation_errors_carry_fix_commands(http):
    serve_ollama(http, QWEN8)
    chat = http.post(f"{OLLAMA}/api/chat").respond(404, json={"error": "model not found"})
    offline(http)
    client = rt.discover()

    with pytest.raises(ModelUnavailableError) as err:
        client.complete(LLMTask.extract, "s", "u")
    assert err.value.fix_command == "ollama pull qwen3:8b"

    chat.mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(LLMConnectionError) as err:
        client.complete(LLMTask.extract, "s", "u")
    assert "ollama serve" in err.value.fix_command


def test_ollama_embeddings(http):
    serve_ollama(http, QWEN8, BGE)
    embed = http.post(f"{OLLAMA}/api/embed").respond(json={"embeddings": [[0.1, 0.2], [0.3, 0.4]]})
    offline(http)
    client = rt.discover()

    assert client.can_embed is True
    assert client.embed(["a", "b"]) == [[0.1, 0.2], [0.3, 0.4]]
    assert client.embed([]) == []
    assert body(embed.calls.last) == {"model": "bge-m3:latest", "input": ["a", "b"]}


def test_client_without_embedding_model_exposes_can_embed_false(http):
    serve_ollama(http, QWEN8)
    offline(http)
    client = rt.discover()

    assert client.can_embed is False
    assert getattr(client, "can_embed", True) is False
    with pytest.raises(ModelUnavailableError) as err:
        client.embed(["a"])
    assert err.value.fix_command == "ollama pull bge-m3"


def test_openai_compatible_server_with_schema_and_embeddings(http, monkeypatch):
    lmstudio = "http://localhost:1234"
    configure(monkeypatch, llm_base_url=f"{lmstudio}/v1")
    http.get(f"{lmstudio}/api/version").respond(404, json={"error": "Unexpected endpoint"})
    http.get(f"{lmstudio}/v1/models").respond(
        json={
            "object": "list",
            "data": [
                {"id": "qwen/qwen3-14b", "object": "model", "owned_by": "organization_owner"},
                {"id": "text-embedding-bge-m3", "object": "model"},
                {"id": "gpt-4o", "object": "model", "owned_by": "openai"},
            ],
        }
    )
    reply = {"choices": [{"message": {"content": '{"title": "Engineer", "years": 5}'}}]}
    chat = http.post(f"{lmstudio}/v1/chat/completions").respond(json=reply)
    vectors = [{"index": 1, "embedding": [0.0, 1.0]}, {"index": 0, "embedding": [1.0, 0.0]}]
    embed = http.post(f"{lmstudio}/v1/embeddings").respond(json={"data": vectors})
    offline(http)

    client = rt.discover()

    assert isinstance(client, rt.OpenAICompatibleClient)
    assert (client.runtime, client.base_url) == ("lmstudio", lmstudio)
    assert client.models == ["qwen/qwen3-14b", "text-embedding-bge-m3"]
    assert client.complete(LLMTask.extract, "Extract.", "text", schema=Role) == Role(
        title="Engineer", years=5
    )
    sent = body(chat.calls.last)
    assert sent["model"] == "qwen/qwen3-14b"
    assert sent["response_format"]["json_schema"]["schema"] == Role.model_json_schema()
    assert client.embed(["a", "b"]) == [[1.0, 0.0], [0.0, 1.0]]
    assert body(embed.calls.last) == {"model": "text-embedding-bge-m3", "input": ["a", "b"]}
    assert hosts(http) == {"localhost"}


def test_openai_server_without_json_schema_support_falls_back(http, monkeypatch):
    root = "http://127.0.0.1:8080"
    configure(monkeypatch, llm_base_url=root)
    http.get(f"{root}/api/version").respond(404)
    http.get(f"{root}/v1/models").respond(
        json={"data": [{"id": "Qwen3-8B-Q4_K_M.gguf", "owned_by": "llamacpp"}]}
    )
    reply = {"choices": [{"message": {"content": '{"title": "QA", "years": 2}'}}]}
    chat = http.post(f"{root}/v1/chat/completions").mock(
        side_effect=[
            httpx.Response(400, json={"error": "unsupported"}),
            httpx.Response(200, json=reply),
        ]
    )
    offline(http)

    client = rt.discover()

    assert client.runtime == "llama.cpp"
    assert client.can_embed is False
    assert client.complete(LLMTask.classify, "s", "u", schema=Role) == Role(title="QA", years=2)
    assert "response_format" in body(chat.calls[0])
    assert "response_format" not in body(chat.calls[1])


def test_healthcheck_reports_missing_models_and_outages(http):
    tags = serve_ollama(http, QWEN14, QWEN8, BGE)
    offline(http)
    client = rt.discover()

    status = client.healthcheck()
    assert status.ok and status.runtime == "ollama" and status.base_url == OLLAMA
    assert "draft/translate -> qwen3:14b" in status.message

    tags.respond(json={"models": [QWEN8, BGE]})
    status = client.healthcheck()
    assert not status.ok and "ollama pull qwen3:14b" in status.message

    tags.mock(side_effect=httpx.ConnectError("down"))
    status = client.healthcheck()
    assert not status.ok and "ollama serve" in status.message


# --- OpenClaw and GGUF ---------------------------------------------------------------------------


def test_openclaw_local_provider_is_used_and_remote_ignored(http, monkeypatch, tmp_path):
    cfg = tmp_path / "openclaw.json"
    providers = {
        "lmstudio": {"baseUrl": "http://127.0.0.1:4321/v1", "apiKey": "lm-local"},
        "together": {"baseUrl": "https://api.together.xyz/v1", "apiKey": "secret"},
    }
    cfg.write_text(json.dumps({"models": {"providers": providers}}), encoding="utf-8")
    monkeypatch.setattr(rt, "_openclaw_config_paths", lambda: [cfg])
    http.get("http://127.0.0.1:4321/api/version").respond(404)
    models = http.get("http://127.0.0.1:4321/v1/models").respond(
        json={"data": [{"id": "gemma-3-12b-it"}]}
    )
    offline(http)

    client = rt.discover()

    assert (client.runtime, client.base_url) == ("openai-compatible", "http://127.0.0.1:4321")
    assert client.routes.writer == "gemma-3-12b-it"
    assert models.calls.last.request.headers["Authorization"] == "Bearer lm-local"
    assert "ignored openclaw:together https://api.together.xyz/v1" in rt.diagnostics()
    assert hosts(http) == {"127.0.0.1"}


def test_openclaw_json5_config_and_paths(monkeypatch, tmp_path):
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(
        "{\n  // local models\n  models: { providers: { ollama: {\n"
        '    baseUrl: "http://127.0.0.1:11434", api: "ollama" } } },\n}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(rt, "_openclaw_config_paths", lambda: [cfg])
    assert rt._openclaw_providers() == [("openclaw", "http://127.0.0.1:11434", None)]

    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(cfg))
    assert REAL_OPENCLAW_PATHS() == [cfg]


class FakeLlama:
    def __init__(self, path, embedding, n_gpu_layers):
        self.path, self.embedding, self.n_gpu_layers = path, embedding, n_gpu_layers
        self.calls = []

    def create_chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        content = '{"title": "Local", "years": 4}'
        return {"choices": [{"message": {"role": "assistant", "content": content}}]}

    def create_embedding(self, texts):
        return {"data": [{"index": i, "embedding": [float(i), 1.0]} for i in range(len(texts))]}


def test_gguf_fallback_when_no_server_runs(http, monkeypatch, tmp_path):
    folder = tmp_path / "models"
    folder.mkdir()
    for name in ("Qwen3-8B-Q4_K_M.gguf", "mmproj-Qwen3-8B-F16.gguf", "bge-m3-Q8_0.gguf", "a.txt"):
        (folder / name).write_bytes(b"GGUF")
    configure(monkeypatch, gguf_path=folder)
    monkeypatch.setattr(rt, "_llama_available", lambda: True)
    loaded = []

    def fake_llama(path, *, embedding, n_gpu_layers):
        loaded.append(FakeLlama(path, embedding, n_gpu_layers))
        return loaded[-1]

    monkeypatch.setattr(rt, "_new_llama", fake_llama)
    offline(http)

    client = rt.discover()

    assert isinstance(client, rt.GGUFClient)
    assert sorted(client.models) == ["Qwen3-8B-Q4_K_M.gguf", "bge-m3-Q8_0.gguf"]
    assert client.routes.writer == "Qwen3-8B-Q4_K_M.gguf"
    assert client.can_embed is True
    assert client.complete(LLMTask.draft, "s", "u", schema=Role) == Role(title="Local", years=4)
    assert loaded[0].calls[0]["response_format"]["schema"] == Role.model_json_schema()
    assert loaded[0].n_gpu_layers == -1 and loaded[0].embedding is False
    assert client.embed(["a", "b"]) == [[0.0, 1.0], [1.0, 1.0]]
    assert loaded[-1].embedding is True
    assert client.healthcheck().ok


def test_gguf_without_llama_cpp_explains_pip_fix(http, monkeypatch, tmp_path):
    folder = tmp_path / "models"
    folder.mkdir()
    (folder / "Qwen3-8B-Q4_K_M.gguf").write_bytes(b"GGUF")
    configure(monkeypatch, gguf_path=folder)
    offline(http)

    with pytest.raises(LLMConnectionError) as err:
        rt.discover()

    assert "llama-cpp-python" in err.value.message
    assert err.value.fix_command.endswith("-m pip install llama-cpp-python")


# --- hardware and helpers ------------------------------------------------------------------------


def test_probe_hardware_parses_nvidia_smi_and_flags_old_blackwell_driver(monkeypatch):
    monkeypatch.setattr(rt, "_tool", lambda name: name if name == "nvidia-smi" else None)
    monkeypatch.setattr(rt, "_ram_mb", lambda: (32768, 16384))

    def fake_run(args):
        if len(args) > 1:
            return "NVIDIA GeForce RTX 5080 Laptop GPU, 16303, 15100, 566.36\n"
        return "| NVIDIA-SMI 566.36   Driver Version: 566.36   CUDA Version: 12.7 |"

    monkeypatch.setattr(rt, "_run", fake_run)

    hw = REAL_PROBE()

    assert (hw.gpu, hw.vram_total_mb, hw.driver, hw.cuda) == (
        "NVIDIA GeForce RTX 5080 Laptop GPU",
        16303,
        "566.36",
        "12.7",
    )
    assert hw.ram_gb == 32.0
    assert any("Blackwell" in problem for problem, _ in hw.problems)


def test_probe_hardware_without_gpu_reports_cpu_and_never_raises(monkeypatch):
    monkeypatch.setattr(rt, "_ram_mb", lambda: (16384, 8000))
    hw = REAL_PROBE()
    assert hw.gpu is None and hw.vram_gb == 0
    assert "nvidia-smi not found" in hw.problems[0][0]
    assert rt.recommended_models(hw)["writer"] == "qwen3:8b"

    def broken():
        raise OSError("no memory info")

    monkeypatch.setattr(rt, "_ram_mb", broken)
    assert REAL_PROBE().ram_total_mb is None


def test_ram_probe_reads_this_machine():
    total, _free = rt._ram_mb()
    assert total and total > 0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("qwen3:14b", 14),
        ("qwen3-30b-a3b", 30),
        ("gemma3n:e4b", 4),
        ("567.75M", 0.56775),
        ("Qwen2.5-7B-Instruct-Q5_K_M.gguf", 7),
        ("llama3.1:8b-instruct-q4_K_M", 8),
        ("bge-m3", None),
    ],
)
def test_parameter_parsing(text, expected):
    assert rt._params(text) == (pytest.approx(expected) if expected is not None else None)


def test_quantization_parsing():
    assert rt._quant("Qwen2.5-7B-Instruct-Q5_K_M.gguf") == "Q5_K_M"
    assert rt._quant("bge-m3-F16") == "F16"
    assert rt._quant("qwen3:14b") is None


# --- diagnostics ---------------------------------------------------------------------------------


def test_diagnostics_reports_gpu_roles_and_fixes(http):
    serve_ollama(http, QWEN14, QWEN8, CLOUD)
    offline(http)

    text = rt.diagnostics()

    assert "RTX 5080" in text and "RAM: 32.0 GB" in text
    assert "Inference: OK via ollama at http://127.0.0.1:11434" in text
    assert "draft/translate -> qwen3:14b (GPU" in text
    assert "proofread -> qwen3:8b" in text
    assert "ignored cloud/remote: gpt-oss:120b-cloud" in text
    assert "can_embed=False" in text
    assert "  - ollama pull bge-m3" in text
    assert "lmstudio http://127.0.0.1:1234: not running" in text


def test_diagnostics_without_runtime_lists_fixes(http):
    offline(http)

    text = rt.diagnostics()

    assert "Inference: UNAVAILABLE" in text
    assert "Fixes:" in text and "ollama pull qwen3:14b" in text


def test_diagnostics_shows_hardware_problems_and_refused_endpoints(http, monkeypatch):
    hw = rtx5080()
    hw.problems.append(("old driver", "Update the NVIDIA driver"))
    monkeypatch.setattr(rt, "probe_hardware", lambda: hw)
    configure(monkeypatch, llm_base_url="http://10.0.0.5:11434")

    text = rt.diagnostics()

    assert "Warning: old driver" in text and "  - Update the NVIDIA driver" in text
    assert "Refusing LLM endpoint" in text
    assert not http.calls


def test_diagnostics_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(rt, "probe_hardware", boom)
    monkeypatch.setattr(rt, "get_settings", boom)
    text = rt.diagnostics()
    assert "probe exploded" in text and "UNAVAILABLE" in text

    monkeypatch.setattr(rt, "_diagnose", lambda lines, fixes: boom())
    assert "Diagnostics failed" in rt.diagnostics()


def test_reject_oversized_model_and_suggest_smaller_model():
    with pytest.raises(ModelUnavailableError, match="smaller model") as err:
        rt.route([rt.ModelInfo("qwen3:235b", params_b=235)], rtx5080())
    assert err.value.fix_command == "ollama pull qwen3:8b"


def test_diagnostics_dont_publish_remote_provider_credentials(http, monkeypatch):
    monkeypatch.setattr(
        rt,
        "_openclaw_providers",
        lambda: [("remote", "https://invalid.example/v1?private=not-for-display", None)],
    )
    offline(http)
    report = rt.diagnostics()
    assert "ignored openclaw:remote" in report
    assert "not-for-display" not in report


def test_local_client_closes_on_exception(http):
    serve_ollama(http, QWEN8)
    offline(http)
    with pytest.raises(ValueError, match="operation failed"), rt.local_client() as client:
        raise ValueError("operation failed")
    assert client._http.is_closed
