"""定期備份的排程: 部署帳號 crontab 裡, 每個專案一行。

    0 * * * * cd /srv/app && … backup scheduled 02:00 10 >> …/schedule.log # backup-schedule:app

cron 照主機的時區, 與 .env 的 TIMEZONE 不一定相同 (Linode 預設 UTC): 每小時在設定的分鐘觸發,
由 `scheduled` 依 TIMEZONE 的當地時間判斷是不是設定的時刻, 不是就直接結束。時間與組數只存在這一行,
改設定不必動 .env。歷次執行的輸出都留在 backups/schedule.log, 每次以一行成功或失敗結尾;
備份還沒開始就出錯的 (.env 壞掉), 由 cron 那一行導進同一個檔案。
"""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tools import backups
from tools.env import REPO_ROOT, fail

# make 會把含冒號的參數當成規則而報錯, 所以也收 HHMM; 存與顯示一律是 HH:MM。
_TIME = re.compile(r"(?P<hour>[01]\d|2[0-3]):?(?P<minute>[0-5]\d)")
# cron 的 PATH 只有 /usr/bin:/bin; docker 與 make 依安裝方式可能在 /usr/local/bin。
_PATH = "/usr/local/bin:/usr/bin:/bin"
_RESULT = re.compile(r"^結果：(成功|失敗) (\S+)$")
#: 一次成功約 6 行: 每天一次可以留將近一年。
MAX_LOG_LINES = 2000

LOG: Path = backups.BACKUP_DIR / "schedule.log"


@dataclass(frozen=True)
class Schedule:
    times: tuple[str, ...]
    keep: int

    @property
    def summary(self) -> str:
        return f"每天 {'、'.join(self.times)}，保留 {self.keep} 組"


DEFAULT = Schedule(("02:00",), 10)


def parse(times: str, keep: str) -> Schedule:
    matches = [_TIME.fullmatch(item) for item in times.split(",")]
    if not all(matches):
        fail(f"時間要是 24 小時制的 HHMM（例：0200），多個用逗號分開：{times!r}")
    found = sorted({f"{match['hour']}:{match['minute']}" for match in matches if match})
    if not keep.isdigit() or int(keep) < 1:
        fail(f"保留組數要是正整數：{keep!r}")
    return Schedule(tuple(found), int(keep))


def _marker(project: str) -> str:
    return f"# backup-schedule:{project}"


def cron_line(project: str, schedule: Schedule) -> str:
    minutes = ",".join(sorted({str(int(item[3:])) for item in schedule.times}, key=int))
    command = (
        f"cd {shlex.quote(str(REPO_ROOT))} && mkdir -p -m 700 {shlex.quote(str(LOG.parent))} && "
        f"PATH={_PATH} "
        f"python3 -m tools backup scheduled {','.join(schedule.times)} {schedule.keep}"
    )
    return f"{minutes} * * * * {command} >> {shlex.quote(str(LOG))} 2>&1 {_marker(project)}"


def available() -> bool:
    return shutil.which("crontab") is not None


def read_crontab() -> list[str]:
    if not available():
        return []
    result = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    # 還沒有 crontab 時 crontab -l 以非 0 結束, 當成空的。
    return result.stdout.splitlines() if result.returncode == 0 else []


def write_crontab(lines: list[str]) -> None:
    content = "".join(f"{line}\n" for line in lines)
    subprocess.run(["crontab", "-"], input=content, text=True, check=True)


def _others(project: str) -> list[str]:
    return [line for line in read_crontab() if not line.endswith(_marker(project))]


def current(project: str) -> Schedule | None:
    for line in read_crontab():
        if line.endswith(_marker(project)):
            match = re.search(r"backup scheduled (\S+) (\d+)", line)
            if match:
                return Schedule(tuple(match[1].split(",")), int(match[2]))
    return None


def install(project: str, schedule: Schedule) -> None:
    write_crontab([*_others(project), cron_line(project, schedule)])


def remove(project: str) -> bool:
    others = _others(project)
    if len(others) == len(read_crontab()):
        return False
    write_crontab(others)
    return True


def ensure_default(project: str) -> bool:
    """沒有排程時裝上預設的; 已經有了就不動 (可能是改過的設定)。"""
    if current(project) is not None:
        return False
    install(project, DEFAULT)
    return True


def is_due(schedule: Schedule, now: datetime, timezone: str) -> bool:
    return f"{now.astimezone(ZoneInfo(timezone)):%H:%M}" in schedule.times


def run_backup(schedule: Schedule) -> bool:
    """備份, 成功才清理舊的; 輸出與結果接在 LOG 後面。"""
    backups.ensure_private_dir()
    _trim_log()
    tools = [sys.executable, "-m", "tools", "backup"]
    with LOG.open("a", encoding="utf-8") as log:
        succeeded = (
            subprocess.run(tools, stdout=log, stderr=subprocess.STDOUT, check=False).returncode == 0
        )
        if succeeded:
            prune = [*tools, "prune", str(schedule.keep)]
            subprocess.run(prune, stdout=log, stderr=subprocess.STDOUT, check=False)
        log.write(
            f"結果：{'成功' if succeeded else '失敗'} {datetime.now().astimezone().isoformat()}\n"
        )
    return succeeded


def _trim_log() -> None:
    if not LOG.exists():
        return
    lines = LOG.read_text(encoding="utf-8").splitlines(keepends=True)
    if len(lines) > MAX_LOG_LINES:
        LOG.write_text("".join(lines[-MAX_LOG_LINES:]), encoding="utf-8")


def failures(since: datetime) -> list[datetime]:
    """`since` 之後失敗的時間, 舊到新。"""
    if not LOG.exists():
        return []
    matches = map(_RESULT.match, LOG.read_text(encoding="utf-8").splitlines())
    times = [datetime.fromisoformat(match[2]) for match in matches if match and match[1] == "失敗"]
    return [time for time in times if time >= since]


def last_result() -> tuple[bool, datetime] | None:
    """最近一次實際執行的結果與時間; 還沒執行過是 None。"""
    if not LOG.exists():
        return None
    lines = LOG.read_text(encoding="utf-8").splitlines()
    match = _RESULT.match(lines[-1]) if lines else None
    if match is None:
        # 有紀錄卻沒有結果: 執行到一半被中斷。
        return False, datetime.fromtimestamp(LOG.stat().st_mtime).astimezone()
    return match[1] == "成功", datetime.fromisoformat(match[2])
