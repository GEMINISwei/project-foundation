"""備份檔的命名與清單。

一次備份是一組共用檔名的檔案, 只差副檔名:

    backups/<專案>_v<版號>_<日期>_<時間>.dump         資料庫 (pg_dump -Fc)
    backups/<專案>_v<版號>_<日期>_<時間>.tar          上傳的檔案
    backups/<專案>_v<版號>_<日期>_<時間>.logs.tar.gz  當下各容器的 log (只給人看)

部署前的備份在時間後面多一段 `_deploy`, 與定期、手動的備份分開清理: 部署的頻率低得多,
混在一起算的話, 每天的備份會把它們擠掉。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from tools.env import REPO_ROOT

BACKUP_DIR = REPO_ROOT / "backups"
KINDS = ("dump", "tar", "logs.tar.gz")
_PATTERN = re.compile(
    r"^(?P<stem>.+_v(?P<version>\d+\.\d+\.\d+)_(?P<day>\d{8})_(?P<time>\d{6})(?P<deploy>_deploy)?)"
    r"\.(?P<kind>dump|tar|logs\.tar\.gz)$"
)


def ensure_private_dir() -> None:
    """備份檔裡有密碼雜湊與 AUDIT: 目錄只讓擁有者進入, 既有的目錄也一併收緊。"""
    BACKUP_DIR.mkdir(exist_ok=True)
    BACKUP_DIR.chmod(0o700)


@dataclass(frozen=True)
class Backup:
    path: Path
    stem: str
    version: str
    stamp: str  # 日期加時間, 可以直接排序
    kind: str
    deploy: bool = False

    @property
    def label(self) -> str:
        s = self.stamp
        when = f"v{self.version} {s[:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}:{s[12:14]}"
        return f"{when}（部署前）" if self.deploy else when


def parse(path: Path) -> Backup | None:
    match = _PATTERN.match(path.name)
    if match is None:
        return None
    return Backup(
        path=path,
        stem=match["stem"],
        version=match["version"],
        stamp=match["day"] + match["time"],
        kind=match["kind"],
        deploy=match["deploy"] is not None,
    )


def list_backups(kind: str, version: str | None = None) -> list[Backup]:
    """某一種備份檔, 新到舊; 給了 `version` 就只列那一版的。檔名不合格式的不列。"""
    found = [backup for path in BACKUP_DIR.glob("*") if (backup := parse(path))]
    return sorted(
        (b for b in found if b.kind == kind and (version is None or b.version == version)),
        key=lambda b: b.stamp,
        reverse=True,
    )


def to_prune(keep: int, *, deploy: bool = False) -> list[Path]:
    """保留最近 `keep` 組之後要刪除的檔案。以組為單位、依檔名的時間、不分版號。

    部署前的備份與其他備份各算各的: `deploy` 選要清哪一邊。
    """
    found = [
        backup
        for path in BACKUP_DIR.glob("*")
        if (backup := parse(path)) and backup.deploy == deploy
    ]
    stems = sorted({(b.stamp, b.stem) for b in found}, reverse=True)
    dropped = {stem for _, stem in stems[keep:]}
    return sorted(b.path for b in found if b.stem in dropped)
