import io
import json
import subprocess
import sys
from typing import Any

import pytest

from app import llm_probe_worker
from app.routes import config_routes


def _client(app: Any, monkeypatch: pytest.MonkeyPatch):
    app.testing = True
    app.register_blueprint(config_routes.config_bp)
    monkeypatch.setattr(config_routes, "require_admin", lambda: (None, None))
    return app.test_client()


def _post(client: Any) -> Any:
    return client.post(
        "/api/config/test-llm",
        json={"llm": {"llm_api_key": "sk-test", "llm_model": "gpt-4o"}},
    )


def test_llm_probe_runs_in_helper_without_key_on_command_line(
    app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"args": args, **kwargs})
        return subprocess.CompletedProcess(args, 0, stdout='{"ok": true}')

    monkeypatch.setattr(config_routes.subprocess, "run", run)
    with app.app_context():
        resp = _post(_client(app, monkeypatch))

    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
    assert calls[0]["args"][-2:] == ["-m", "app.llm_probe_worker"]
    assert "sk-test" not in " ".join(calls[0]["args"])
    probe_input = json.loads(calls[0]["input"])
    assert probe_input["api_key"] == "sk-test"
    assert probe_input["gemini_api"] == "litellm"


def test_llm_probe_uses_gemini_api_key_env_for_gemini_models(
    app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"args": args, **kwargs})
        return subprocess.CompletedProcess(args, 0, stdout='{"ok": true}')

    monkeypatch.setattr(config_routes.subprocess, "run", run)
    monkeypatch.setattr(config_routes.runtime_config, "llm_api_key", None)
    monkeypatch.setattr(config_routes.runtime_config, "llm_gemini_api", "interactions")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-env-secret")

    with app.app_context():
        resp = _client(app, monkeypatch).post(
            "/api/config/test-llm",
            json={"llm": {"llm_model": "gemini/gemini-3-flash-preview"}},
        )

    assert resp.status_code == 200
    probe_input = json.loads(calls[0]["input"])
    assert probe_input["api_key"] == "gemini-env-secret"
    assert probe_input["gemini_api"] == "interactions"


@pytest.mark.parametrize(
    ("outcome", "expected_error"),
    [
        (
            subprocess.CompletedProcess(
                [], 0, stdout='{"ok": false, "error": "bad key"}'
            ),
            "bad key",
        ),
        (subprocess.TimeoutExpired("probe", 60), "LLM probe helper failed"),
        (
            subprocess.CompletedProcess([], 0, stdout="not json"),
            "LLM probe helper failed",
        ),
    ],
)
def test_llm_probe_failures_return_400(
    app: Any, monkeypatch: pytest.MonkeyPatch, outcome: Any, expected_error: str
) -> None:
    def run(*_args: Any, **_kwargs: Any) -> Any:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(config_routes.subprocess, "run", run)
    with app.app_context():
        resp = _post(_client(app, monkeypatch))

    assert resp.status_code == 400
    assert expected_error in resp.get_json()["error"]


@pytest.mark.parametrize("fails", [False, True])
def test_probe_worker_reports_json_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fails: bool
) -> None:
    requests: list[dict[str, Any]] = []

    def completion(**kwargs: Any) -> None:
        requests.append(kwargs)
        print("sdk noise")
        if fails:
            raise RuntimeError("provider rejected key")

    monkeypatch.setattr("shared.llm_completion.llm_completion", completion)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {"api_key": "k", "model": "gpt-4o", "base_url": None, "timeout": 5}
            )
        ),
    )

    llm_probe_worker.main()

    result = json.loads(capsys.readouterr().out)
    assert result == (
        {"ok": False, "error": "provider rejected key"} if fails else {"ok": True}
    )
    assert requests[0]["timeout"] == 5


def test_probe_worker_routes_gemini_through_interactions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import httpx

    from shared.llm_completion import INTERACTIONS_URL

    monkeypatch.setenv("LLM_GEMINI_API", "interactions")
    seen: list[dict[str, Any]] = []

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        seen.append({"url": url, **kwargs})
        return httpx.Response(
            200,
            json={"id": "v1_probe", "status": "completed", "steps": []},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "api_key": "probe-key",
                    "model": "gemini/gemini-3-flash-preview",
                    "base_url": None,
                    "timeout": 7,
                    "gemini_api": "interactions",
                }
            )
        ),
    )

    llm_probe_worker.main()

    assert json.loads(capsys.readouterr().out) == {"ok": True}
    assert seen[0]["url"] == INTERACTIONS_URL
    assert seen[0]["headers"] == {"x-goog-api-key": "probe-key"}
    assert seen[0]["json"]["model"] == "gemini-3-flash-preview"
    assert seen[0]["timeout"] == 7.0
