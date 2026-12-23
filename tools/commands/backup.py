"""make backup: 備份與還原。

    make backup                         備份資料庫、上傳的檔案與當下的 log (存在 backups/)
    make backup prune <組數>            只保留最近幾組備份 (部署前的備份另外算)
    make backup prune deploy <組數>     只保留最近幾組部署前的備份
    make backup schedule                顯示定期備份的排程與最近一次的結果
    make backup schedule <時間> <組數>  每天定期備份, 例: 0200 10、0200,1400 7 (照 TIMEZONE)
    make backup schedule off            停用定期備份
    make backup restore all [檔案]      一次還原同一組的資料庫與上傳的檔案 (檔案給 .dump 那一份)
    make backup restore db [檔案]       還原資料庫 (只接受目前版本的備份)
    make backup restore uploads [檔案]  還原上傳的檔案 (任何版本的備份都可以)

備份不停服務: 先匯出資料庫, 再打包上傳的檔案。上傳的檔案一定先於紀錄存在, 而上傳檔案的清理
在備份持有鎖的期間整輪跳過 (apps/api/shared/uploads.py), 所以資料庫那一份裡的每一筆紀錄,
檔案那一份都找得到。
資料庫與上傳的檔案都成功才留下這一組備份。

還原之前一定先完整備份一次: 選錯檔案還退得回來。目前的資料壞到匯不出來時, 改成把資料目錄
原封不動複製一份 (backups/*.pgdata.tar) 再還原。還原失敗時服務維持停止, 不會自動接回流量。
只需要 postgres 在執行, 所以部署失敗後停在維護狀態時一樣能還原。

整個系統要退回某個時間點時用 restore all: 資料庫的紀錄會指到上傳的檔案, 兩邊要來自同一組備份,
而且在同一次停機裡換完。還原資料庫之後所有人都要重新登入 (還原前簽發的登入憑證全部失效)。
"""

from __future__ import annotations

import os
import subprocess
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from tools import backup_schedule, backups
from tools.compose import (
    WRITERS,
    container,
    container_running,
    containers,
    describe,
    entry_responds,
    paused,
    running_containers,
    wait_for_containers,
)
from tools.env import app_version, confirm, fail, load_env, require_env, require_mode

USAGE = (__doc__ or "").split("\n\n")[1]
UPLOADS_DIR = "/app/uploads"
#: 與 apps/api/shared/uploads.py 的 BACKUP_LOCK 相同。
BACKUP_LOCK = 0x75706C6F616473
#: 與 apps/api/shared/uploads.py 的 TEMP_DIR 相同。存檔先寫在這裡再改名搬走, 打包途中檔案會消失,
#: tar 讀不到就整次失敗; 只排除檔名不夠 (tar 先讀檔案資訊才判斷排除), 要整個目錄略過。
#: 暫存檔沒有紀錄指向它, 不必備份。
UPLOAD_TEMP_DIR = ".tmp"
LOGGED_SERVICES = ("nginx", "web", "api", "worker", "postgres")


def volume(env: dict[str, str], name: str) -> str:
    return f"{env['COMPOSE_PROJECT_NAME']}_{env['MODE']}_{name}"


