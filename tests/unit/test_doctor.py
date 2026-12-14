"""`doctor`'s MDA deploy check: what would make a plain `mda deploy` fail or ship the wrong thing."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from design_agent.config import Settings
from design_agent.doctor import (
    _check_mda_deploy,
    _check_models,
    deploy_model_key,
    missing_model_key,
)
from design_agent.models.factory import missing_key, model_options

ROOT = Path(__file__).resolve().parents[2]


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    for name in ("skills", "skill-binaries", "licenses"):
        shutil.copytree(ROOT / name, root / name, symlinks=True)
    shutil.copytree(ROOT / ".agents", root / ".agents", symlinks=True)
    shutil.copy(ROOT / "skills-lock.json", root / "skills-lock.json")
    return root


def test_this_checkout_is_ready_for_a_plain_mda_deploy(tmp_path: Path) -> None:
    check = _check_mda_deploy(_project(tmp_path))
    assert check.status == "ok", check.detail


def test_a_binary_file_in_skills_fails_the_check(tmp_path: Path) -> None:
    root = _project(tmp_path)
    (root / "skills" / "stills" / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe")
    check = _check_mda_deploy(root)
    assert check.status == "fail"
    assert "skills/stills/logo.png" in check.detail and "skill-binaries/" in check.detail


def test_self_hosting_keys_in_env_are_named_never_printed(tmp_path: Path) -> None:
    root = _project(tmp_path)
    (root / ".env").write_text(
        "ANTHROPIC_API_KEY=sk-ant-secret\nSLACK_APP_TOKEN=xapp-secret\nDATABASE_URL=\n"
    )
    check = _check_mda_deploy(root)
    assert check.status == "warn"
    assert "SLACK_APP_TOKEN" in check.detail and "DATABASE_URL" not in check.detail
    assert "secret" not in check.detail.replace("deployment secrets", "")


def _settings(monkeypatch: pytest.MonkeyPatch, model: str) -> Settings:
    monkeypatch.setenv("DESIGN_AGENT_MODEL", model)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    return Settings(_env_file=None)  # type: ignore[call-arg]


def test_a_shell_only_model_key_is_named_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path)
    shutil.copytree(ROOT / "sandbox", root / "sandbox")
    settings = _settings(monkeypatch, "anthropic:claude-opus-5-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-only-in-the-shell")
    check = _check_mda_deploy(root, settings)
    assert check.status == "warn"
    assert check.detail.startswith("before `mda deploy`: put ANTHROPIC_API_KEY in .env")
    assert "sandbox publish" not in check.detail, "MDA bakes the 16 GiB recipe itself (0.9.5+)"
    assert "only-in-the-shell" not in check.detail and "ready" not in check.detail


def test_the_model_key_in_env_or_a_gateway_model_needs_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path)
    (root / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-secret\n")
    assert (
        _check_mda_deploy(root, _settings(monkeypatch, "anthropic:claude-opus-5-5")).status == "ok"
    )
    (root / ".env").unlink()
    gateway = _settings(monkeypatch, "langsmith:anthropic/claude-opus-5-5")
    assert _check_mda_deploy(root, gateway).status == "ok"


def test_a_model_nothing_describes_or_prices_runs_with_both_said(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, model="mystery:model-1")  # type: ignore[call-arg]
    checks = {check.name: check for check in _check_models(settings, tmp_path)}
    lead = checks["model:lead"]
    assert lead.status == "warn" and "unverified" in lead.detail
    assert "DESIGN_AGENT_MODEL_VISION=1" in lead.detail
    assert "run cost can't be counted" in lead.detail
    registered = Settings(_env_file=None)  # type: ignore[call-arg]
    roles = [c for c in _check_models(registered, tmp_path) if c.name != "model:key"]
    assert {c.status for c in roles} == {"ok"}


def test_custom_base_url_checks_its_named_key_not_the_provider_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LOCAL_LLM_KEY", raising=False)
    custom = Settings(
        _env_file=None,  # type: ignore[call-arg]
        model="openai:local-model",
        model_base_url="https://llm.example/v1",
        model_api_key_env="LOCAL_LLM_KEY",
    )
    spec = custom.lead_model()
    options = model_options(custom, "lead", spec)

    checks = {c.name: c for c in _check_models(custom, tmp_path)}
    assert checks["model:key"].status == "warn"
    assert "LOCAL_LLM_KEY" in checks["model:key"].detail
    assert "OPENAI_API_KEY" not in checks["model:key"].detail
    assert missing_key(custom, spec, options, tmp_path) == "LOCAL_LLM_KEY"
    assert missing_model_key(custom, tmp_path) == "LOCAL_LLM_KEY"

    # A blank value in `.env` also reports the named variable in both factory and doctor.
    (tmp_path / ".env").write_text("LOCAL_LLM_KEY=\n")
    assert missing_key(custom, spec, options, tmp_path) == "LOCAL_LLM_KEY"
    assert missing_model_key(custom, tmp_path) == "LOCAL_LLM_KEY"

    # Having OPENAI_API_KEY set must not mask a missing custom-endpoint key.
    with_openai = Settings(
        _env_file=None,  # type: ignore[call-arg]
        model="openai:local-model",
        model_base_url="https://llm.example/v1",
        model_api_key_env="LOCAL_LLM_KEY",
        openai_api_key="dummy-unused-provider-token",  # type: ignore[arg-type]
    )
    assert missing_model_key(with_openai, tmp_path) == "LOCAL_LLM_KEY"

    # Reading the named key from project .env satisfies both doctor and ask without OPENAI_API_KEY.
    (tmp_path / ".env").write_text("LOCAL_LLM_KEY=dummy-local-env-token\n")
    checks = {c.name: c for c in _check_models(custom, tmp_path)}
    assert checks["model:key"].status == "ok"
    assert "LOCAL_LLM_KEY" in checks["model:key"].detail
    assert "dummy-local-env-token" not in checks["model:key"].detail
    assert missing_key(custom, spec, options, tmp_path) is None
    assert missing_model_key(custom, tmp_path) is None

    # Shell environment also satisfies it when .env is absent.
    (tmp_path / ".env").unlink()
    monkeypatch.setenv("LOCAL_LLM_KEY", "dummy-local-shell-token")
    checks = {c.name: c for c in _check_models(custom, tmp_path)}
    assert checks["model:key"].status == "ok"
    assert "dummy-local-shell-token" not in checks["model:key"].detail
    assert missing_model_key(custom, tmp_path) is None


def test_custom_base_url_without_api_key_env_names_that_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    custom = Settings(
        _env_file=None,  # type: ignore[call-arg]
        model="openai:local-model",
        model_base_url="https://llm.example/v1",
        openai_api_key="dummy-unused-provider-token",  # type: ignore[arg-type]
    )
    spec = custom.lead_model()
    options = model_options(custom, "lead", spec)
    checks = {c.name: c for c in _check_models(custom, tmp_path)}
    assert checks["model:key"].status == "warn"
    assert "DESIGN_AGENT_MODEL_API_KEY_ENV" in checks["model:key"].detail
    assert missing_key(custom, spec, options, tmp_path) == "DESIGN_AGENT_MODEL_API_KEY_ENV"
    assert missing_model_key(custom, tmp_path) == "DESIGN_AGENT_MODEL_API_KEY_ENV"
    assert deploy_model_key(custom) == "DESIGN_AGENT_MODEL_API_KEY_ENV"


def test_mda_deploy_checks_the_custom_endpoint_key_in_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path)
    monkeypatch.setenv("LOCAL_LLM_KEY", "dummy-shell-only-token")
    custom = Settings(
        _env_file=None,  # type: ignore[call-arg]
        model="openai:local-model",
        model_base_url="https://llm.example/v1",
        model_api_key_env="LOCAL_LLM_KEY",
    )
    (root / ".env").write_text("OPENAI_API_KEY=dummy-unused-provider-token\n")
    warn = _check_mda_deploy(root, custom)
    assert warn.status == "warn"
    assert "put LOCAL_LLM_KEY in .env" in warn.detail
    assert "dummy-shell-only-token" not in warn.detail

    (root / ".env").write_text("LOCAL_LLM_KEY=dummy-env-token\n")
    ok = _check_mda_deploy(root, custom)
    assert ok.status == "ok", ok.detail


@pytest.mark.parametrize("bad_model", ["claude-opus-5-5", "langsmith:missing-slash"])
def test_invalid_lead_model_spec_fails_model_check_without_crashing_doctor(
    tmp_path: Path, bad_model: str
) -> None:
    root = _project(tmp_path)
    bad = Settings(_env_file=None, model=bad_model)  # type: ignore[call-arg]
    checks = {c.name: c for c in _check_models(bad, root)}
    assert checks["model:lead"].status == "fail"
    assert "model:key" not in checks
    assert missing_model_key(bad, root) is None
    assert deploy_model_key(bad) is None
    deploy_check = _check_mda_deploy(root, bad)
    assert deploy_check.status == "fail"
    assert "ready for" not in deploy_check.detail


def test_self_host_dockerfile_copies_skills_lock() -> None:
    dockerfile = (ROOT / "deploy" / "self-host" / "Dockerfile").read_text()
    copy_lines = [line for line in dockerfile.splitlines() if line.strip().startswith("COPY ")]
    assert any("skills-lock.json" in line for line in copy_lines)


def test_self_host_layout_without_agent_skills_passes_and_detects_runtime_drift(
    tmp_path: Path,
) -> None:
    root = tmp_path / "app"
    for name in ("skills", "skill-binaries", "licenses"):
        shutil.copytree(ROOT / name, root / name, symlinks=True)
    shutil.copy(ROOT / "skills-lock.json", root / "skills-lock.json")

    ok = _check_mda_deploy(root)
    assert ok.status == "ok", ok.detail

    # Runtime skill drift is still flagged even when `.agents/skills` is absent.
    (root / "skills" / "hyperframes" / "SKILL.md").write_text("modified\n")
    drifted = _check_mda_deploy(root)
    assert drifted.status == "warn"
    assert "vendored skills differ" in drifted.detail


def test_missing_skills_lock_warns_instead_of_crashing_doctor(tmp_path: Path) -> None:
    root = _project(tmp_path)
    (root / "skills-lock.json").unlink()
    check = _check_mda_deploy(root)
    assert check.status == "warn"
    assert "skills-lock.json" in check.detail
