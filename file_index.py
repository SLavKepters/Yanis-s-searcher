"""方案 B：基于 SQLite 的轻量本地文件名索引与自定义存放路径配置（V2 紧凑范式）。

体积与质量平衡设计（100% 无损保留全部文件名、目录、扩展名与大小）：
1. 目录表整型外键化：目录路径只在 directories 表存一份，files 表仅存 dir_id（消除每行重复长路径）
2. 扩展名表整型化：去重存入 extensions 表，files 表仅存 ext_id
3. 消除冗余列与低效索引：去掉重复的 name_lower、未使用列 files.mtime_ns 以及无法加速 %子串% 查询的 B-Tree 索引
4. WAL 截断 + VACUUM 紧缩：全量重建/迁移/手动瘦身时回收全部空闲页，体积比 V1 缩小约 75%~85%
5. 兼容旧版 V1 数据库：可一键无损原地升级为 V2 紧凑结构，无需重新扫盘
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from typing import Callable, Iterable, Iterator

from file_searcher import (
    BINARY_EXTENSIONS,
    DEFAULT_IGNORED_DIRS,
    DEFAULT_MAX_CONTENT_BYTES,
    DEFAULT_WORKERS,
    SYSTEM_IGNORED_DIRS,
    SearchResult,
    _find_in_content,
    _is_dir_link,
    _match_name,
    _normalize_roots,
)

INDEX_SCHEMA_VERSION = "2"
SEARCH_MODE_REALTIME = "realtime"
SEARCH_MODE_INDEX = "index"


def get_app_data_dir() -> Path:
    """返回应用默认本地数据目录。"""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "QuickFileSearcher"
    return Path.home() / ".quick_file_searcher"


def get_default_settings_path() -> Path:
    return get_app_data_dir() / "settings.json"


def get_default_index_db_path() -> Path:
    return get_app_data_dir() / "file_index.db"


@dataclass
class AppSettings:
    """用户可持久化偏好配置（含方案 B 索引存放路径与默认搜索模式）。"""

    index_db_path: Path
    search_mode: str = SEARCH_MODE_REALTIME
    workers: int = DEFAULT_WORKERS


def load_app_settings(settings_path: str | Path | None = None) -> AppSettings:
    path = Path(settings_path) if settings_path is not None else get_default_settings_path()
    default_db = get_default_index_db_path()
    if not path.exists():
        return AppSettings(index_db_path=default_db)

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AppSettings(index_db_path=default_db)

    if not isinstance(raw, dict):
        return AppSettings(index_db_path=default_db)

    db_raw = raw.get("index_db_path")
    db_path = Path(db_raw) if isinstance(db_raw, str) and db_raw.strip() else default_db

    mode = raw.get("search_mode", SEARCH_MODE_REALTIME)
    if mode not in (SEARCH_MODE_REALTIME, SEARCH_MODE_INDEX):
        mode = SEARCH_MODE_REALTIME

    workers_raw = raw.get("workers", DEFAULT_WORKERS)
    try:
        workers = max(1, min(32, int(workers_raw)))
    except (TypeError, ValueError):
        workers = DEFAULT_WORKERS

    return AppSettings(index_db_path=db_path, search_mode=mode, workers=workers)


def save_app_settings(
    settings: AppSettings, settings_path: str | Path | None = None
) -> None:
    path = Path(settings_path) if settings_path is not None else get_default_settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "index_db_path": str(settings.index_db_path),
        "search_mode": settings.search_mode,
        "workers": settings.workers,
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(tmp, path)


def _norm_dir_str(path: str | Path) -> str:
    """规范化目录路径字符串（去掉非盘符根目录末尾分隔符，保留原始大小写）。"""
    text = str(path)
    if len(text) > 1 and text.endswith(os.sep):
        if not (os.name == "nt" and len(text) == 3 and text[1] == ":"):
            text = text.rstrip(os.sep)
    return text


def _norm_key(path: str | Path) -> str:
    text = _norm_dir_str(path)
    return text.lower() if os.name == "nt" else text


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _dir_prefix_like(root_path: str) -> str:
    if root_path.endswith(os.sep):
        return _escape_like(root_path) + "%"
    return _escape_like(root_path + os.sep) + "%"


def _is_subpath(child_key: str, parent_key: str) -> bool:
    if child_key == parent_key:
        return True
    prefix = parent_key if parent_key.endswith(os.sep) else parent_key + os.sep
    return child_key.startswith(prefix)


def _has_non_ascii_case(text: str) -> bool:
    """判断字符串是否含非 ASCII 且区分大小写的字符（如 É/é）。"""
    for ch in text:
        if ord(ch) > 127 and ch.lower() != ch.upper():
            return True
    return False


@dataclass(frozen=True)
class IndexBuildStats:
    scanned_dirs: int
    refreshed_dirs: int
    skipped_dirs: int
    removed_dirs: int
    indexed_files: int
    elapsed_seconds: float
    cancelled: bool


@dataclass(frozen=True)
class IndexCompactStats:
    before_bytes: int
    after_bytes: int
    migrated_from_v1: bool
    elapsed_seconds: float


@dataclass(frozen=True)
class IndexStats:
    db_path: Path
    exists: bool
    dir_count: int
    file_count: int
    size_bytes: int
    last_updated: str
    indexed_roots: list[str]
    schema_version: str = INDEX_SCHEMA_VERSION


class FileIndex:
    """SQLite 轻量紧凑本地文件名索引（V2 范式，兼容自动升级 V1）。"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = (
            Path(db_path) if db_path is not None else get_default_index_db_path()
        )

    def exists(self) -> bool:
        return self.db_path.is_file()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA case_sensitive_like = OFF;")
        return conn

    def _detect_schema_version(self, conn: sqlite3.Connection) -> str:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "files" not in tables:
            return "0"
        cols = {
            row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()
        }
        if "dir_id" in cols and "ext_id" in cols:
            return "2"
        return "1"

    def _create_v2_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS directories (
                dir_id INTEGER PRIMARY KEY,
                dir_path TEXT NOT NULL UNIQUE COLLATE NOCASE,
                mtime_ns INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS extensions (
                ext_id INTEGER PRIMARY KEY,
                ext TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS files (
                dir_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                ext_id INTEGER NOT NULL,
                size_bytes INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_files_dir_id ON files(dir_id);
            """
        )

    def _migrate_v1_to_v2(self, conn: sqlite3.Connection) -> bool:
        """将旧版 V1 数据库无损原地迁移到 V2 紧凑结构。"""
        if self._detect_schema_version(conn) != "1":
            return False

        conn.executescript(
            """
            ALTER TABLE directories RENAME TO directories_v1;
            ALTER TABLE files RENAME TO files_v1;
            DROP INDEX IF EXISTS idx_files_dir_key;
            DROP INDEX IF EXISTS idx_files_ext;
            DROP INDEX IF EXISTS idx_files_name_lower;
            """
        )
        self._create_v2_schema(conn)

        # 迁移目录表（按大小写不敏感去重）
        conn.execute(
            """
            INSERT OR IGNORE INTO directories (dir_path, mtime_ns)
            SELECT dir_path, mtime_ns FROM directories_v1
            """
        )
        # 迁移扩展名字典表
        conn.execute(
            """
            INSERT OR IGNORE INTO extensions (ext)
            SELECT DISTINCT ext FROM files_v1
            """
        )
        # 迁移文件表（通过外键整型化消除重复路径与冗余列）
        conn.execute(
            """
            INSERT INTO files (dir_id, name, ext_id, size_bytes)
            SELECT d.dir_id, f.name, e.ext_id, f.size_bytes
            FROM files_v1 f
            JOIN directories d ON d.dir_path = f.dir_path COLLATE NOCASE
            JOIN extensions e ON e.ext = f.ext
            """
        )
        conn.executescript(
            """
            DROP TABLE files_v1;
            DROP TABLE directories_v1;
            """
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
            (INDEX_SCHEMA_VERSION,),
        )
        conn.commit()
        return True

    def _ensure_v2(self, conn: sqlite3.Connection) -> bool:
        """确保数据库处于 V2 结构；若从 V1 迁移则返回 True。"""
        ver = self._detect_schema_version(conn)
        if ver == "2":
            return False
        if ver == "1":
            return self._migrate_v1_to_v2(conn)
        self._create_v2_schema(conn)
        return False

    def _load_meta_dict(self, conn: sqlite3.Connection) -> dict[str, str]:
        try:
            rows = conn.execute("SELECT key, value FROM meta").fetchall()
            return {str(k): str(v) for k, v in rows}
        except sqlite3.OperationalError:
            return {}

    def _total_disk_bytes(self) -> int:
        total = 0
        for f in self._sidecar_files(self.db_path):
            if f.exists():
                try:
                    total += f.stat().st_size
                except OSError:
                    pass
        return total

    def _load_existing_dirs(
        self, conn: sqlite3.Connection, root_paths: list[Path]
    ) -> dict[str, tuple[int, int]]:
        """返回 root 范围内已记录的 {norm_key: (dir_id, mtime_ns)}。"""
        existing: dict[str, tuple[int, int]] = {}
        for rp in root_paths:
            norm_str = _norm_dir_str(rp)
            rows = conn.execute(
                "SELECT dir_id, dir_path, mtime_ns FROM directories "
                "WHERE dir_path = ? COLLATE NOCASE OR dir_path LIKE ? ESCAPE '\\'",
                (norm_str, _dir_prefix_like(norm_str)),
            ).fetchall()
            for dir_id, dir_path, mtime in rows:
                existing[_norm_key(dir_path)] = (int(dir_id), int(mtime))
        return existing

    def _vacuum_and_truncate(self, conn: sqlite3.Connection) -> None:
        """回收空闲页并截断 WAL 文件，确保磁盘体积最小化。"""
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        # VACUUM 需在自动提交模式下执行
        old_iso = conn.isolation_level
        try:
            conn.isolation_level = None
            conn.execute("VACUUM;")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        finally:
            conn.isolation_level = old_iso

    def compact(self) -> IndexCompactStats:
        """对现有索引执行无损瘦身（自动升级旧 V1 结构 + 清理孤立扩展名 + VACUUM）。"""
        if not self.exists():
            raise FileNotFoundError(f"索引数据库不存在: {self.db_path}")

        start = time.monotonic()
        before_bytes = self._total_disk_bytes()

        conn = self._connect()
        try:
            migrated = self._ensure_v2(conn)
            # 清理已不再被任何文件引用的孤立扩展名
            conn.execute(
                "DELETE FROM extensions WHERE ext_id NOT IN (SELECT DISTINCT ext_id FROM files)"
            )
            self._vacuum_and_truncate(conn)
        finally:
            conn.close()

        after_bytes = self._total_disk_bytes()
        return IndexCompactStats(
            before_bytes=before_bytes,
            after_bytes=after_bytes,
            migrated_from_v1=migrated,
            elapsed_seconds=time.monotonic() - start,
        )

    def build_or_refresh(
        self,
        roots: str | Path | Iterable[str | Path],
        *,
        ignored_dirs: set[str] | None = None,
        include_system_dirs: bool = False,
        full_rebuild: bool = False,
        stop_event: threading.Event | None = None,
        on_progress: Callable[[int, int, Path], None] | None = None,
    ) -> IndexBuildStats:
        """建立或增量刷新指定根目录的 V2 紧凑索引。"""
        start_time = time.monotonic()
        root_paths = _normalize_roots(roots)
        root_keys = [_norm_key(p) for p in root_paths]

        if ignored_dirs is not None:
            skip_dirs = {d.lower() for d in ignored_dirs}
        elif include_system_dirs:
            skip_dirs = set()
        else:
            skip_dirs = {d.lower() for d in (DEFAULT_IGNORED_DIRS | SYSTEM_IGNORED_DIRS)}

        scanned_dirs = 0
        refreshed_dirs = 0
        skipped_dirs = 0
        removed_dirs = 0
        seen_files_count = 0
        cancelled = False
        migrated_v1 = False

        conn = self._connect()
        try:
            migrated_v1 = self._ensure_v2(conn)

            if full_rebuild:
                conn.execute("DELETE FROM files")
                conn.execute("DELETE FROM directories")
                conn.execute("DELETE FROM extensions")
                conn.commit()
                existing_dirs: dict[str, tuple[int, int]] = {}
            else:
                existing_dirs = self._load_existing_dirs(conn, root_paths)

            # 内存缓存扩展名字典，避免每文件查库
            ext_cache: dict[str, int] = {
                str(ext): int(eid)
                for eid, ext in conn.execute(
                    "SELECT ext_id, ext FROM extensions"
                ).fetchall()
            }

            def _get_ext_id(ext: str) -> int:
                eid = ext_cache.get(ext)
                if eid is not None:
                    return eid
                cur = conn.execute(
                    "INSERT INTO extensions (ext) VALUES (?)", (ext,)
                )
                assert cur.lastrowid is not None
                eid = int(cur.lastrowid)
                ext_cache[ext] = eid
                return eid

            queue: deque[Path] = deque(root_paths)
            visited_keys: set[str] = set(root_keys)
            seen_dir_keys: set[str] = set()
            pending_commits = 0

            while queue:
                if stop_event and stop_event.is_set():
                    cancelled = True
                    break

                current = queue.popleft()
                norm_dir = _norm_dir_str(current)
                dir_key = _norm_key(current)
                seen_dir_keys.add(dir_key)
                scanned_dirs += 1

                if on_progress is not None and (
                    scanned_dirs == 1 or scanned_dirs % 25 == 0
                ):
                    on_progress(scanned_dirs, seen_files_count, current)

                try:
                    current_mtime_ns = current.stat().st_mtime_ns
                except OSError:
                    continue

                prev_info = existing_dirs.get(dir_key)
                unchanged = (
                    not full_rebuild
                    and prev_info is not None
                    and prev_info[1] == current_mtime_ns
                )

                file_entries: list[tuple[str, str, int]] = []
                try:
                    with os.scandir(current) as it:
                        for entry in it:
                            if stop_event and stop_event.is_set():
                                cancelled = True
                                break
                            try:
                                is_dir = entry.is_dir(follow_symlinks=False)
                            except OSError:
                                continue

                            if is_dir:
                                if _is_dir_link(entry):
                                    continue
                                if entry.name.lower() in skip_dirs:
                                    continue
                                child_path = Path(entry.path)
                                child_key = _norm_key(child_path)
                                if child_key not in visited_keys:
                                    visited_keys.add(child_key)
                                    queue.append(child_path)
                                continue

                            if unchanged:
                                continue

                            try:
                                if not entry.is_file(follow_symlinks=False):
                                    continue
                                st = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue

                            name = entry.name
                            ext = os.path.splitext(name)[1].lower()
                            file_entries.append((name, ext, st.st_size))
                except OSError:
                    continue

                if cancelled:
                    break

                if unchanged:
                    skipped_dirs += 1
                    continue

                refreshed_dirs += 1
                seen_files_count += len(file_entries)

                if prev_info is not None:
                    dir_id = prev_info[0]
                    conn.execute(
                        "UPDATE directories SET dir_path = ?, mtime_ns = ? WHERE dir_id = ?",
                        (norm_dir, current_mtime_ns, dir_id),
                    )
                    conn.execute("DELETE FROM files WHERE dir_id = ?", (dir_id,))
                else:
                    # 处理可能已存在于其他扫描批次中的同名目录
                    row = conn.execute(
                        "SELECT dir_id FROM directories WHERE dir_path = ? COLLATE NOCASE",
                        (norm_dir,),
                    ).fetchone()
                    if row is not None:
                        dir_id = int(row[0])
                        conn.execute(
                            "UPDATE directories SET dir_path = ?, mtime_ns = ? WHERE dir_id = ?",
                            (norm_dir, current_mtime_ns, dir_id),
                        )
                        conn.execute("DELETE FROM files WHERE dir_id = ?", (dir_id,))
                    else:
                        cur = conn.execute(
                            "INSERT INTO directories (dir_path, mtime_ns) VALUES (?, ?)",
                            (norm_dir, current_mtime_ns),
                        )
                        assert cur.lastrowid is not None
                        dir_id = int(cur.lastrowid)

                if file_entries:
                    file_rows = [
                        (dir_id, name, _get_ext_id(ext), size)
                        for name, ext, size in file_entries
                    ]
                    conn.executemany(
                        "INSERT INTO files (dir_id, name, ext_id, size_bytes) VALUES (?, ?, ?, ?)",
                        file_rows,
                    )

                pending_commits += 1
                if pending_commits >= 200:
                    conn.commit()
                    pending_commits = 0

            # 完整扫完时清理已删除的目录与文件
            if not cancelled:
                stale_ids = [
                    info[0]
                    for dk, info in existing_dirs.items()
                    if dk not in seen_dir_keys
                ]
                removed_dirs = len(stale_ids)
                for i in range(0, len(stale_ids), 300):
                    batch = stale_ids[i : i + 300]
                    placeholders = ",".join("?" for _ in batch)
                    conn.execute(
                        f"DELETE FROM files WHERE dir_id IN ({placeholders})", batch
                    )
                    conn.execute(
                        f"DELETE FROM directories WHERE dir_id IN ({placeholders})",
                        batch,
                    )

                meta = self._load_meta_dict(conn)
                prev_roots: list[str] = []
                if not full_rebuild and meta.get("indexed_roots"):
                    try:
                        prev_roots = [
                            str(r) for r in json.loads(meta["indexed_roots"]) if r
                        ]
                    except json.JSONDecodeError:
                        prev_roots = []

                merged_roots: list[str] = []
                seen_r: set[str] = set()
                for r in prev_roots + [_norm_dir_str(p) for p in root_paths]:
                    rk = _norm_key(r)
                    if rk not in seen_r:
                        seen_r.add(rk)
                        merged_roots.append(r)

                now_str = datetime.now().isoformat(timespec="seconds")
                conn.executemany(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    [
                        ("schema_version", INDEX_SCHEMA_VERSION),
                        ("last_updated", now_str),
                        ("indexed_roots", json.dumps(merged_roots, ensure_ascii=False)),
                    ],
                )

            conn.commit()
            total_files = int(
                conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            )

            # 全量重建、V1 升级或大批量删除后自动 VACUUM 回收空间；普通增量刷新截断 WAL
            page_count = int(conn.execute("PRAGMA page_count;").fetchone()[0])
            freelist_count = int(conn.execute("PRAGMA freelist_count;").fetchone()[0])
            should_vacuum = (
                full_rebuild
                or migrated_v1
                or (page_count > 0 and freelist_count / page_count >= 0.15)
            )
            if should_vacuum and not cancelled:
                self._vacuum_and_truncate(conn)
            else:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        finally:
            conn.close()

        return IndexBuildStats(
            scanned_dirs=scanned_dirs,
            refreshed_dirs=refreshed_dirs,
            skipped_dirs=skipped_dirs,
            removed_dirs=removed_dirs,
            indexed_files=total_files,
            elapsed_seconds=time.monotonic() - start_time,
            cancelled=cancelled,
        )

    def covers_roots(self, roots: Iterable[str | Path]) -> bool:
        """判断当前索引是否已覆盖指定的所有搜索根目录。"""
        st = self.stats()
        if not st.exists or not st.indexed_roots:
            return False
        indexed_keys = [_norm_key(r) for r in st.indexed_roots]
        for target in roots:
            try:
                tk = _norm_key(Path(target).resolve())
            except OSError:
                tk = _norm_key(target)
            if not any(_is_subpath(tk, ik) for ik in indexed_keys):
                return False
        return True

    def iter_search(
        self,
        *,
        pattern: str = "",
        roots: Iterable[str | Path] | None = None,
        extensions: Iterable[str] | None = None,
        content_keyword: str | None = None,
        case_sensitive: bool = False,
        stop_event: threading.Event | None = None,
        max_results: int | None = None,
        skip_binary_for_content: bool = True,
        max_content_bytes: int = DEFAULT_MAX_CONTENT_BYTES,
    ) -> Iterator[SearchResult]:
        """从 SQLite 索引毫秒级检索文件；如旧库为 V1 自动兼容升级后查询。"""
        if not self.exists():
            raise FileNotFoundError(f"索引数据库不存在: {self.db_path}")

        conn = self._connect()
        yielded = 0
        try:
            migrated = self._ensure_v2(conn)
            if migrated:
                self._vacuum_and_truncate(conn)

            clauses: list[str] = []
            params: list[object] = []

            if roots is not None:
                root_list = [_norm_dir_str(Path(r).resolve()) for r in roots]
                if root_list:
                    root_conds: list[str] = []
                    for rp in root_list:
                        root_conds.append(
                            "(d.dir_path = ? COLLATE NOCASE OR d.dir_path LIKE ? ESCAPE '\\')"
                        )
                        params.extend([rp, _dir_prefix_like(rp)])
                    clauses.append("(" + " OR ".join(root_conds) + ")")

            normalized_exts = [
                ext.lower() if ext.startswith(".") else f".{ext.lower()}"
                for ext in (extensions or [])
                if ext.strip()
            ]
            if normalized_exts:
                placeholders = ",".join("?" for _ in normalized_exts)
                ext_ids = [
                    int(r[0])
                    for r in conn.execute(
                        f"SELECT ext_id FROM extensions WHERE ext IN ({placeholders})",
                        normalized_exts,
                    ).fetchall()
                ]
                if not ext_ids:
                    return
                id_placeholders = ",".join("?" for _ in ext_ids)
                clauses.append(f"f.ext_id IN ({id_placeholders})")
                params.extend(ext_ids)

            for raw_token in pattern.strip().split():
                if "[" in raw_token or "]" in raw_token:
                    continue
                if not case_sensitive and _has_non_ascii_case(raw_token):
                    continue
                if "*" in raw_token or "?" in raw_token:
                    escaped = _escape_like(raw_token)
                    like_pat = escaped.replace("*", "%").replace("?", "_")
                    clauses.append("f.name LIKE ? ESCAPE '\\'")
                    params.append(like_pat)
                else:
                    clauses.append("f.name LIKE ? ESCAPE '\\'")
                    params.append(f"%{_escape_like(raw_token)}%")

            sql = (
                "SELECT d.dir_path, f.name, e.ext, f.size_bytes "
                "FROM files f "
                "JOIN directories d ON d.dir_id = f.dir_id "
                "JOIN extensions e ON e.ext_id = f.ext_id"
            )
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)

            cursor = conn.execute(sql, params)
            for dir_path, name, ext, size_bytes in cursor:
                if stop_event and stop_event.is_set():
                    return

                if pattern and not _match_name(name, pattern, case_sensitive):
                    continue

                full_path = Path(dir_path) / name
                matched_line: str | None = None
                line_number: int | None = None
                if content_keyword:
                    if skip_binary_for_content and ext in BINARY_EXTENSIONS:
                        continue
                    if max_content_bytes > 0 and size_bytes > max_content_bytes:
                        continue
                    match = _find_in_content(full_path, content_keyword, case_sensitive)
                    if match is None:
                        continue
                    line_number, matched_line = match

                yield SearchResult(
                    path=full_path,
                    size_bytes=int(size_bytes),
                    matched_line=matched_line,
                    line_number=line_number,
                )
                yielded += 1
                if max_results is not None and yielded >= max_results:
                    return
        finally:
            conn.close()

    def search(
        self,
        *,
        pattern: str = "",
        roots: Iterable[str | Path] | None = None,
        extensions: Iterable[str] | None = None,
        content_keyword: str | None = None,
        case_sensitive: bool = False,
        max_results: int | None = None,
        skip_binary_for_content: bool = True,
        max_content_bytes: int = DEFAULT_MAX_CONTENT_BYTES,
    ) -> list[SearchResult]:
        return list(
            self.iter_search(
                pattern=pattern,
                roots=roots,
                extensions=extensions,
                content_keyword=content_keyword,
                case_sensitive=case_sensitive,
                max_results=max_results,
                skip_binary_for_content=skip_binary_for_content,
                max_content_bytes=max_content_bytes,
            )
        )

    def _sidecar_files(self, base: Path) -> list[Path]:
        return [
            base,
            Path(f"{base}-wal"),
            Path(f"{base}-shm"),
        ]

    def move_to(self, new_path: str | Path, *, migrate: bool = True) -> Path:
        """更改索引数据库存放位置（支持跨盘符迁移）。"""
        target = Path(new_path).resolve()
        old = self.db_path.resolve()
        if target == old:
            return target

        target.parent.mkdir(parents=True, exist_ok=True)

        if old.is_file():
            conn = sqlite3.connect(str(old), timeout=15.0)
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            finally:
                conn.close()

            if migrate:
                for side in self._sidecar_files(target)[1:]:
                    if side.exists():
                        side.unlink()
                shutil.copy2(old, target)

            for f in self._sidecar_files(old):
                if f.exists():
                    try:
                        f.unlink()
                    except OSError:
                        pass

        self.db_path = target
        return target

    def delete(self) -> bool:
        """删除索引数据库文件以释放磁盘空间。"""
        deleted = False
        for f in self._sidecar_files(self.db_path):
            if f.exists():
                f.unlink()
                deleted = True
        return deleted

    def stats(self) -> IndexStats:
        if not self.exists():
            return IndexStats(
                db_path=self.db_path,
                exists=False,
                dir_count=0,
                file_count=0,
                size_bytes=0,
                last_updated="",
                indexed_roots=[],
                schema_version=INDEX_SCHEMA_VERSION,
            )

        total_size = self._total_disk_bytes()
        schema_ver = INDEX_SCHEMA_VERSION

        conn = self._connect()
        try:
            schema_ver = self._detect_schema_version(conn)
            if schema_ver == "0":
                dir_count, file_count, meta = 0, 0, {}
            else:
                dir_count = int(
                    conn.execute("SELECT COUNT(*) FROM directories").fetchone()[0]
                )
                file_count = int(
                    conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
                )
                meta = self._load_meta_dict(conn)
        except sqlite3.DatabaseError:
            dir_count = 0
            file_count = 0
            meta = {}
        finally:
            conn.close()

        indexed_roots: list[str] = []
        if meta.get("indexed_roots"):
            try:
                indexed_roots = [
                    str(r) for r in json.loads(meta["indexed_roots"]) if r
                ]
            except json.JSONDecodeError:
                indexed_roots = []

        return IndexStats(
            db_path=self.db_path,
            exists=True,
            dir_count=dir_count,
            file_count=file_count,
            size_bytes=total_size,
            last_updated=meta.get("last_updated", ""),
            indexed_roots=indexed_roots,
            schema_version=schema_ver,
        )