def volume_command(
    env: dict[str, str], name: str, path: str, *command: str, writable: bool = False
) -> list[str]:
    """把一個 volume 掛在 `path` 上執行指令。用一次性的容器: 服務停著的時候也要能備份與還原。"""
    postgres = container(env, "postgres")
    image = subprocess.run(
        ["docker", "inspect", "--format", "{{.Config.Image}}", postgres],
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    mount = f"{volume(env, name)}:{path}{'' if writable else ':ro'}"
    # 借用 postgres 的映像檔: 主機上一定有, 不必為了 tar 再拉一個。
    return ["docker", "run", "--rm", "-i", "--entrypoint", "", "-v", mount, image, *command]


def uploads_command(env: dict[str, str], *command: str, writable: bool = False) -> list[str]:
    return volume_command(env, "uploads", UPLOADS_DIR, *command, writable=writable)


def dump_to(path: Path, command: list[str]) -> None:
    with path.open("wb") as output:
        subprocess.run(command, stdout=output, check=True)


def save_logs(env: dict[str, str], path: Path) -> None:
    with tempfile.TemporaryDirectory() as directory:
        for name in (name for service in LOGGED_SERVICES for name in containers(env, service)):
            with (Path(directory) / f"{name}.log").open("wb") as output:
                subprocess.run(
                    ["docker", "logs", "--timestamps", name],
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    check=True,
                )
        with tarfile.open(path, "w:gz") as archive:
            archive.add(directory, arcname=".")
    print(f"已備份：{path.relative_to(backups.BACKUP_DIR.parent)}")


@contextmanager
def backup_lock(env: dict[str, str]) -> Iterator[None]:
    """持有期間上傳檔案的清理整輪跳過; 清理正在跑時, 等它做完才拿得到。

    鎖跟著這條連線: 備份中斷、行程結束時連線斷掉, 鎖就釋放, 不會卡住之後的清理。
    """
    script = 'exec psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -Atq -v lock="$1"'
    session = subprocess.Popen(
        [
            "docker",
            "exec",
            "-i",
            container(env, "postgres"),
            "sh",
            "-c",
            script,
            "sh",
            str(BACKUP_LOCK),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    stdin, stdout = session.stdin, session.stdout
    if stdin is None or stdout is None:
        raise RuntimeError("psql 的輸入輸出沒有開成功")
    try:
        stdin.write("SELECT 'locked' FROM pg_advisory_lock(:lock);\n")
        stdin.flush()
        if stdout.readline().strip() != "locked":
            # 與 pg_dump 失敗同一種錯誤: 還原時資料庫匯不出來, 照樣改走原始資料的複製。
            raise subprocess.CalledProcessError(1, "pg_advisory_lock")
        yield
    finally:
        stdin.close()
        session.wait()


def backup_all(env: dict[str, str], *, deploy: bool = False) -> None:
    """`deploy` 是部署前的備份: 檔名多一段 `_deploy`, 與其他備份分開清理。"""
    if not container_running(env, "postgres"):
        fail(f"{container(env, 'postgres')} 沒有在執行，請先 make start")
    backups.ensure_private_dir()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = "_deploy" if deploy else ""
    stem = backups.BACKUP_DIR / f"{env['COMPOSE_PROJECT_NAME']}_v{app_version()}_{stamp}{suffix}"
    dump, uploads = (stem.with_name(f"{stem.name}.{kind}") for kind in ("dump", "tar"))
    # 先寫到 .partial, 兩份都成功才一起改名: 任何一份失敗都不會留下看起來完整的半組備份。
    partial = {final: final.with_name(final.name + ".partial") for final in (dump, uploads)}
    pg_dump = 'exec pg_dump -Fc --no-owner --no-acl -U "$POSTGRES_USER" -d "$POSTGRES_DB"'

    # 順序不能換: 先匯出資料庫, 之後才新增的紀錄不在這一份裡, 打包時多出來的檔案沒有紀錄指向它。
    with backup_lock(env):
        try:
            dump_to(
                partial[dump], ["docker", "exec", container(env, "postgres"), "sh", "-c", pg_dump]
            )
            # 不壓縮: 圖片與影片本身已經壓過。
            exclude = f"--exclude=./{UPLOAD_TEMP_DIR}"
            dump_to(
                partial[uploads],
                uploads_command(env, "tar", "-C", UPLOADS_DIR, exclude, "-cf", "-", "."),
            )
            for final, temporary in partial.items():
                temporary.replace(final)
                print(f"已備份：{final.relative_to(backups.BACKUP_DIR.parent)}")
        finally:
            for temporary in partial.values():
                temporary.unlink(missing_ok=True)
        try:
            save_logs(env, stem.with_name(stem.name + ".logs.tar.gz"))
        except (subprocess.CalledProcessError, OSError):
            print("警告：log 沒有備份成功（資料庫與上傳的檔案已備份）")


def raw_copy(env: dict[str, str]) -> None:
    """匯不出來 (資料損壞) 時的退路: 停下資料庫, 把資料目錄與上傳的檔案原封不動複製一份。

    不經過 pg_dump, 所以壞掉的資料也留得住。要用它時: 停下 postgres, 把 .pgdata.tar 的內容
    解回資料 volume。檔名不是一般備份的格式, make backup prune 不會清掉它。
    """
    print("目前的資料匯不出來（可能已經損壞），改成保留一份原始資料再還原")
    backups.ensure_private_dir()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = f"{env['COMPOSE_PROJECT_NAME']}_v{app_version()}_{stamp}"
    data, uploads = (backups.BACKUP_DIR / f"{stem}.{kind}" for kind in ("pgdata.tar", "tar"))
    postgres = container(env, "postgres")
    copy_data = volume_command(env, "postgres_data", "/data", "tar", "-C", "/data", "-cf", "-", ".")
    copy_uploads = uploads_command(env, "tar", "-C", UPLOADS_DIR, "-cf", "-", ".")
    # 資料目錄要在資料庫停著的時候複製, 才是一致的一份。
    subprocess.run(["docker", "stop", postgres], check=True, capture_output=True)
    try:
        dump_to(data, copy_data)
        dump_to(uploads, copy_uploads)
    finally:
        subprocess.run(["docker", "start", postgres], check=True, capture_output=True)
    pending = wait_for_containers([postgres])
    if pending:
        fail(f"資料庫沒有恢復正常：{describe(pending)}（原始資料已保留在 {data.name}）")
    for path in (data, uploads):
        print(f"已保留原始資料：{path.relative_to(backups.BACKUP_DIR.parent)}")


def is_fresh_host(env: dict[str, str]) -> bool:
    result = subprocess.run(
        ["docker", "volume", "ls", "-q"], capture_output=True, text=True, check=True
    )
    return volume(env, "postgres_data") not in result.stdout.split()


def choose(kind: str, version: str | None) -> Path:
    found = backups.list_backups(kind, version)
    if not found:
        scope = f" v{version} " if version else ""
        fail(f"backups/ 裡沒有{scope}的備份")
    print("備份（新到舊）：")
    for index, backup in enumerate(found, start=1):
        print(f"  {index}) {backup.label}")
    answer = input("選擇編號：").strip()
    if not answer.isdigit() or not 1 <= int(answer) <= len(found):
        fail("無效的編號")
    return found[int(answer) - 1].path


def restore(env: dict[str, str], target: str, file: str | None) -> None:
    # 整組還原以資料庫那一份為準, 上傳的檔案取同一組的另一半。
    kind = "tar" if target == "uploads" else "dump"
    version = None if target == "uploads" else app_version()
    path = Path(file).resolve() if file else choose(kind, version)
    backup = backups.parse(path)
    if not path.is_file() or backup is None or backup.kind != kind:
        fail(f"不是有效的備份檔：{path}（檔名應為 <專案>_v<版號>_<日期>_<時間>.{kind}）")
    if version and backup.version != version:
        # 別版的資料表結構可能跟目前的程式對不上。
        fail(f"這是 v{backup.version} 的備份，目前是 v{version}；先部署回 v{backup.version} 再還原")
    other = {"dump": "tar", "tar": "dump"}[kind]
    sibling = path.with_name(f"{backup.stem}.{other}")
    if target == "all" and not sibling.is_file():
        fail(f"這一組備份少了上傳檔案的那一半：{sibling.name}")
    what = {"db": "資料庫的資料", "uploads": "所有上傳的檔案", "all": "資料庫與所有上傳的檔案"}
    confirm(f"將先完整備份一次，再以 {backup.label} 的備份取代目前{what[target]}，確定？")
    stopped_version = None if target == "uploads" else stop_other_version(env, backup.version)
    apply_restore(env, target, path)
    print(f"還原完成：{backup.label}")
    if target != "uploads":
        print("所有人都要重新登入：還原前簽發的登入憑證已經全部失效")
    if target != "all" and sibling.is_file():
        # 資料庫的紀錄會指到上傳的檔案: 兩邊要來自同一組備份才對得起來。
        other_target = "uploads" if target == "db" else "db"
        print(f"同一組備份的另一半還沒還原：make backup restore {other_target} {sibling}")
    if stopped_version:
        print(
            f"服務維持停止（原本執行的是{stopped_version}）：make start 啟動 v{backup.version}；"
            f"接了自動部署的主機改成對 v{backup.version} 按 Run workflow"
        )


def stop_other_version(env: dict[str, str], version: str) -> str | None:
    """執行中的程式不是這一版時, 還原前就停掉服務並回傳它的版本 (給人看的文字)。

    還原完只會開回還原過程自己停掉的服務 (`paused`), 所以先停下的不會接上結構對不上的資料庫。
    """
    if not container_running(env, "api"):
        return None
    script = "from app.version import APP_VERSION; print(APP_VERSION)"
    running = subprocess.run(
        ["docker", "exec", container(env, "api"), "python", "-c", script],
        # api 反覆重啟時讀不到: 那正是需要還原的時候, 不能擋下, 當成別的版本處理。
        check=False,
        text=True,
        capture_output=True,
    ).stdout.strip()
    if running == version:
        return None
    active = running_containers()
    for name in (name for service in WRITERS for name in containers(env, service)):
        if name in active:
            subprocess.run(["docker", "stop", name], check=True, capture_output=True)
    return f" v{running}" if running else "讀不到版本的程式"


AUTH_VERSION_MAX = "SELECT COALESCE(max(auth_version), 0) FROM users"
# 上傳檔案的切換。原本的檔案先移到 .previous, 新的放進來, 完成才刪掉原本的: 中途中斷
# (機器當掉) 時原本的檔案還在, 下一次還原一開始就把它們放回去。
#   .restoring  解開的新檔案; 還在就代表切換沒做完
#   .previous   原本的檔案
#   .swapping   原本的檔案已經全部移走、開始放新的 (這之後目錄裡的東西都是新的)
UPLOADS_SWAP = r"""
set -e
dir="$1"; new="$dir/.restoring"; old="$dir/.previous"; swapping="$dir/.swapping"
keep() {
    find "$dir" -mindepth 1 -maxdepth 1 \
        ! -name .restoring ! -name .previous ! -name .swapping "$@"
}
# 把 find 選到的東西搬進目錄 $1。用 `+` 不用 `\;`: 後者會吞掉 mv 的失敗, find 照樣以 0 結束,
# 腳本就會繼續往下把還沒搬走的東西刪掉。
move_to() { target="$1"; shift; "$@" -exec sh -c 'mv -- "$@" "$0"' "$target" {} +; }
if [ -d "$old" ]; then
    if [ -d "$new" ]; then
        [ ! -e "$swapping" ] || keep -exec rm -rf {} +
        move_to "$dir" find "$old" -mindepth 1 -maxdepth 1
        # rmdir 而不是 rm -rf: 還有東西沒搬回來就停在這裡, 原本的檔案留著。
        rmdir "$old"
    else
        rm -rf "$old"
    fi
fi
rm -rf "$new" "$swapping"
mkdir "$new"
tar -C "$new" -xf - || { rm -rf "$new"; exit 1; }
mkdir "$old"
move_to "$old" keep
[ -z "$(keep | head -n 1)" ]
touch "$swapping"
move_to "$dir" find "$new" -mindepth 1 -maxdepth 1
rmdir "$new"
rm -rf "$old" "$swapping"
"""

# 還原資料庫與調高 auth_version 在同一個交易裡 ($1 是調高的語句, 讀不到還原前的值時是空的):
# 分成兩步的話, 還原成立、調高之前中斷再重試, 讀到的「還原前的最大值」已經是倒退過的。
# 先把備份檔轉成 SQL 再整份交給 psql: pg_restore 自己的 --single-transaction 夾不進額外的語句。
# 先清空 public: --clean 只刪備份裡有的物件, 較新的版本多出來的資料表會留下,
# 它的外鍵還會擋下舊表的刪除。
# 重建時的擁有者與權限照 PostgreSQL 的預設。--clean 照樣要留: 它負責 public 以外的 schema。
DATABASE_RESTORE = r"""
set -e
sql="$(mktemp)"
trap 'rm -f "$sql"' EXIT
cat > "$sql" <<'SQL'
SET client_min_messages = warning;
DROP SCHEMA public CASCADE;
CREATE SCHEMA public AUTHORIZATION pg_database_owner;
GRANT USAGE ON SCHEMA public TO PUBLIC;
SQL
pg_restore --clean --if-exists --no-owner --no-acl -f - >> "$sql"
[ -z "$1" ] || printf '%s\n' "$1" >> "$sql"
psql -v ON_ERROR_STOP=1 --single-transaction -q \
    -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f "$sql" > /dev/null
"""


def _restore_database(env: dict[str, str], path: Path) -> None:
    # 還原會讓 auth_version 倒退回備份當時, 已經撤銷的登入憑證在到期前會再次有效。只加一不夠
    # (備份之後撤銷過兩次以上的帳號, 中間那張憑證還是會復活), 所以先記下還原前的最大值。
    # 這裡直接下 SQL: api 這時是停著的, 沒有容器可以執行它的管理指令。
    try:
        floor: int | None = int(_psql(env, AUTH_VERSION_MAX))
    except (subprocess.CalledProcessError, ValueError):
        floor = None  # 資料庫壞到讀不出來正是需要還原的時候, 不能因此擋下還原。

    # floor 是剛從資料庫讀出來並轉成 int 的數字, 不是外部輸入。
    # 要寫 public.users: 備份檔轉出來的 SQL 一開始就把 search_path 清空了。
    raise_versions = (
        ""
        if floor is None
        else f"UPDATE public.users SET auth_version = GREATEST(auth_version, {floor}) + 1;"  # noqa: S608  # 只代入 int
    )
    postgres = container(env, "postgres")
    _pipe(
        path, ["docker", "exec", "-i", postgres, "sh", "-c", DATABASE_RESTORE, "sh", raise_versions]
    )
    if floor is None:
        print(
            "警告：讀不到還原前的 auth_version，沒辦法保證舊的登入憑證失效。"
            "請換掉 .env 的 JWT_SECRET_KEY 再啟動（docs/foundation/operations.md〈帳號〉）"
        )


def _restore_uploads(env: dict[str, str], path: Path) -> None:
    command = uploads_command(env, "sh", "-c", UPLOADS_SWAP, "_", UPLOADS_DIR, writable=True)
    _pipe(path, command)


def _pipe(path: Path, command: list[str]) -> None:
    with path.open("rb") as source:
        if subprocess.run(command, stdin=source, check=False).returncode != 0:
            fail("還原失敗（原因見上方訊息）：資料維持還原之前的樣子")


def apply_restore(env: dict[str, str], target: str, path: Path) -> None:
    """實際還原, 不問確認: 人下的指令由 `restore()` 先問過, 自動化的驗證直接呼叫這裡。

    `all` 時 path 是資料庫那一份, 上傳的檔案取同一組的另一半; 兩邊在同一次停機裡做完,
    中間不恢復服務 (否則使用者會碰到新的資料庫配舊的檔案)。
    """
    # 還原期間不能有任何東西讀寫資料; 失敗時狀態不明, 服務維持停止等人確認。
    with paused(env, WRITERS, resume_on_failure=False):
        try:
            backup_all(env)
        except subprocess.CalledProcessError:
            # 資料壞到匯不出來正是最需要還原的時候: 不擋下還原, 改成把原始資料原封不動留一份。
            raw_copy(env)
        if target in ("db", "all"):
            _restore_database(env, path)
        if target == "uploads":
            _restore_uploads(env, path)
        elif target == "all":
            _restore_uploads(env, path.with_suffix(".tar"))


ROUNDTRIP_MARKER = "backup_roundtrip_marker"
# 備份之後才出現的資料: 用平台自己的資料表, 不依賴任何模組。
MARKER_INSERT = (
    "INSERT INTO audit_logs (id, created_at, event, actor_id, ip, request_id, committed, data) "
    "VALUES (gen_random_uuid(), now(), 'backup_roundtrip_marker', '-', '-', '-', true, '{}')"
)
MARKER_COUNT = "SELECT count(*) FROM audit_logs WHERE event = 'backup_roundtrip_marker'"
# 備份之後的新版才有的資料表: 外鍵指向備份裡的表, 還原時最容易擋住舊表的刪除。
NEWER_TABLE = "backup_roundtrip_newer"
NEWER_TABLE_CREATE = f"CREATE TABLE {NEWER_TABLE} (user_id uuid REFERENCES users (id))"
NEWER_TABLE_EXISTS = f"SELECT to_regclass('public.{NEWER_TABLE}') IS NOT NULL"


def _psql(env: dict[str, str], query: str) -> str:
    script = 'exec psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -Atqc "$1"'
    command = ["docker", "exec", container(env, "postgres"), "sh", "-c", script, "sh", query]
    return subprocess.run(command, check=True, text=True, capture_output=True).stdout.strip()


def _marker_file_exists(env: dict[str, str]) -> bool:
    command = uploads_command(env, "test", "-e", f"{UPLOADS_DIR}/.{ROUNDTRIP_MARKER}")
    return subprocess.run(command, check=False).returncode == 0


def _started_at(env: dict[str, str]) -> dict[str, str]:
    names = [name for service in WRITERS for name in containers(env, service)]
    command = ["docker", "inspect", "--format", "{{.Name}} {{.State.StartedAt}}", *names]
    return dict(
        line.split(" ", 1)
        for line in subprocess.run(command, check=True, text=True, capture_output=True)
        .stdout.strip()
        .splitlines()
    )


def verify_roundtrip(env: dict[str, str]) -> None:
    """實際備份、改資料、再還原, 確認資料回到備份當時的樣子 (make e2e check 呼叫)。

    還原指令壞掉的時候沒有任何症狀, 要到真的需要還原才會發現; 所以每次 CI 都對拋棄式的環境
    實際做一次。備份檔寫在暫存目錄, 不留在 backups/。
    """
    original = backups.BACKUP_DIR
    with tempfile.TemporaryDirectory() as directory:
        backups.BACKUP_DIR = Path(directory)
        try:
            started = _started_at(env)
            backup_all(env)
            if _started_at(env) != started:
                fail("備份還原驗證：備份期間服務被重啟了，備份應該不停服務")
            dump = backups.list_backups("dump")[0].path

            _psql(env, MARKER_INSERT)
            _psql(env, NEWER_TABLE_CREATE)
            marker_file = f"{UPLOADS_DIR}/.{ROUNDTRIP_MARKER}"
            subprocess.run(uploads_command(env, "touch", marker_file, writable=True), check=True)
            if _psql(env, MARKER_COUNT) != "1" or not _marker_file_exists(env):
                fail("備份還原驗證：標記沒有寫進去，驗證本身有問題")

            apply_restore(env, "all", dump)

            if _psql(env, MARKER_COUNT) != "0":
                fail("備份還原驗證：資料庫還原之後，備份之後才新增的紀錄還在")
            if _psql(env, NEWER_TABLE_EXISTS) != "f":
                fail("備份還原驗證：資料庫還原之後，備份之後才建立的資料表還在")
            if _marker_file_exists(env):
                fail("備份還原驗證：上傳的檔案還原之後，備份之後才新增的檔案還在")
            if not entry_responds(env):
                fail("備份還原驗證：還原之後入口沒有回應")
        finally:
            backups.BACKUP_DIR = original
    print("備份還原驗證：通過")


def prune(keep: int, *, deploy: bool) -> None:
    doomed = backups.to_prune(keep, deploy=deploy)
    for path in doomed:
        os.remove(path)
    print(f"{'部署前的備份' if deploy else ''}保留最近 {keep} 組，刪除 {len(doomed)} 個檔案")


def schedule(env: dict[str, str], args: list[str]) -> None:
    project = env["COMPOSE_PROJECT_NAME"]
    if not backup_schedule.available():
        fail("這台主機沒有 crontab，請先安裝 cron")
    if args == ["off"]:
        removed = backup_schedule.remove(project)
        print("已停用定期備份" if removed else "本來就沒有定期備份")
    elif len(args) == 2:
        plan = backup_schedule.parse(*args)
        backup_schedule.install(project, plan)
        print(f"定期備份：{plan.summary}（時間照 .env 的 TIMEZONE）")
    elif not args:
        current = backup_schedule.current(project)
        print(f"定期備份：{current.summary if current else '沒有設定'}")
        last = backup_schedule.last_result()
        if last:
            print(f"最近一次：{'成功' if last[0] else '失敗'} {last[1]:%Y-%m-%d %H:%M}")
    else:
        fail(USAGE)


def scheduled(env: dict[str, str], args: list[str]) -> None:
    """cron 每小時呼叫一次; 只有 .env 的 TIMEZONE 當地時間是設定的時刻才備份。"""
    if len(args) != 2:
        fail(USAGE)
    plan = backup_schedule.parse(*args)
    timezone = env.get("TIMEZONE") or "Asia/Taipei"
    if backup_schedule.is_due(plan, datetime.now().astimezone(), timezone):
        backup_schedule.run_backup(plan)


def run(_name: str, args: list[str]) -> None:
    env = load_env()
    require_env(env, "COMPOSE_PROJECT_NAME")
    require_mode(env)
    if not args:
        backup_all(env)
    elif len(args) == 2 and args[0] == "prune" and args[1].isdigit() and int(args[1]) > 0:
        prune(int(args[1]), deploy=False)
    elif (
        args[:2] == ["prune", "deploy"]
        and len(args) == 3
        and args[2].isdigit()
        and int(args[2]) > 0
    ):
        prune(int(args[2]), deploy=True)
    elif args[0] == "schedule":
        schedule(env, args[1:])
    elif args[0] == "scheduled":
        scheduled(env, args[1:])
    elif len(args) in (2, 3) and args[0] == "restore" and args[1] in ("db", "uploads", "all"):
        restore(env, args[1], args[2] if len(args) == 3 else None)
    else:
        fail(USAGE)
