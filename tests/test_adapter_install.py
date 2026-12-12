"""使用隔离目录模拟 npm，另用真实 ACP 客户端完成一次 initialize。"""
import os
import json
import sys
from pathlib import Path

import pytest

from agent_hub import adapter_install as install, onboarding
from agent_hub.acp_agents import Candidate
from agent_hub.auth import check_handshake

PACKAGE = "@agentclientprotocol/codex-acp@2.14.0"


def candidate(package=PACKAGE):
    return Candidate("codex-acp", "Codex", "", command=["npx", "-y", package, "--flag"])


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    calls = []

    def fake_install(spec, root, report):
        calls.append(spec)
        name, version = spec.rsplit("@", 1)
        modules = root / "node_modules"
        (modules / name).mkdir(parents=True)
        (modules / name / "package.json").write_text(json.dumps({
            "name": name, "version": version, "bin": {"codex-acp": "index.js"},
        }))
        (modules / ".bin").mkdir()
        entry = modules / ".bin" / ("codex-acp.cmd" if os.name == "nt" else "codex-acp")
        entry.write_text("test")
        entry.chmod(0o755)

    monkeypatch.setattr(install, "_install", fake_install)
    monkeypatch.setattr(install, "check_handshake", lambda command, env: calls.append("initialize"))
    return calls


def test_version_reuse_and_repair(prepared):
    a, b = candidate(), candidate()
    install.prepare(a)
    install.prepare(b)
    assert a.command == b.command and a.command[-1] == "--flag"
    assert prepared == [PACKAGE, "initialize", "initialize"]
    Path(a.command[0]).unlink()
    install.prepare(candidate())
    assert prepared.count(PACKAGE) == 2
    newer = candidate(PACKAGE.replace("2.14.0", "2.15.0"))
    install.prepare(newer)
    assert newer.command != a.command and Path(a.command[0]).exists()


def test_broken_cache_is_reinstalled_only_after_verification(prepared, monkeypatch):
    """入口还在但握手失败：重新安装并验证后才替换缓存；重装失败时保留原缓存。"""
    a = candidate()
    install.prepare(a)
    cached = Path(a.command[0])
    cached.write_text("broken")  # 模拟内部依赖损坏，入口文件仍在
    prepared.clear()

    def handshake(command, env):
        prepared.append("initialize")
        if Path(command[0]).read_text() == "broken":
            raise ConnectionError("broken")

    monkeypatch.setattr(install, "check_handshake", handshake)
    # 重装失败：新版本也握手失败，原缓存不动，下次重试仍会重装
    with monkeypatch.context() as m:
        m.setattr(install, "check_handshake", lambda command, env: (_ for _ in ()).throw(ConnectionError()))
        for _ in range(2):
            with pytest.raises(install.AdapterError, match="握手失败"):
                install.prepare(candidate())
    assert prepared.count(PACKAGE) == 2 and cached.read_text() == "broken"
    # 重装成功：替换缓存，命令仍指向同一路径
    prepared.clear()
    b = candidate()
    install.prepare(b)
    assert prepared == ["initialize", PACKAGE, "initialize"]
    assert b.command == a.command and cached.read_text() == "test"


def test_failed_handshake_preserves_old_instance(tmp_path, prepared, monkeypatch):
    hub = tmp_path / ".agent-hub"
    onboarding.add_agent(hub, "lead", "orchestrator", command=["custom"])
    old = (hub / "launch" / "lead.json").read_bytes()
    assert not prepared
    monkeypatch.setattr(onboarding, "candidate_for", lambda *a, **kw: candidate())

    def fail(*args):
        raise ConnectionError("sensitive")

    monkeypatch.setattr(install, "check_handshake", fail)
    with pytest.raises(onboarding.SetupError, match="握手失败") as error:
        onboarding.add_agent(hub, "lead", "orchestrator", agent_id="codex-acp")
    assert "sensitive" not in str(error.value)
    assert (hub / "launch" / "lead.json").read_bytes() == old


def test_native_and_custom_commands_do_not_download(prepared):
    install.prepare(Candidate("gemini", "Gemini", "", command=["gemini", "--acp"]))
    install.prepare(Candidate("custom", "Custom", "", command=["custom"]))
    assert not prepared


def test_download_failure_and_retry(prepared, monkeypatch):
    def fail(*args):
        raise install.AdapterError("ETIMEDOUT")

    a = candidate()
    with monkeypatch.context() as m:
        m.setattr(install, "_install", fail)
        with pytest.raises(install.AdapterError, match="ETIMEDOUT"):
            install.prepare(a)
    assert a.command == candidate().command
    install.prepare(a)
    assert prepared == [PACKAGE, "initialize"]


def test_unpinned_spec_rejected(prepared):
    with pytest.raises(install.AdapterError, match="版本"):
        install.prepare(candidate("adapter@latest"))
    assert not prepared


def test_initialize_does_not_require_login(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_AUTH_FILE", str(tmp_path / "missing"))
    check_handshake([sys.executable, str(Path(__file__).with_name("fake_acp_agent.py"))], {})
    assert not (tmp_path / "missing").exists()


def test_uvx_uses_its_own_cache_and_probes(monkeypatch):
    calls = []
    monkeypatch.setattr(install, "check_handshake", lambda cmd, env, timeout: calls.append(cmd))
    c = Candidate("uv-agent", "UV", "", command=["uvx", "uv-agent==1.0.0"])
    install.prepare(c)
    assert calls == [c.command]


def test_setup_saves_shared_adapter_and_reports_progress(tmp_path, prepared, monkeypatch):
    hub = tmp_path / ".agent-hub"
    monkeypatch.setattr(onboarding, "candidate_for", lambda *a, **kw: candidate())
    progress = []
    for name in ("lead", "backup"):
        launch = onboarding.add_agent(hub, name, "orchestrator", agent_id="codex-acp", report=progress.append)
        assert Path(launch["command"][0]).is_file()
    assert prepared == [PACKAGE, "initialize", "initialize"]
    assert any("正在下载" in line for line in progress)
    assert "握手" in progress[-1]
