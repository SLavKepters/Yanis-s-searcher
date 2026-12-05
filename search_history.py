"""搜索历史与文件访问地址记录模块。

设计目标：
1. 记录用户的搜索关键词历史与实际命中的文件地址（含盘符、目录、扩展名、关联关键词），
   为后续“主要工作场所 / 磁盘部署倾向分析”保留结构化数据基础。
2. 严格控制磁盘占用，防止无限增长：
   - 条数上限（搜索记录 / 文件地址记录分别限制）
   - 自动过期清理（默认清理超过指定天数的旧记录）
   - 文件体积硬上限（默认 512 KB，超限时自动裁剪最旧记录）
   - 短时间重复操作去重 + 原子写入防损坏
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

DEFAULT_MAX_SEARCH_RECORDS = 200
DEFAULT_MAX_FILE_RECORDS = 500
DEFAULT_RETENTION_DAYS = 90
DEFAULT_MAX_FILE_BYTES = 512 * 1024  # 512 KB 硬上限
DEFAULT_DEDUP_WINDOW_SECONDS = 10
MAX_SAMPLE_DIRS_PER_SEARCH = 5


def get_default_history_path() -> Path:
    """返回默认的历史记录文件路径（位于当前用户本地应用数据目录）。"""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "QuickFileSearcher" / "search_history.json"
    return Path.home() / ".quick_file_searcher" / "search_history.json"


def _now_iso(now: datetime | None = None) -> str:
    dt = now or datetime.now()
    return dt.isoformat(timespec="seconds")


def _parse_iso(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None


def _extract_drive(path: Path) -> str:
    if path.drive:
        return path.drive.upper()
    return str(path.anchor) or ""


@dataclass(frozen=True)
class SearchRecord:
    """单次搜索行为记录。"""

    timestamp: str
    pattern: str
    scope: str
    roots: list[str] = field(default_factory=list)
    extensions: list[str] = field(default_factory=list)
    content_keyword: str | None = None
    result_count: int = 0
    sample_dirs: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FileHitRecord:
    """用户实际打开/定位/复制的文件地址记录（高价值工作区信号）。"""

    timestamp: str
    file_path: str
    directory: str
    drive: str
    extension: str
    query: str
    action: str


@dataclass(frozen=True)
class HistoryStats:
    """当前历史存储状态摘要。"""

    path: Path
    search_count: int
    file_hit_count: int
    max_search_records: int
    max_file_records: int
    retention_days: int
    max_file_bytes: int
    size_bytes: int


class HistoryStore:
    """带条数、过期天数、磁盘体积三重保护的历史记录存储。"""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        max_search_records: int = DEFAULT_MAX_SEARCH_RECORDS,
        max_file_records: int = DEFAULT_MAX_FILE_RECORDS,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        dedup_window_seconds: int = DEFAULT_DEDUP_WINDOW_SECONDS,
    ) -> None:
        if max_search_records < 1 or max_file_records < 1:
            raise ValueError("记录条数上限必须 >= 1。")
        if retention_days < 1:
            raise ValueError("保留天数必须 >= 1。")
        if max_file_bytes < 1024:
            raise ValueError("最大文件体积上限必须 >= 1024 字节。")

        self.path = Path(path) if path is not None else get_default_history_path()
        self.max_search_records = max_search_records
        self.max_file_records = max_file_records
        self.retention_days = retention_days
        self.max_file_bytes = max_file_bytes
        self.dedup_window_seconds = dedup_window_seconds

        self._searches: list[SearchRecord] = []
        self._file_hits: list[FileHitRecord] = []
        self.load()

    def load(self) -> None:
        """从磁盘加载历史；文件不存在或损坏时安全回退为空记录。"""
        self._searches = []
        self._file_hits = []
        if not self.path.exists():
            return

        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return

        if not isinstance(raw, dict):
            return

        for item in raw.get("searches", []):
            if isinstance(item, dict) and "timestamp" in item:
                self._searches.append(
                    SearchRecord(
                        timestamp=str(item.get("timestamp", "")),
                        pattern=str(item.get("pattern", "")),
                        scope=str(item.get("scope", "")),
                        roots=[str(r) for r in item.get("roots", []) if r],
                        extensions=[str(e) for e in item.get("extensions", []) if e],
                        content_keyword=(
                            str(item["content_keyword"])
                            if item.get("content_keyword")
                            else None
                        ),
                        result_count=int(item.get("result_count", 0)),
                        sample_dirs=[str(d) for d in item.get("sample_dirs", []) if d][
                            :MAX_SAMPLE_DIRS_PER_SEARCH
                        ],
                    )
                )

        for item in raw.get("file_hits", []):
            if isinstance(item, dict) and "file_path" in item:
                self._file_hits.append(
                    FileHitRecord(
                        timestamp=str(item.get("timestamp", "")),
                        file_path=str(item.get("file_path", "")),
                        directory=str(item.get("directory", "")),
                        drive=str(item.get("drive", "")),
                        extension=str(item.get("extension", "")),
                        query=str(item.get("query", "")),
                        action=str(item.get("action", "")),
                    )
                )

    def _prune_in_memory(self, now: datetime | None = None) -> int:
        """按过期天数与条数上限清理内存中的旧记录，返回被移除的条数。"""
        ref = now or datetime.now()
        cutoff = ref - timedelta(days=self.retention_days)
        before = len(self._searches) + len(self._file_hits)

        def _not_expired(ts: str) -> bool:
            parsed = _parse_iso(ts)
            return parsed is not None and parsed >= cutoff

        self._searches = [r for r in self._searches if _not_expired(r.timestamp)]
        self._file_hits = [r for r in self._file_hits if _not_expired(r.timestamp)]

        # 保留最新的 N 条
        if len(self._searches) > self.max_search_records:
            self._searches = self._searches[-self.max_search_records :]
        if len(self._file_hits) > self.max_file_records:
            self._file_hits = self._file_hits[-self.max_file_records :]

        after = len(self._searches) + len(self._file_hits)
        return before - after

    def _serialize(self) -> bytes:
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "limits": {
                "max_search_records": self.max_search_records,
                "max_file_records": self.max_file_records,
                "retention_days": self.retention_days,
                "max_file_bytes": self.max_file_bytes,
            },
            "searches": [asdict(r) for r in self._searches],
            "file_hits": [asdict(r) for r in self._file_hits],
        }
        return json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")

    def _enforce_byte_limit(self) -> bytes:
        """若序列化体积超过硬上限，按时间由旧到新裁剪记录直到满足上限。"""
        data = self._serialize()
        while len(data) > self.max_file_bytes and (self._searches or self._file_hits):
            # 优先裁剪数量更多的那一侧，均分压力
            if len(self._file_hits) >= len(self._searches) and self._file_hits:
                drop = max(1, len(self._file_hits) // 5)
                self._file_hits = self._file_hits[drop:]
            elif self._searches:
                drop = max(1, len(self._searches) // 5)
                self._searches = self._searches[drop:]
            data = self._serialize()
        return data

    def save(self, *, now: datetime | None = None) -> int:
        """执行清理、体积限流并原子写入磁盘，返回写入字节数。"""
        self._prune_in_memory(now=now)
        data = self._enforce_byte_limit()

        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_bytes(data)
        os.replace(tmp_path, self.path)
        return len(data)

    def record_search(
        self,
        *,
        pattern: str,
        scope: str,
        roots: list[str | Path],
        extensions: list[str] | None = None,
        content_keyword: str | None = None,
        result_count: int = 0,
        sample_dirs: list[str | Path] | None = None,
        now: datetime | None = None,
    ) -> SearchRecord | None:
        """记录一次搜索（若搜索条件完全为空则跳过）。"""
        clean_pattern = pattern.strip()
        clean_exts = [e.strip().lower() for e in (extensions or []) if e.strip()]
        clean_content = content_keyword.strip() if content_keyword else None
        if not clean_pattern and not clean_exts and not clean_content:
            return None

        ref = now or datetime.now()
        clean_roots = [str(r) for r in roots]
        dedup_dirs: list[str] = []
        for d in sample_dirs or []:
            ds = str(d)
            if ds and ds not in dedup_dirs:
                dedup_dirs.append(ds)
            if len(dedup_dirs) >= MAX_SAMPLE_DIRS_PER_SEARCH:
                break

        record = SearchRecord(
            timestamp=_now_iso(ref),
            pattern=clean_pattern,
            scope=scope,
            roots=clean_roots,
            extensions=clean_exts,
            content_keyword=clean_content,
            result_count=result_count,
            sample_dirs=dedup_dirs,
        )

        # 短时间内完全相同的搜索条件直接更新最新一条，防止重复刷写
        if self._searches:
            last = self._searches[-1]
            last_dt = _parse_iso(last.timestamp)
            same_query = (
                last.pattern == record.pattern
                and last.scope == record.scope
                and last.extensions == record.extensions
                and last.content_keyword == record.content_keyword
                and last.roots == record.roots
            )
            if (
                same_query
                and last_dt is not None
                and abs((ref - last_dt).total_seconds()) <= self.dedup_window_seconds
            ):
                self._searches[-1] = record
                self.save(now=ref)
                return record

        self._searches.append(record)
        self.save(now=ref)
        return record

    def record_file_hit(
        self,
        file_path: str | Path,
        *,
        query: str = "",
        action: str = "open_file",
        now: datetime | None = None,
    ) -> FileHitRecord:
        """记录一次实际命中的文件地址访问。"""
        ref = now or datetime.now()
        p = Path(file_path)
        record = FileHitRecord(
            timestamp=_now_iso(ref),
            file_path=str(p),
            directory=str(p.parent),
            drive=_extract_drive(p),
            extension=p.suffix.lower(),
            query=query.strip(),
            action=action,
        )

        if self._file_hits:
            last = self._file_hits[-1]
            last_dt = _parse_iso(last.timestamp)
            if (
                last.file_path == record.file_path
                and last.action == record.action
                and last_dt is not None
                and abs((ref - last_dt).total_seconds()) <= self.dedup_window_seconds
            ):
                self._file_hits[-1] = record
                self.save(now=ref)
                return record

        self._file_hits.append(record)
        self.save(now=ref)
        return record

    def recent_keywords(self, limit: int = 20) -> list[str]:
        """按最近使用顺序返回去重后的历史文件名关键词列表。"""
        seen: set[str] = set()
        result: list[str] = []
        for rec in reversed(self._searches):
            kw = rec.pattern.strip()
            if not kw:
                continue
            key = kw.lower()
            if key not in seen:
                seen.add(key)
                result.append(kw)
                if len(result) >= limit:
                    break
        return result

    def recent_searches(self, limit: int = 100) -> list[SearchRecord]:
        """按时间倒序返回最近搜索记录。"""
        return list(reversed(self._searches[-limit:]))

    def recent_file_hits(self, limit: int = 100) -> list[FileHitRecord]:
        """按时间倒序返回最近文件地址记录。"""
        return list(reversed(self._file_hits[-limit:]))

    def cleanup_expired(self, *, now: datetime | None = None) -> int:
        """触发一次过期与超限清理；仅有记录被移除或文件超限时才写回磁盘。"""
        removed = self._prune_in_memory(now=now)
        oversized = (
            self.path.exists()
            and self.path.stat().st_size > self.max_file_bytes
        )
        if removed > 0 or oversized:
            self.save(now=now)
        return removed

    def clear_all(self) -> None:
        """清空所有历史记录并写入空文件。"""
        self._searches = []
        self._file_hits = []
        self.save()

    def stats(self) -> HistoryStats:
        """返回当前记录条数与磁盘占用统计。"""
        try:
            size = self.path.stat().st_size if self.path.exists() else 0
        except OSError:
            size = 0
        return HistoryStats(
            path=self.path,
            search_count=len(self._searches),
            file_hit_count=len(self._file_hits),
            max_search_records=self.max_search_records,
            max_file_records=self.max_file_records,
            retention_days=self.retention_days,
            max_file_bytes=self.max_file_bytes,
            size_bytes=size,
        )
