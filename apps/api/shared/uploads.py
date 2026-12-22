"""上傳的檔案: 唯一的存檔入口與共用的檔案資料表。

    stored = await uploads.save("products", content, content_type="image/png", suffix=".png")
    product.image_id = stored.id        # 模組的資料表用外鍵指向 uploaded_files.id, 不存路徑

守住一件事: 資料庫裡的每一筆紀錄都指向一個完整存在的檔案。備份先匯出資料庫再打包檔案時,
兩邊因此對得上。

- 先寫暫存檔再改名, 檔案出現時一定是完整的; 檔案存好才新增紀錄。交易失敗時多出的是沒有紀錄的檔案。
- 檔名由這裡產生, 存好之後不再修改: 內容變了就存一個新的。
- 刪除: 模組只刪自己指向它的紀錄 (或清空欄位)。每天的清理記下檔案從什麼時候開始沒人參照,
  連續 `UNREFERENCED_RETENTION` 才刪紀錄, 檔案留到之後的清理才刪。
- 備份 (tools/commands/backup.py) 持有 `BACKUP_LOCK` 的期間, 清理整輪跳過:
  匯出資料庫到打包完檔案之間不會有檔案被刪。
"""

import asyncio
import os
import re
import shutil
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO

from pydantic import BaseModel, ConfigDict
from sqlalchemy import (
    BigInteger,
    ColumnClause,
    ColumnElement,
    and_,
    column,
    delete,
    exists,
    func,
    select,
    table,
    text,
    true,
    update,
)
from sqlalchemy.orm import Mapped, mapped_column

from shared.db.base import Entity
from shared.db.session import db

#: api 與 worker 容器都掛著這個 volume; 備份打包的也是它。
ROOT = Path("/app/uploads")
#: 沒人參照之後還留多久: 誤刪參照時還救得回來, 也遠長於一次備份。
UNREFERENCED_RETENTION = timedelta(days=7)
#: 沒有紀錄的檔案多舊才清: 要遠長於「存好檔案到交易提交」的時間。
ORPHAN_GRACE = timedelta(days=1)
#: 沒寫完的檔案放這裡, 寫完才改名搬進模組的目錄 (同一個 volume, 改名是一步完成)。
#: 備份打包時整個略過它: 打包途中消失的檔案會讓 tar 失敗。tools/commands/backup.py 用同一個名稱。
TEMP_DIR = ".tmp"
#: PostgreSQL 的 advisory lock; tools/commands/backup.py 用同一個值。
BACKUP_LOCK = 0x75706C6F616473

_MODULE = re.compile(r"[a-z][a-z0-9_]*")
_SUFFIX = re.compile(r"(\.[a-z0-9]{1,10})?")


class UploadedFile(Entity):
    __tablename__ = "uploaded_files"

    module: Mapped[str]
    #: 相對於 ROOT 的路徑。
    path: Mapped[str] = mapped_column(unique=True)
    size: Mapped[int] = mapped_column(BigInteger)
    content_type: Mapped[str]
    unreferenced_since: Mapped[datetime | None]


class StoredFile(BaseModel):
    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: uuid.UUID
    module: str
    size: int
    content_type: str


def _write(root: Path, relative: str, content: bytes | IO[bytes]) -> int:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    (root / TEMP_DIR).mkdir(exist_ok=True)
    temporary = root / TEMP_DIR / target.name
    try:
        with temporary.open("xb") as output:
            if isinstance(content, bytes):
                output.write(content)
            else:
                shutil.copyfileobj(content, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target.stat().st_size


async def save(
    module: str, content: bytes | IO[bytes], *, content_type: str, suffix: str = ""
) -> StoredFile:
    """存一個檔案並在目前的交易新增紀錄。`suffix` 是副檔名 (例如 `.png`), 可省略。"""
    if not _MODULE.fullmatch(module):
        raise ValueError(f"模組名稱只能是小寫英數與底線: {module!r}")
    if not _SUFFIX.fullmatch(suffix):
        raise ValueError(f"副檔名要是 . 加上 1 到 10 個小寫英數: {suffix!r}")
    file_id = uuid.uuid7()
    relative = f"{module}/{file_id.hex}{suffix}"
    size = await asyncio.to_thread(_write, ROOT, relative, content)
    record = UploadedFile(
        id=file_id, module=module, path=relative, size=size, content_type=content_type
    )
    db().add(record)
    await db().flush()
    return StoredFile.model_validate(record)


async def locate(file_id: uuid.UUID) -> Path | None:
    """檔案在磁碟上的位置; 沒有這筆紀錄時是 None。"""
    relative = await db().scalar(select(UploadedFile.path).where(UploadedFile.id == file_id))
    return None if relative is None else ROOT / relative


# ── 清理 ─────────────────────────────────────────────────────────────────────


async def _unreferenced() -> ColumnElement[bool]:
    """「沒有任何資料表指向這個檔案」的條件。參照的資料表從外鍵查, 模組不必另外宣告。"""
    references = await db().execute(
        text(
            "SELECT n.nspname, r.relname, a.attname"
            " FROM pg_constraint c"
            " JOIN pg_class r ON r.oid = c.conrelid"
            " JOIN pg_namespace n ON n.oid = r.relnamespace"
            " JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]"
            " WHERE c.contype = 'f' AND c.confrelid = 'uploaded_files'::regclass"
        )
    )
    conditions = []
    for schema, name, column_name in references:
        referrer: ColumnClause[uuid.UUID] = column(column_name)
        source = table(name, referrer, schema=schema)
        conditions.append(~exists().select_from(source).where(referrer == UploadedFile.id))
    return and_(true(), *conditions)


def _remove_orphans(root: Path, recorded: set[str], before: float) -> int:
    if not root.is_dir():
        return 0
    removed = 0
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        try:
            if not path.is_file() or path.stat().st_mtime >= before:
                continue
        except FileNotFoundError:  # 暫存檔剛好寫完被搬走
            continue
        if relative.parts[0] == TEMP_DIR or relative.as_posix() not in recorded:
            path.unlink(missing_ok=True)
            removed += 1
    return removed


async def sweep(now: datetime) -> tuple[int, int] | None:
    """清掉沒人參照的紀錄與沒有紀錄的檔案, 回傳 (刪掉的紀錄數, 刪掉的檔案數)。

    正在備份時不做任何事, 回傳 None。拿到的鎖到交易結束才放: 備份會等這一輪做完才開始。
    """
    if not await db().scalar(select(func.pg_try_advisory_xact_lock(BACKUP_LOCK))):
        return None
    # 先清磁碟: 這一輪刪掉的紀錄, 檔案留到下一輪 (刪紀錄的交易失敗時檔案還在)。
    recorded = set(await db().scalars(select(UploadedFile.path)))
    files = await asyncio.to_thread(
        _remove_orphans, ROOT, recorded, (now - ORPHAN_GRACE).timestamp()
    )

    unreferenced = await _unreferenced()
    await db().execute(
        update(UploadedFile)
        .where(UploadedFile.unreferenced_since.is_(None), unreferenced)
        .values(unreferenced_since=now)
    )
    await db().execute(
        update(UploadedFile)
        .where(UploadedFile.unreferenced_since.is_not(None), ~unreferenced)
        .values(unreferenced_since=None)
    )
    removed = await db().scalars(
        delete(UploadedFile)
        .where(UploadedFile.unreferenced_since < now - UNREFERENCED_RETENTION, unreferenced)
        .returning(UploadedFile.id)
    )
    return len(removed.all()), files
