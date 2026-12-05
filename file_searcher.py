"""轻量级文件搜索器核心模块（方案 A：多线程并发实时扫描引擎）。

支持：
- 单目录 / 常用个人目录 / 多盘符全盘搜索
- 多关键词模糊匹配（空格分隔，顺序不限）与通配符匹配（* ? []）
- 扩展名过滤、文本内容检索（自动跳过常见二进制与超大文件）、区分大小写
- 基于 os.scandir + 多线程并发广度优先遍历的高速流式搜索，支持实时取消与进度回调
"""

from __future__ import annotations

import argparse
from collections import Counter, deque
import ctypes
from dataclasses import dataclass
import fnmatch
import os
from pathlib import Path
import queue as std_queue
import threading
from typing import Callable, Iterable, Iterator

DEFAULT_IGNORED_DIRS = {
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".idea",
    ".vscode",
}

SYSTEM_IGNORED_DIRS = {
    "$recycle.bin",
    "system volume information",
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "appdata",
    "msocache",
    "perflogs",
    "recovery",
    "config.msi",
    "windowsapps",
    "wpsystem",
}

BINARY_EXTENSIONS = {
    ".exe", ".dll", ".sys", ".msi", ".bin", ".so", ".pyd", ".pyc", ".class",
    ".o", ".obj", ".lib", ".a", ".dmg", ".apk",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso", ".img", ".cab",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".tiff", ".psd",
    ".mp3", ".wav", ".flac", ".aac", ".ogg", ".wma",
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".db", ".sqlite", ".sqlite3", ".ttf", ".otf", ".woff", ".woff2",
}

DEFAULT_WORKERS = min(8, max(2, os.cpu_count() or 4))
DEFAULT_MAX_CONTENT_BYTES = 10 * 1024 * 1024  # 10 MB


@dataclass(frozen=True)
class SearchResult:
    """单条搜索结果。"""

    path: Path
    size_bytes: int
    matched_line: str | None = None
    line_number: int | None = None


def format_size(size_bytes: int) -> str:
    """将字节数格式化为易读的字符串。"""
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(size_bytes)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size_bytes} B"


def list_available_drives() -> list[Path]:
    """返回当前系统可用的磁盘根目录列表（Windows 下为所有可访问盘符）。"""
    if os.name != "nt":
        return [Path("/")]

    drives: list[Path] = []
    bitmask = ctypes.windll.kernel32.GetLogicalDrives()
    for i in range(26):
        if bitmask & (1 << i):
            letter = chr(ord("A") + i)
            drive_path = Path(f"{letter}:\\")
            try:
                if drive_path.exists():
                    drives.append(drive_path)
            except OSError:
                continue
    return drives


def get_common_user_dirs() -> list[Path]:
    """返回常见的个人文件目录（桌面、文档、下载、图片、视频、音乐等）。"""
    home = Path.home()
    folder_names = ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music")
    candidates: list[Path] = [home / name for name in folder_names]

    # 兼容 OneDrive 托管的桌面/文档等目录
    for env_key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        onedrive = os.environ.get(env_key)
        if onedrive:
            od_path = Path(onedrive)
            candidates.extend(od_path / name for name in folder_names)
            candidates.append(od_path)

    seen: set[str] = set()
    existing: list[Path] = []
    for path in candidates:
        try:
            if not path.is_dir():
                continue
            resolved = path.resolve()
        except OSError:
            continue
        key = str(resolved).lower() if os.name == "nt" else str(resolved)
        if key not in seen:
            seen.add(key)
            existing.append(resolved)

    if not existing and home.is_dir():
        existing.append(home.resolve())
    return existing


def _match_name(name: str, pattern: str, case_sensitive: bool) -> bool:
    """匹配文件名。

    支持：
    - 空格分隔的多关键词（需全部命中，顺序不限），适合只记得零碎文件名关键词的场景
    - 通配符（* ? []），使用 fnmatch 匹配
    """
    tokens = pattern.strip().split()
    if not tokens:
        return True

    target = name if case_sensitive else name.lower()
    for raw_token in tokens:
        token = raw_token if case_sensitive else raw_token.lower()
        if any(ch in token for ch in "*?[]"):
            if not fnmatch.fnmatchcase(target, token):
                return False
        elif token not in target:
            return False
    return True


