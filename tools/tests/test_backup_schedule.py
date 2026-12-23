import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from tools import backup_schedule, backups
from tools.backup_schedule import Schedule
from tools.commands import backup, doctor, init, logs

PROJECT = "app"
ENV = {"COMPOSE_PROJECT_NAME": PROJECT, "MODE": "production", "TIMEZONE": "Asia/Taipei"}
OTHER_JOB = "5 4 * * * /usr/local/bin/renew-certs"


@pytest.fixture
def crontab(monkeypatch):
    """記住寫進 crontab 的內容, 一開始只有使用者自己的一行。"""
    lines = [OTHER_JOB]
    monkeypatch.setattr(backup_schedule, "available", lambda: True)
    monkeypatch.setattr(backup_schedule, "read_crontab", lambda: list(lines))

    def write(new):
        lines[:] = new

    monkeypatch.setattr(backup_schedule, "write_crontab", write)
    return lines


@pytest.fixture
def schedule_log(tmp_path, monkeypatch):
    monkeypatch.setattr(backups, "BACKUP_DIR", tmp_path)
    monkeypatch.setattr(backup_schedule, "LOG", tmp_path / "schedule.log")
    return tmp_path / "schedule.log"


def test_times_and_keep_are_parsed_and_sorted():
    assert backup_schedule.parse("14:30,02:00", "7") == Schedule(("02:00", "14:30"), 7)


def test_times_can_be_given_without_a_colon_because_make_cannot_pass_one():
    assert backup_schedule.parse("1430,0200", "7") == Schedule(("02:00", "14:30"), 7)


@pytest.mark.parametrize(
    ("times", "keep"),
    [
        ("2:00", "10"),
        ("24:00", "10"),
        ("02:60", "10"),
        ("abc", "10"),
        ("", "10"),
        ("0200,", "10"),
        ("02:00", "0"),
    ],
)
def test_invalid_times_or_keep_are_refused(times, keep):
    with pytest.raises(SystemExit):
        backup_schedule.parse(times, keep)


def test_cron_fires_every_hour_at_the_configured_minutes():
    # cron 照主機的時區, .env 的 TIMEZONE 不一定相同: 每小時觸發, 由指令判斷是不是設定的時刻。
    line = backup_schedule.cron_line(PROJECT, Schedule(("02:00", "14:30"), 10))
    assert line.startswith("0,30 * * * * ")
    assert "backup scheduled 02:00,14:30 10" in line


def test_installing_a_schedule_keeps_other_crontab_lines(crontab):
    backup_schedule.install(PROJECT, Schedule(("02:00",), 10))
    backup_schedule.install(PROJECT, Schedule(("03:15",), 5))

    assert crontab[0] == OTHER_JOB
    assert len(crontab) == 2
    assert backup_schedule.current(PROJECT) == Schedule(("03:15",), 5)


def test_each_project_on_the_host_has_its_own_schedule(crontab):
    backup_schedule.install(PROJECT, Schedule(("02:00",), 10))
    backup_schedule.install("other", Schedule(("04:00",), 3))

    assert backup_schedule.current(PROJECT) == Schedule(("02:00",), 10)
    assert backup_schedule.current("other") == Schedule(("04:00",), 3)


def test_turning_the_schedule_off_removes_only_its_own_line(crontab):
    backup_schedule.install(PROJECT, Schedule(("02:00",), 10))

    assert backup_schedule.remove(PROJECT)
    assert crontab == [OTHER_JOB]
    assert not backup_schedule.remove(PROJECT)


def test_the_default_schedule_is_installed_only_when_there_is_none(crontab):
    assert backup_schedule.ensure_default(PROJECT)
    assert backup_schedule.current(PROJECT) == backup_schedule.DEFAULT

    backup_schedule.install(PROJECT, Schedule(("05:00",), 3))
    assert not backup_schedule.ensure_default(PROJECT)
    assert backup_schedule.current(PROJECT) == Schedule(("05:00",), 3)


def test_init_prod_installs_the_default_schedule(crontab, monkeypatch):
    monkeypatch.setattr(init, "require_docker", lambda: None)
    monkeypatch.setattr(init, "write_env", lambda _mode: None)
    monkeypatch.setattr(init, "load_env", lambda: ENV, raising=False)

    init.run("init", ["prod"])

    assert backup_schedule.current(PROJECT) == backup_schedule.DEFAULT


def test_a_host_without_crontab_gets_a_warning_instead_of_a_crash(monkeypatch, capsys):
    monkeypatch.setattr(backup_schedule.shutil, "which", lambda _name: None)
    monkeypatch.setattr(init, "require_docker", lambda: None)
    monkeypatch.setattr(init, "write_env", lambda _mode: None)

    init.run("init", ["prod"])

    assert "沒有 crontab" in capsys.readouterr().out
    assert backup_schedule.current(PROJECT) is None


@pytest.mark.parametrize(
    ("utc", "due"),
    [
        (datetime(2026, 12, 17, 18, 0, tzinfo=timezone.utc), True),  # 台北 02:00
        (datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc), False),  # 台北 10:00
        (datetime(2026, 12, 17, 18, 30, tzinfo=timezone.utc), False),
    ],
)
def test_a_run_is_due_only_at_a_configured_local_time(utc, due):
    assert backup_schedule.is_due(Schedule(("02:00",), 10), utc, "Asia/Taipei") is due


