"""用部署前的備份退回舊版: 目前的資料庫比備份新, 執行中的程式也比 checkout 新。

SQL 在真的 PostgreSQL 上成不成立由 make e2e check 的備份還原驗證負責 (`verify_roundtrip`)。
"""

import subprocess

import pytest
from tools.commands import backup

ENV = {"COMPOSE_PROJECT_NAME": "app", "MODE": "production"}


def test_restore_clears_the_whole_schema_in_the_same_transaction(tmp_path, monkeypatch):
    dump = tmp_path / "app_v1.0.0_20261101_000000.dump"
    dump.write_bytes(b"dump")
    scripts = []
    monkeypatch.setattr(backup, "_psql", lambda _env, _query: "1")
    monkeypatch.setattr(backup, "_pipe", lambda _path, command: scripts.append(" ".join(command)))

    backup._restore_database(ENV, dump)

    # pg_restore --clean 只刪備份裡有的物件: 新版多出來的資料表會留下, 有外鍵的還會擋下整次還原。
    script = scripts[0]
    drop, load = script.index("DROP SCHEMA public CASCADE"), script.index("\npg_restore ")
    assert drop < load < script.index("--single-transaction")


@pytest.fixture
def host(tmp_path, monkeypatch):
    """checkout 停在 v1.0.0 的主機; 回傳 (依序做的事, 設定執行中版本的函式, 備份檔)。"""
    dump = tmp_path / "app_v1.0.0_20261101_000000_deploy.dump"
    dump.write_bytes(b"dump")
    steps = []
    running = {"version": "1.0.0"}

    def run(command, **_kwargs):
        if command[:2] == ["docker", "stop"]:
            steps.append(command[2])
        output = f"{running['version']}\n" if command[:2] == ["docker", "exec"] else ""
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    names = {"app-nginx", "app-web", "app-api", "app-worker-1", "app-postgres"}
    monkeypatch.setattr(backup, "app_version", lambda: "1.0.0")
    monkeypatch.setattr(backup, "confirm", lambda _question: None)
    monkeypatch.setattr(backup.subprocess, "run", run)
    for module in ("tools.compose", "tools.commands.backup"):
        monkeypatch.setattr(f"{module}.running_containers", lambda: names)
    monkeypatch.setattr(backup, "apply_restore", lambda *_args: steps.append("restore"))
    return steps, lambda version: running.update(version=version), dump


def test_restoring_an_older_version_leaves_the_newer_services_stopped(host, capsys):
    steps, set_running, dump = host
    set_running("1.1.0")
    backup.restore(ENV, "db", str(dump))
    # 還原之前就停下: apply_restore 只會開回它自己停掉的服務。
    assert steps == ["app-nginx", "app-web", "app-api", "app-worker-1", "restore"]
    output = capsys.readouterr().out
    assert "v1.1.0" in output and "make start" in output and "Run workflow" in output


def test_a_crashing_api_does_not_block_the_restore(host, capsys):
    steps, set_running, dump = host
    set_running("")
    backup.restore(ENV, "db", str(dump))
    assert steps == ["app-nginx", "app-web", "app-api", "app-worker-1", "restore"]
    assert "讀不到版本" in capsys.readouterr().out


def test_restoring_the_running_version_lets_the_services_resume(host):
    steps, _, dump = host
    backup.restore(ENV, "db", str(dump))
    assert steps == ["restore"]


def test_restoring_only_uploads_does_not_depend_on_the_running_version(host):
    steps, set_running, dump = host
    set_running("1.1.0")
    uploads = dump.with_suffix(".tar")
    uploads.write_bytes(b"tar")
    backup.restore(ENV, "uploads", str(uploads))
    assert steps == ["restore"]