def _find_in_content(
    file_path: Path, keyword: str, case_sensitive: bool
) -> tuple[int, str] | None:
    query = keyword if case_sensitive else keyword.lower()
    try:
        with file_path.open("r", encoding="utf-8", errors="ignore") as f:
            for idx, line in enumerate(f, start=1):
                candidate = line if case_sensitive else line.lower()
                if query in candidate:
                    return idx, line.strip()
    except OSError:
        return None
    return None


def _is_dir_link(entry: os.DirEntry[str]) -> bool:
    """判断目录是否为符号链接或 Windows 目录联接，避免循环遍历。"""
    try:
        if entry.is_symlink():
            return True
        is_junction = getattr(entry, "is_junction", None)
        if callable(is_junction) and is_junction():
            return True
    except OSError:
        return True
    return False


def _normalize_roots(roots: str | Path | Iterable[str | Path]) -> list[Path]:
    raw_list = [roots] if isinstance(roots, (str, Path)) else list(roots)
    if not raw_list:
        raise ValueError("至少需要提供一个搜索目录。")

    normalized: list[Path] = []
    seen: set[str] = set()
    for item in raw_list:
        root_path = Path(item).resolve()
        if not root_path.exists():
            raise FileNotFoundError(f"目录不存在: {root_path}")
        if not root_path.is_dir():
            raise NotADirectoryError(f"路径不是目录: {root_path}")
        key = str(root_path).lower() if os.name == "nt" else str(root_path)
        if key not in seen:
            seen.add(key)
            normalized.append(root_path)
    return normalized


def _scan_single_dir(
    current: Path,
    *,
    pattern: str,
    normalized_exts: set[str],
    content_keyword: str | None,
    case_sensitive: bool,
    skip_dirs: set[str],
    skip_binary_for_content: bool,
    max_content_bytes: int,
    sort_entries: bool,
    is_cancelled: Callable[[], bool],
) -> tuple[list[Path], list[SearchResult]]:
    """扫描单个目录，返回 (待继续遍历的子目录列表, 当前目录命中的结果列表)。"""
    subdirs: list[Path] = []
    matches: list[SearchResult] = []

    try:
        with os.scandir(current) as it:
            entries = sorted(it, key=lambda e: e.name.lower()) if sort_entries else list(it)
    except OSError:
        return subdirs, matches

    for entry in entries:
        if is_cancelled():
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
            subdirs.append(Path(entry.path))
            continue

        try:
            if not entry.is_file(follow_symlinks=False):
                continue
        except OSError:
            continue

        suffix = os.path.splitext(entry.name)[1].lower()
        if normalized_exts and suffix not in normalized_exts:
            continue

        if pattern and not _match_name(entry.name, pattern, case_sensitive):
            continue

        try:
            size = entry.stat(follow_symlinks=False).st_size
        except OSError:
            size = 0

        entry_path = Path(entry.path)
        matched_line: str | None = None
        line_number: int | None = None
        if content_keyword:
            if skip_binary_for_content and suffix in BINARY_EXTENSIONS:
                continue
            if max_content_bytes > 0 and size > max_content_bytes:
                continue
            match = _find_in_content(entry_path, content_keyword, case_sensitive)
            if match is None:
                continue
            line_number, matched_line = match

        matches.append(
            SearchResult(
                path=entry_path,
                size_bytes=size,
                matched_line=matched_line,
                line_number=line_number,
            )
        )

    return subdirs, matches