def test_a_due_run_backs_up_prunes_and_records_success(schedule_log, monkeypatch):
    calls = []

    def run(command, **_kwargs):
        calls.append(command[-2:] if "prune" in command else command[-1:])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(backup_schedule.subprocess, "run", run)

    assert backup_schedule.run_backup(Schedule(("02:00",), 7))

    assert calls == [["backup"], ["prune", "7"]]
    succeeded, _when = backup_schedule.last_result()
    assert succeeded


def test_a_failed_backup_is_recorded_and_not_pruned(schedule_log, monkeypatch):
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(backup_schedule.subprocess, "run", run)

    assert not backup_schedule.run_backup(Schedule(("02:00",), 7))

    assert len(calls) == 1
    succeeded, _when = backup_schedule.last_result()
    assert not succeeded


def backups_that_return(monkeypatch, *returncodes):
    """每次備份依序以這些結束碼結束, 並印出一行自己的輸出。"""
    remaining = list(returncodes)

    def run(command, *, stdout, **_kwargs):
        if "prune" in command:
            return subprocess.CompletedProcess(command, 0)
        code = remaining.pop(0)
        stdout.write(f"backup output {code}\n")
        return subprocess.CompletedProcess(command, code)

    monkeypatch.setattr(backup_schedule.subprocess, "run", run)


def test_a_failure_stays_in_the_log_after_later_runs_succeed(schedule_log, monkeypatch):
    backups_that_return(monkeypatch, 1, 0)
    backup_schedule.run_backup(Schedule(("02:00",), 7))
    backup_schedule.run_backup(Schedule(("02:00",), 7))

    content = schedule_log.read_text(encoding="utf-8")
    assert content.index("backup output 1") < content.index("backup output 0")
    assert backup_schedule.last_result()[0]


def test_the_log_does_not_grow_without_limit(schedule_log, monkeypatch):
    monkeypatch.setattr(backup_schedule, "MAX_LOG_LINES", 5)
    schedule_log.write_text("old line\n" * 100, encoding="utf-8")
    backups_that_return(monkeypatch, 0)
    backup_schedule.run_backup(Schedule(("02:00",), 7))
    assert schedule_log.read_text(encoding="utf-8").count("old line") == 5


def test_a_run_that_cannot_even_start_leaves_its_error_in_the_log(tmp_path, monkeypatch):
    # 備份開始之前就失敗 (.env 壞掉、程式載入不了) 時, cron 這一行是唯一看得到錯誤的地方。
    log = tmp_path / "backups" / "schedule.log"
    monkeypatch.setattr(backup_schedule, "LOG", log)
    monkeypatch.setattr(backup_schedule, "REPO_ROOT", tmp_path)
    line = backup_schedule.cron_line(PROJECT, Schedule(("02:00",), 10))
    subprocess.run(["sh", "-c", line.split(" ", 5)[5]], check=False)
    assert "No module named" in log.read_text(encoding="utf-8")
    assert log.parent.stat().st_mode & 0o777 == 0o700


def test_logs_errors_lists_recent_scheduled_backup_failures(schedule_log, monkeypatch, capsys):
    now = datetime.now().astimezone()
    schedule_log.write_text(
        f"結果：失敗 {(now - timedelta(hours=5)).isoformat()}\n"
        f"結果：成功 {(now - timedelta(minutes=20)).isoformat()}\n"
        f"結果：失敗 {(now - timedelta(minutes=10)).isoformat()}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(logs, "load_env", lambda: ENV)
    monkeypatch.setattr(logs, "read_logs", lambda *_args: [])
    logs.run("logs", ["errors", "60"])
    output = capsys.readouterr().out
    assert output.count("定期備份失敗") == 1
    assert "沒有錯誤或警告" not in output


def test_the_scheduled_command_does_nothing_outside_its_time(schedule_log, monkeypatch):
    ran = []
    monkeypatch.setattr(backup, "load_env", lambda: ENV)
    monkeypatch.setattr(backup_schedule, "run_backup", ran.append)
    monkeypatch.setattr(backup_schedule, "is_due", lambda *_args: False)

    backup.run("backup", ["scheduled", "02:00", "10"])

    assert ran == []
    assert not schedule_log.exists()


NOW = datetime(2026, 12, 18, 3, 0, tzinfo=timezone.utc)


def test_doctor_warns_when_there_is_no_schedule():
    status, _detail = doctor.backup_line(None, None, NOW)
    assert status == "警告"


def test_doctor_reports_the_schedule_and_the_last_success():
    status, detail = doctor.backup_line(
        Schedule(("02:00",), 10), (True, NOW - timedelta(hours=1)), NOW
    )
    assert status == "正常"
    assert "02:00" in detail
    assert "10" in detail


def test_doctor_warns_when_the_last_run_failed():
    status, _detail = doctor.backup_line(
        Schedule(("02:00",), 10), (False, NOW - timedelta(hours=1)), NOW
    )
    assert status == "警告"


def test_doctor_warns_when_no_run_succeeded_for_over_a_day():
    status, _detail = doctor.backup_line(
        Schedule(("02:00",), 10), (True, NOW - timedelta(hours=27)), NOW
    )
    assert status == "警告"


def test_doctor_warns_when_the_schedule_has_never_run():
    status, detail = doctor.backup_line(Schedule(("02:00",), 10), None, NOW)
    assert status == "警告"
    assert "尚未執行" in detail
