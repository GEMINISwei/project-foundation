"""上傳的檔案: 先存好檔案才有紀錄, 不再被參照的檔案過一段時間才清掉。"""

import io
import os
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, text

from app.registry import ENABLED_MODULES
from shared import uploads
from shared.db.base import utc_now
from shared.db.session import engine, independent_session
from shared.jobs.builtin import BUILTIN_SCHEDULES
from shared.platform import event_bus, unit_of_work
from shared.uploads import UploadedFile

pytestmark = pytest.mark.integration

BUS = event_bus(ENABLED_MODULES)
DAY = timedelta(days=1)


@pytest.fixture
async def root(db_ready: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(uploads, "ROOT", tmp_path)
    return tmp_path


@pytest.fixture
async def refs(db_ready: None) -> AsyncIterator[None]:
    """模組的資料表照規則用外鍵指向檔案; 測試用一張臨時建立的表代替。"""
    async with engine().begin() as connection:
        await connection.execute(
            text(
                "CREATE TABLE test_upload_refs ("
                " id serial PRIMARY KEY,"
                " file_id uuid REFERENCES uploaded_files (id))"
            )
        )
    yield
    async with engine().begin() as connection:
        await connection.execute(text("DROP TABLE test_upload_refs"))


async def save(content: bytes = b"image", **kwargs: str) -> uploads.StoredFile:
    async with unit_of_work(BUS):
        return await uploads.save("products", content, content_type="image/png", **kwargs)


async def refer(file_id: uuid.UUID) -> None:
    async with engine().begin() as connection:
        await connection.execute(
            text("INSERT INTO test_upload_refs (file_id) VALUES (:id)"), {"id": file_id}
        )


async def forget(file_id: uuid.UUID) -> None:
    async with engine().begin() as connection:
        await connection.execute(
            text("DELETE FROM test_upload_refs WHERE file_id = :id"), {"id": file_id}
        )


async def sweep(days_later: float = 0) -> None:
    async with unit_of_work(BUS):
        await uploads.sweep(utc_now() + timedelta(days=days_later))


async def locate(file_id: uuid.UUID) -> Path | None:
    async with unit_of_work(BUS):
        return await uploads.locate(file_id)


async def row(file_id: uuid.UUID) -> UploadedFile | None:
    async with independent_session() as session:
        return await session.get(UploadedFile, file_id)


def files_under(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file())


def age(path: Path, days: float) -> None:
    stamp = (utc_now() - timedelta(days=days)).timestamp()
    os.utime(path, (stamp, stamp))


async def test_a_saved_file_is_complete_on_disk_and_recorded(root, refs):
    stored = await save(b"\x89PNG data", suffix=".png")

    path = await locate(stored.id)
    assert path is not None
    assert path.read_bytes() == b"\x89PNG data"
    assert path.parent == root / "products"
    assert path.suffix == ".png"
    assert files_under(root) == [path]
    found = await row(stored.id)
    assert found is not None
    assert (found.size, found.content_type, found.module) == (9, "image/png", "products")


async def test_a_file_object_can_be_saved_as_well_as_bytes(root, refs):
    async with unit_of_work(BUS):
        stored = await uploads.save("products", io.BytesIO(b"streamed"), content_type="text/plain")

    path = await locate(stored.id)
    assert path is not None
    assert path.read_bytes() == b"streamed"


async def test_every_save_gets_its_own_file(root, refs):
    first, second = await save(b"same"), await save(b"same")

    assert first.id != second.id
    assert await locate(first.id) != await locate(second.id)


async def test_a_rolled_back_save_leaves_a_file_but_no_record(root, refs):
    # 檔案一定先於紀錄存在: 交易失敗時多出的是沒有紀錄的檔案, 不會是指向不存在檔案的紀錄。
    with pytest.raises(RuntimeError):
        async with unit_of_work(BUS):
            stored = await uploads.save("products", b"lost", content_type="image/png")
            raise RuntimeError("boom")

    assert await row(stored.id) is None
    assert len(files_under(root)) == 1


@pytest.mark.parametrize("module", ["", "Products", "../etc", "a/b", "1abc"])
async def test_a_module_name_that_is_not_a_plain_identifier_is_refused(root, module):
    with pytest.raises(ValueError):
        async with unit_of_work(BUS):
            await uploads.save(module, b"x", content_type="image/png")
    assert files_under(root) == []


@pytest.mark.parametrize("suffix", ["png", ".PNG/../x", "./", ".a-b", ".toolongsuffix"])
async def test_a_suffix_that_is_not_a_short_extension_is_refused(root, suffix):
    with pytest.raises(ValueError):
        await save(suffix=suffix)
    assert files_under(root) == []


async def test_a_missing_file_id_locates_nothing(root):
    assert await locate(uuid.uuid4()) is None


async def test_a_referenced_file_is_never_removed(root, refs):
    stored = await save()
    await refer(stored.id)

    await sweep()
    await sweep(days_later=30)
    await sweep(days_later=31)

    assert await row(stored.id) is not None
    assert len(files_under(root)) == 1


async def test_an_unreferenced_file_is_kept_for_the_retention_period(root, refs):
    stored = await save()

    await sweep()
    await sweep(days_later=6.9)

    assert await row(stored.id) is not None
    assert len(files_under(root)) == 1


async def test_an_unreferenced_file_is_removed_after_the_retention_period(root, refs):
    stored = await save()
    await sweep()

    await sweep(days_later=7.1)
    assert await row(stored.id) is None

    # 紀錄先刪, 檔案在之後的清理才刪: 刪紀錄的交易失敗時, 檔案還在。
    age(files_under(root)[0], days=2)
    await sweep(days_later=7.2)
    assert files_under(root) == []


async def test_the_retention_period_counts_from_when_the_reference_went_away(root, refs):
    stored = await save()
    await refer(stored.id)
    await sweep()

    await forget(stored.id)
    await sweep(days_later=10)
    await sweep(days_later=16.9)

    assert await row(stored.id) is not None


async def test_a_file_referenced_again_starts_over(root, refs):
    stored = await save()
    await sweep()
    await sweep(days_later=5)
    await refer(stored.id)
    await sweep(days_later=6)
    await forget(stored.id)

    await sweep(days_later=8)
    await sweep(days_later=13.9)

    assert await row(stored.id) is not None


async def test_a_new_file_without_a_record_is_left_alone(root, refs):
    # 可能是存好檔案、交易還沒提交的那一刻。
    (root / "products").mkdir()
    (root / "products" / "pending").write_bytes(b"x")

    await sweep()

    assert len(files_under(root)) == 1


async def test_an_old_file_without_a_record_is_removed(root, refs):
    (root / "products").mkdir()
    orphan = root / "products" / "orphan"
    orphan.write_bytes(b"x")
    age(orphan, days=2)

    await sweep()

    assert files_under(root) == []


async def test_an_old_unfinished_temporary_file_is_removed(root, refs):
    (root / "products").mkdir()
    temporary = root / "products" / f"{uploads.TEMP_PREFIX}abc"
    temporary.write_bytes(b"half")
    fresh = root / "products" / f"{uploads.TEMP_PREFIX}def"
    fresh.write_bytes(b"half")
    age(temporary, days=2)

    await sweep()

    assert files_under(root) == [fresh]


async def test_a_sweep_without_an_uploads_directory_does_nothing(db_ready, tmp_path, monkeypatch):
    monkeypatch.setattr(uploads, "ROOT", tmp_path / "missing")

    await sweep()

    async with independent_session() as session:
        assert (await session.scalars(select(UploadedFile))).all() == []


async def test_nothing_is_removed_while_a_backup_holds_the_lock(root, refs):
    # 備份先匯出資料庫再打包檔案: 這段期間刪掉的檔案, 會變成備份裡有紀錄卻沒有檔案。
    stored = await save()
    await sweep()
    (root / "products" / "orphan").write_bytes(b"x")
    age(root / "products" / "orphan", days=2)

    async with engine().connect() as backup:
        await backup.execute(text("SELECT pg_advisory_lock(:key)"), {"key": uploads.BACKUP_LOCK})
        await sweep(days_later=8)
        assert await row(stored.id) is not None
        assert len(files_under(root)) == 2
        await backup.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": uploads.BACKUP_LOCK})

    await sweep(days_later=8)
    assert await row(stored.id) is None
    assert len(files_under(root)) == 1


def test_the_sweep_runs_every_day():
    assert any(item.job.name == "platform.cleanup_uploads" for item in BUILTIN_SCHEDULES)
