"""在有資料的資料庫上逐支升級 migration。

其他測試從空的資料庫升級: 往有資料的表加 NOT NULL 欄位之類的 migration 在那裡會通過,
到了正式環境才失敗, 而且那時服務已經停了。
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import (
    JSON,
    Column,
    Connection,
    MetaData,
    Table,
    func,
    insert,
    make_url,
    select,
    text,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.cli import alembic_config
from shared.settings import settings

pytestmark = pytest.mark.integration

#: 每張表兩筆: 只有一筆的話, 新增唯一約束時看不出既有的資料會重複。
ROWS = 2
#: 依型別產生的值不符合約束 (CHECK、特定格式) 時, 在這裡指定: "資料表.欄位" → 每一筆的值。
SAMPLE_VALUES: dict[str, tuple[Any, Any]] = {}


def sample_value(connection: Connection, column: Column[Any], row: int) -> Any:
    name = f"{column.table.name}.{column.name}"
    if name in SAMPLE_VALUES:
        return SAMPLE_VALUES[name][row]
    for key in column.foreign_keys:
        parents = connection.scalars(select(key.column).order_by(key.column).limit(ROWS)).all()
        return parents[row % len(parents)]
    if isinstance(column.type, JSON):
        return {}
    length = getattr(column.type, "length", None)
    by_type: dict[type, Any] = {
        uuid.UUID: uuid.uuid4(),
        str: f"{row}-sample"[:length],
        bool: False,
        int: row,
        float: float(row),
        Decimal: Decimal(row),
        datetime: datetime.now(UTC),
        date: date(2026, 1, 1 + row),
        list: [],
        bytes: bytes([row]),
    }
    python_type = column.type.python_type
    if python_type not in by_type:
        pytest.fail(f"不知道怎麼產生 {name} ({column.type}) 的資料, 請加進 SAMPLE_VALUES")
    return by_type[python_type]


def fill_table(connection: Connection, table: Table) -> None:
    if connection.scalar(select(func.count()).select_from(table)):
        return
    # 可以是空值的欄位留空: 之後改成 NOT NULL 卻沒有回填時才會失敗。
    required = [
        column
        for column in table.columns
        if not column.nullable
        and column.server_default is None
        and column.identity is None
        and column.computed is None
    ]
    for row in range(ROWS):
        values = {column.name: sample_value(connection, column, row) for column in required}
        try:
            connection.execute(insert(table).values(values))
        except DBAPIError as error:
            pytest.fail(f"產生的資料不符合 {table.name} 的約束, 請加進 SAMPLE_VALUES: {error.orig}")


def fill_every_table(connection: Connection) -> None:
    metadata = MetaData()
    metadata.reflect(connection)
    for table in metadata.sorted_tables:
        if table.name != "alembic_version":
            fill_table(connection, table)


async def upgrade_with_data(config: Config) -> None:
    """從第一支開始逐支升級, 每一支執行之前所有的表都有資料。"""
    engine = create_async_engine(settings.postgres_url)
    try:
        for script in reversed(list(ScriptDirectory.from_config(config).walk_revisions())):
            async with engine.begin() as connection:
                await connection.run_sync(fill_every_table)
            try:
                # alembic 自己開事件迴圈, 不能在已經在跑的迴圈裡直接呼叫。
                await asyncio.to_thread(command.upgrade, config, script.revision)
            except DBAPIError as error:
                pytest.fail(f"{script.path} 在有資料的資料庫上失敗: {error.orig}")
        # 最新的結構也填一次: 產生不出資料的欄位在加進來的當下就要處理, 不是留給下一支。
        async with engine.begin() as connection:
            await connection.run_sync(fill_every_table)
    finally:
        await engine.dispose()


@pytest.fixture
async def empty_database(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """同一個 PostgreSQL 裡另開一個空的資料庫, 不影響其他測試用的那一個。"""
    name = f"migrations_{uuid.uuid4().hex}"
    url = make_url(settings.postgres_url)
    server = create_async_engine(url, isolation_level="AUTOCOMMIT")
    async with server.connect() as connection:
        await connection.execute(text(f"CREATE DATABASE {name}"))
    monkeypatch.setattr(
        settings, "postgres_url", url.set(database=name).render_as_string(hide_password=False)
    )
    yield
    async with server.connect() as connection:
        await connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
    await server.dispose()


async def test_every_migration_upgrades_a_database_that_already_has_data(empty_database):
    await upgrade_with_data(alembic_config())


def write_migration(directory: Path, revision: str, down_revision: str | None, sql: str) -> None:
    (directory / f"{revision}.py").write_text(
        "from alembic import op\n"
        f"revision = {revision!r}\ndown_revision = {down_revision!r}\n"
        f"def upgrade():\n    op.execute({sql!r})\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("statement", "reason"),
    [
        ("ALTER TABLE samples ADD COLUMN phone varchar NOT NULL", "contains null values"),
        ("ALTER TABLE samples ALTER COLUMN note SET NOT NULL", "contains null values"),
        (
            "ALTER TABLE samples ADD COLUMN phone varchar DEFAULT '' UNIQUE",
            "could not create unique index",
        ),
    ],
)
async def test_a_migration_that_breaks_on_existing_data_is_caught(
    empty_database, tmp_path, statement, reason
):
    # 只用暫存目錄裡的 migration, 不隨專案的資料表改變。
    write_migration(
        tmp_path, "first", None, "CREATE TABLE samples (id uuid PRIMARY KEY, note text)"
    )
    write_migration(tmp_path, "unsafe", "first", statement)
    config = alembic_config()
    config.set_main_option("version_locations", str(tmp_path))
    with pytest.raises(pytest.fail.Exception, match=reason):
        await upgrade_with_data(config)