def iter_search_files(
    roots: str | Path | Iterable[str | Path],
    pattern: str = "",
    *,
    extensions: Iterable[str] | None = None,
    content_keyword: str | None = None,
    case_sensitive: bool = False,
    ignored_dirs: set[str] | None = None,
    include_system_dirs: bool = False,
    stop_event: threading.Event | None = None,
    on_dir: Callable[[Path], None] | None = None,
    max_results: int | None = None,
    workers: int = DEFAULT_WORKERS,
    skip_binary_for_content: bool = True,
    max_content_bytes: int = DEFAULT_MAX_CONTENT_BYTES,
) -> Iterator[SearchResult]:
    """在指定的一个或多个根目录中流式搜索匹配的文件。

    - workers == 1：单线程确定性广度优先扫描（目录项按名称排序）。
    - workers > 1：多线程并发广度优先扫描（取消无谓排序，充分利用多核与 SSD 并行 I/O）。
    """
    root_paths = _normalize_roots(roots)
    worker_count = max(1, int(workers))

    if ignored_dirs is not None:
        skip_dirs = {d.lower() for d in ignored_dirs}
    elif include_system_dirs:
        skip_dirs = set()
    else:
        skip_dirs = {d.lower() for d in (DEFAULT_IGNORED_DIRS | SYSTEM_IGNORED_DIRS)}

    normalized_exts = {
        ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        for ext in (extensions or [])
        if ext.strip()
    }

    if worker_count == 1:
        pending: deque[Path] = deque(root_paths)
        visited: set[str] = {
            str(p).lower() if os.name == "nt" else str(p) for p in root_paths
        }
        yielded = 0

        def _is_cancelled() -> bool:
            return bool(stop_event and stop_event.is_set())

        while pending:
            if _is_cancelled():
                return
            current = pending.popleft()
            if on_dir is not None:
                on_dir(current)

            subdirs, matches = _scan_single_dir(
                current,
                pattern=pattern,
                normalized_exts=normalized_exts,
                content_keyword=content_keyword,
                case_sensitive=case_sensitive,
                skip_dirs=skip_dirs,
                skip_binary_for_content=skip_binary_for_content,
                max_content_bytes=max_content_bytes,
                sort_entries=True,
                is_cancelled=_is_cancelled,
            )

            for item in matches:
                yield item
                yielded += 1
                if max_results is not None and yielded >= max_results:
                    return

            for child in subdirs:
                key = str(child).lower() if os.name == "nt" else str(child)
                if key not in visited:
                    visited.add(key)
                    pending.append(child)
        return

    # --- 多线程并发广度优先遍历 ---
    internal_stop = threading.Event()
    cond = threading.Condition()
    pending_dirs: deque[Path] = deque(root_paths)
    visited_dirs: set[str] = {
        str(p).lower() if os.name == "nt" else str(p) for p in root_paths
    }
    in_flight = 0
    out_queue: std_queue.Queue[SearchResult | None] = std_queue.Queue()

    def _cancelled() -> bool:
        return internal_stop.is_set() or bool(stop_event and stop_event.is_set())

    def _worker() -> None:
        nonlocal in_flight
        while True:
            with cond:
                while not pending_dirs and in_flight > 0 and not _cancelled():
                    cond.wait(timeout=0.05)
                if _cancelled() or (not pending_dirs and in_flight == 0):
                    cond.notify_all()
                    return
                current = pending_dirs.popleft()
                in_flight += 1

            if on_dir is not None:
                on_dir(current)

            subdirs, matches = _scan_single_dir(
                current,
                pattern=pattern,
                normalized_exts=normalized_exts,
                content_keyword=content_keyword,
                case_sensitive=case_sensitive,
                skip_dirs=skip_dirs,
                skip_binary_for_content=skip_binary_for_content,
                max_content_bytes=max_content_bytes,
                sort_entries=False,
                is_cancelled=_cancelled,
            )

            for item in matches:
                if _cancelled():
                    break
                out_queue.put(item)

            with cond:
                if not _cancelled():
                    for child in subdirs:
                        key = str(child).lower() if os.name == "nt" else str(child)
                        if key not in visited_dirs:
                            visited_dirs.add(key)
                            pending_dirs.append(child)
                in_flight -= 1
                cond.notify_all()

    threads = [
        threading.Thread(target=_worker, daemon=True) for _ in range(worker_count)
    ]

    def _join_and_finish() -> None:
        for t in threads:
            t.join()
        out_queue.put(None)

    for t in threads:
        t.start()
    finisher = threading.Thread(target=_join_and_finish, daemon=True)
    finisher.start()

    yielded = 0
    try:
        while True:
            if stop_event and stop_event.is_set():
                internal_stop.set()
                with cond:
                    cond.notify_all()
                break
            try:
                item = out_queue.get(timeout=0.05)
            except std_queue.Empty:
                continue
            if item is None:
                break
            yield item
            yielded += 1
            if max_results is not None and yielded >= max_results:
                internal_stop.set()
                with cond:
                    cond.notify_all()
                break
    finally:
        internal_stop.set()
        with cond:
            cond.notify_all()
        finisher.join(timeout=2.0)


def search_files(
    root: str | Path | Iterable[str | Path],
    pattern: str = "",
    *,
    extensions: Iterable[str] | None = None,
    content_keyword: str | None = None,
    case_sensitive: bool = False,
    ignored_dirs: set[str] | None = None,
    include_system_dirs: bool = False,
    max_results: int | None = None,
    workers: int = DEFAULT_WORKERS,
    skip_binary_for_content: bool = True,
    max_content_bytes: int = DEFAULT_MAX_CONTENT_BYTES,
) -> list[SearchResult]:
    """在指定目录中搜索匹配的文件并返回列表。"""
    return list(
        iter_search_files(
            root,
            pattern=pattern,
            extensions=extensions,
            content_keyword=content_keyword,
            case_sensitive=case_sensitive,
            ignored_dirs=ignored_dirs,
            include_system_dirs=include_system_dirs,
            max_results=max_results,
            workers=workers,
            skip_binary_for_content=skip_binary_for_content,
            max_content_bytes=max_content_bytes,
        )
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="file_searcher",
        description="轻量级文件搜索器：支持实时多线程搜索（方案A）与本地索引秒搜（方案B）。",
    )
    parser.add_argument("root", nargs="?", default=".", help="要搜索的根目录（默认当前目录）")
    parser.add_argument(
        "-p",
        "--pattern",
        default="",
        help="文件名关键词（空格分隔多词）或通配符，例如 '报告 2026' 或 *.py",
    )
    parser.add_argument("-e", "--ext", nargs="*", help="按扩展名过滤，例如 py md")
    parser.add_argument("-c", "--content", default=None, help="在文本文件内容中搜索关键字")
    parser.add_argument(
        "-s", "--case-sensitive", action="store_true", help="区分大小写匹配"
    )
    parser.add_argument(
        "--common",
        action="store_true",
        help="不知道文件位置时，搜索常用个人目录（桌面/文档/下载等）",
    )
    parser.add_argument(
        "--all-drives",
        action="store_true",
        help="不知道文件位置时，全盘搜索所有可用磁盘",
    )
    parser.add_argument(
        "--include-system", action="store_true", help="包含系统及默认忽略目录"
    )
    parser.add_argument(
        "--mode",
        choices=("realtime", "index"),
        default="realtime",
        help="搜索模式：realtime（方案A实时多线程）或 index（方案B本地SQLite索引）",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=f"实时搜索并发线程数（默认 {DEFAULT_WORKERS}）",
    )
    parser.add_argument(
        "--index-db",
        default=None,
        help="自定义方案B索引数据库文件路径（默认读取设置中的路径）",
    )
    parser.add_argument(
        "--build-index",
        action="store_true",
        help="为当前指定范围建立/增量刷新本地索引后退出",
    )
    parser.add_argument(
        "--compact-index",
        action="store_true",
        help="无损压缩现有索引数据库（自动升级 V2 紧凑结构并回收空闲页）",
    )
    parser.add_argument(
        "--no-history", action="store_true", help="本次搜索不写入历史记录"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.all_drives:
        roots: str | list[Path] = list_available_drives()
        base_root: Path | None = None
        scope_name = "全盘搜索（所有本地磁盘）"
    elif args.common:
        roots = get_common_user_dirs()
        base_root = None
        scope_name = "常用个人目录（桌面/文档/下载等）"
    else:
        roots = args.root
        base_root = Path(args.root).resolve()
        scope_name = "指定目录"

    root_list: list[Path] = [base_root] if base_root is not None else list(roots)

    if args.compact_index:
        from file_index import FileIndex, load_app_settings

        db_path = Path(args.index_db) if args.index_db else load_app_settings().index_db_path
        idx = FileIndex(db_path)
        if not idx.exists():
            print(f"错误: 索引文件不存在（{db_path}）。")
            return 1
        c = idx.compact()
        saved = max(0, c.before_bytes - c.after_bytes)
        pct = (saved / c.before_bytes * 100.0) if c.before_bytes > 0 else 0.0
        print(
            f"压缩瘦身完成：{db_path}\n"
            f"  体积变化：{format_size(c.before_bytes)} -> {format_size(c.after_bytes)}（节省 {pct:.1f}%，耗时 {c.elapsed_seconds:.2f}s）"
        )
        return 0

    if args.build_index:
        from file_index import FileIndex, load_app_settings

        db_path = Path(args.index_db) if args.index_db else load_app_settings().index_db_path
        idx = FileIndex(db_path)
        build_stats = idx.build_or_refresh(
            root_list,
            include_system_dirs=args.include_system,
        )
        st = idx.stats()
        print(
            f"索引构建完成：{st.db_path}\n"
            f"  目录数：{st.dir_count}（本次刷新 {build_stats.refreshed_dirs}，跳过未变 {build_stats.skipped_dirs}）\n"
            f"  文件数：{st.file_count} | 占用：{format_size(st.size_bytes)} | 耗时：{build_stats.elapsed_seconds:.2f}s"
        )
        return 0

    try:
        if args.mode == "index":
            from file_index import FileIndex, load_app_settings

            db_path = (
                Path(args.index_db)
                if args.index_db
                else load_app_settings().index_db_path
            )
            idx = FileIndex(db_path)
            if not idx.exists():
                print(f"错误: 索引文件不存在（{db_path}），请先加 --build-index 建立索引或使用 --mode realtime。")
                return 1
            results = idx.search(
                pattern=args.pattern,
                roots=root_list,
                extensions=args.ext,
                content_keyword=args.content,
                case_sensitive=args.case_sensitive,
            )
        else:
            results = search_files(
                roots,
                pattern=args.pattern,
                extensions=args.ext,
                content_keyword=args.content,
                case_sensitive=args.case_sensitive,
                include_system_dirs=args.include_system,
                workers=args.workers,
            )
    except (FileNotFoundError, NotADirectoryError, ValueError) as exc:
        print(f"错误: {exc}")
        return 1

    if not args.no_history:
        try:
            from search_history import HistoryStore

            dir_counts = Counter(str(item.path.parent) for item in results)
            HistoryStore().record_search(
                pattern=args.pattern,
                scope=scope_name,
                roots=list(root_list),
                extensions=args.ext,
                content_keyword=args.content,
                result_count=len(results),
                sample_dirs=[d for d, _ in dir_counts.most_common(5)],
            )
        except OSError:
            pass

    if not results:
        print("未找到匹配的文件。")
        return 0

    print(f"共找到 {len(results)} 个匹配文件：\n")
    for item in results:
        display_path = item.path
        if base_root is not None:
            try:
                display_path = item.path.relative_to(base_root)
            except ValueError:
                pass
        line = f"  - {display_path} ({format_size(item.size_bytes)})"
        if item.line_number is not None and item.matched_line is not None:
            line += f"\n      第 {item.line_number} 行: {item.matched_line}"
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
