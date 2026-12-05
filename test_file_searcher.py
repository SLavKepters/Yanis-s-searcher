"""file_searcher、register_context_menu 与 gui_searcher 辅助函数的单元测试。"""

from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from file_index import (
    AppSettings,
    FileIndex,
    SEARCH_MODE_INDEX,
    load_app_settings,
    save_app_settings,
)
from file_searcher import (
    format_size,
    get_common_user_dirs,
    iter_search_files,
    list_available_drives,
    search_files,
)
from gui_searcher import sanitize_cli_dir
from register_context_menu import build_menu_entries, resolve_pythonw
from search_history import HistoryStore


class TestFileSearcher(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

        (self.root / "notes.md").write_text("# 项目笔记\n支持内容检索\n", encoding="utf-8")
        (self.root / "App.py").write_text(
            "def hello():\n    return 'Hello World'\n", encoding="utf-8"
        )
        (self.root / "年度报告_2026_财务预算.pdf").write_bytes(b"%PDF-1.4")

        sub = self.root / "docs"
        sub.mkdir()
        (sub / "guide.txt").write_text("快速上手指南\nHello searcher\n", encoding="utf-8")
        deep = sub / "archive" / "old"
        deep.mkdir(parents=True)
        (deep / "2026_预算_草稿.txt").write_text("draft", encoding="utf-8")

        ignored = self.root / "__pycache__"
        ignored.mkdir()
        (ignored / "App.cpython-313.pyc").write_bytes(b"\x00\x01")

        sys_dir = self.root / "AppData"
        sys_dir.mkdir()
        (sys_dir / "budget_2026.log").write_text("cache", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_search_by_wildcard(self) -> None:
        results = search_files(self.root, pattern="*.py")
        self.assertEqual([r.path.name for r in results], ["App.py"])

    def test_search_by_multi_keywords_unordered(self) -> None:
        # 空格分隔多个关键词，顺序不限
        results = search_files(self.root, pattern="预算 2026")
        names = [r.path.name for r in results]
        # 广度优先：根目录浅层文件应排在深层目录文件前面
        self.assertEqual(names, ["年度报告_2026_财务预算.pdf", "2026_预算_草稿.txt"])

    def test_search_by_keywords_and_wildcard_combo(self) -> None:
        results = search_files(self.root, pattern="报告 *.pdf")
        self.assertEqual([r.path.name for r in results], ["年度报告_2026_财务预算.pdf"])

    def test_search_by_extension_and_ignore_default_dirs(self) -> None:
        results = search_files(self.root, extensions=["md", ".txt"])
        self.assertEqual(
            [r.path.name for r in results],
            ["notes.md", "guide.txt", "2026_预算_草稿.txt"],
        )

    def test_system_dir_skip_and_include(self) -> None:
        default_res = search_files(self.root, pattern="budget")
        self.assertEqual(default_res, [])

        included_res = search_files(
            self.root, pattern="budget", include_system_dirs=True
        )
        self.assertEqual([r.path.name for r in included_res], ["budget_2026.log"])

        # 如果用户主动指定 AppData 作为搜索根目录，依然能搜到内部文件
        explicit_root_res = search_files(self.root / "AppData", pattern="budget")
        self.assertEqual([r.path.name for r in explicit_root_res], ["budget_2026.log"])

    def test_multi_roots_search(self) -> None:
        results = search_files(
            [self.root / "docs", self.root / "AppData"],
            pattern="2026",
        )
        self.assertEqual(
            sorted(r.path.name for r in results),
            ["2026_预算_草稿.txt", "budget_2026.log"],
        )

    def test_cancel_and_max_results(self) -> None:
        stop_event = threading.Event()
        collected = []
        for item in iter_search_files(self.root, stop_event=stop_event):
            collected.append(item)
            stop_event.set()
        self.assertEqual(len(collected), 1)

        capped = search_files(self.root, max_results=2)
        self.assertEqual(len(capped), 2)

    def test_case_sensitivity(self) -> None:
        insensitive = search_files(self.root, pattern="app")
        sensitive = search_files(self.root, pattern="app", case_sensitive=True)
        self.assertEqual(len(insensitive), 1)
        self.assertEqual(len(sensitive), 0)

    def test_search_by_content(self) -> None:
        results = search_files(self.root, content_keyword="hello")
        self.assertEqual(len(results), 2)
        by_name = {r.path.name: (r.line_number, r.matched_line) for r in results}
        self.assertEqual(by_name["App.py"], (1, "def hello():"))
        self.assertEqual(by_name["guide.txt"], (2, "Hello searcher"))

    def test_format_size(self) -> None:
        self.assertEqual(format_size(512), "512 B")
        self.assertEqual(format_size(2048), "2.0 KB")

    def test_windows_helpers(self) -> None:
        drives = list_available_drives()
        self.assertTrue(len(drives) >= 1)
        common = get_common_user_dirs()
        self.assertTrue(all(p.is_dir() for p in common))


class TestWindowsIntegrationHelpers(unittest.TestCase):
    def test_sanitize_cli_dir(self) -> None:
        self.assertIsNone(sanitize_cli_dir(None))
        self.assertIsNone(sanitize_cli_dir("   "))
        self.assertEqual(sanitize_cli_dir('C:"'), "C:\\")
        self.assertEqual(sanitize_cli_dir('"F:\\Studyfiles\\小项目"'), "F:\\Studyfiles\\小项目")

    def test_build_menu_entries(self) -> None:
        fake_script = Path("f:/Studyfiles/小项目/文件搜索器/gui_searcher.py")
        entries = build_menu_entries(script_path=fake_script)
        self.assertEqual(len(entries), 3)
        keys = [k for k, _ in entries]
        cmds = [c for _, c in entries]
        self.assertTrue(any("Directory\\shell\\" in k for k in keys))
        self.assertTrue(any("Directory\\Background\\shell\\" in k for k in keys))
        self.assertTrue(any("Drive\\shell\\" in k for k in keys))
        self.assertTrue(any('"%V"' in c for c in cmds))
        self.assertTrue(any('"%1"' in c for c in cmds))
        self.assertTrue(resolve_pythonw().exists())

    def test_build_menu_entries_for_frozen_launcher(self) -> None:
        fake_exe = Path("C:/Program Files/YanisSearcher/YanisSearcher.exe")
        entries = build_menu_entries(launcher_exe=fake_exe)
        self.assertEqual(len(entries), 3)
        cmds = [c for _, c in entries]
        expected_prefix = f'"{fake_exe.resolve()}" '
        self.assertTrue(all(c.startswith(expected_prefix) for c in cmds))
        self.assertTrue(all("gui_searcher.py" not in c for c in cmds))
        self.assertTrue(any('"%V"' in c for c in cmds))
        self.assertTrue(any('"%1"' in c for c in cmds))


class TestSearchHistory(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.history_path = Path(self._tmp.name) / "history.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_record_search_and_file_hit_persistence(self) -> None:
        store = HistoryStore(self.history_path)
        t0 = datetime(2026, 12, 5, 19, 0, 0)

        rec = store.record_search(
            pattern="预算 2026",
            scope="全盘搜索",
            roots=["F:\\"],
            extensions=["pdf"],
            result_count=3,
            sample_dirs=["F:\\Work\\2026", "F:\\Work\\2026", "D:\\Docs"],
            now=t0,
        )
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec.sample_dirs, ["F:\\Work\\2026", "D:\\Docs"])

        hit = store.record_file_hit(
            "F:\\Work\\2026\\年度预算.pdf",
            query="预算 2026",
            action="open_file",
            now=t0,
        )
        self.assertEqual(hit.drive, "F:")
        self.assertEqual(hit.extension, ".pdf")

        # 重新加载确认持久化成功
        reloaded = HistoryStore(self.history_path)
        self.assertEqual(reloaded.recent_keywords(), ["预算 2026"])
        self.assertEqual(len(reloaded.recent_searches()), 1)
        self.assertEqual(len(reloaded.recent_file_hits()), 1)
        self.assertEqual(reloaded.recent_file_hits()[0].directory, "F:\\Work\\2026")

    def test_count_limits_and_dedup(self) -> None:
        store = HistoryStore(
            self.history_path,
            max_search_records=3,
            max_file_records=4,
            dedup_window_seconds=10,
        )
        base = datetime(2026, 12, 5, 19, 0, 0)

        # 10 秒内完全相同的搜索应去重合并
        store.record_search(pattern="dup", scope="指定目录", roots=["F:\\a"], now=base)
        store.record_search(
            pattern="dup",
            scope="指定目录",
            roots=["F:\\a"],
            result_count=5,
            now=base + timedelta(seconds=3),
        )
        self.assertEqual(len(store.recent_searches()), 1)
        self.assertEqual(store.recent_searches()[0].result_count, 5)

        # 超出条数上限时自动淘汰最旧记录
        for i in range(5):
            store.record_search(
                pattern=f"kw_{i}",
                scope="指定目录",
                roots=["F:\\a"],
                now=base + timedelta(minutes=i + 1),
            )
        recent = store.recent_searches()
        self.assertEqual([r.pattern for r in recent], ["kw_4", "kw_3", "kw_2"])

        for i in range(6):
            store.record_file_hit(
                f"F:\\Work\\file_{i}.txt",
                query="kw",
                action="open_file",
                now=base + timedelta(minutes=i + 1),
            )
        hits = store.recent_file_hits()
        self.assertEqual(len(hits), 4)
        self.assertEqual(Path(hits[0].file_path).name, "file_5.txt")

    def test_retention_days_auto_cleanup(self) -> None:
        store = HistoryStore(self.history_path, retention_days=30)
        old_time = datetime(2026, 1, 1, 10, 0, 0)
        new_time = datetime(2026, 12, 5, 10, 0, 0)

        store.record_search(pattern="old_kw", scope="全盘", roots=["C:\\"], now=old_time)
        store.record_file_hit("C:\\old\\a.txt", query="old_kw", now=old_time)

        # 写入新记录时自动清理已超过 30 天的旧记录
        store.record_search(pattern="new_kw", scope="全盘", roots=["F:\\"], now=new_time)
        self.assertEqual([r.pattern for r in store.recent_searches()], ["new_kw"])
        self.assertEqual(store.recent_file_hits(), [])

    def test_hard_byte_size_limit(self) -> None:
        store = HistoryStore(
            self.history_path,
            max_search_records=500,
            max_file_records=500,
            max_file_bytes=2048,
        )
        base = datetime(2026, 12, 5, 19, 0, 0)
        long_dir = "F:\\" + ("very_long_folder_name_" * 4)
        for i in range(40):
            store.record_file_hit(
                f"{long_dir}\\document_{i}.pdf",
                query=f"keyword_{i}",
                action="reveal_in_explorer",
                now=base + timedelta(minutes=i),
            )

        st = store.stats()
        self.assertLessEqual(st.size_bytes, 2048)
        self.assertGreater(st.file_hit_count, 0)

    def test_corrupted_file_recovery_and_clear(self) -> None:
        self.history_path.write_text("{broken json!!!", encoding="utf-8")
        store = HistoryStore(self.history_path)
        self.assertEqual(store.recent_searches(), [])
        store.record_search(pattern="ok", scope="指定目录", roots=["F:\\"])
        self.assertEqual(store.recent_keywords(), ["ok"])
        store.clear_all()
        self.assertEqual(store.stats().search_count, 0)
        self.assertEqual(store.stats().file_hit_count, 0)


class TestSpeedOptimizations(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.data_root = self.base / "workspace"
        self.data_root.mkdir()

        (self.data_root / "2026_年度报告.txt").write_text(
            "第一行\n包含关键字alpha\n", encoding="utf-8"
        )
        (self.data_root / "fake_binary.exe").write_text(
            "contains alpha but binary ext", encoding="utf-8"
        )
        (self.data_root / "huge.txt").write_text("alpha " * 500, encoding="utf-8")

        sub = self.data_root / "projects" / "finance"
        sub.mkdir(parents=True)
        (sub / "预算_2026_终版.md").write_text("预算说明 alpha\n", encoding="utf-8")
        (sub / "notes_2026.py").write_text("x = 1\n", encoding="utf-8")

        self.db_path = self.base / "custom_dir" / "my_index.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parallel_and_content_guards_option_a(self) -> None:
        # 多线程与单线程找到完全一致的文件集合
        single = {r.path for r in search_files(self.data_root, pattern="2026", workers=1)}
        parallel = {r.path for r in search_files(self.data_root, pattern="2026", workers=4)}
        self.assertEqual(single, parallel)
        self.assertEqual(len(parallel), 3)

        # 内容搜索默认跳过二进制后缀和超过 max_content_bytes 的文件
        hits = search_files(
            self.data_root,
            content_keyword="alpha",
            max_content_bytes=200,
            workers=4,
        )
        self.assertEqual(
            sorted(r.path.name for r in hits),
            ["2026_年度报告.txt", "预算_2026_终版.md"],
        )

    def test_sqlite_index_build_search_and_incremental_refresh(self) -> None:
        idx = FileIndex(self.db_path)
        self.assertFalse(idx.exists())

        first = idx.build_or_refresh([self.data_root])
        self.assertTrue(idx.exists())
        self.assertGreater(first.refreshed_dirs, 0)
        self.assertEqual(first.skipped_dirs, 0)
        self.assertTrue(idx.covers_roots([self.data_root]))
        self.assertTrue(idx.covers_roots([self.data_root / "projects"]))

        # 多关键词乱序匹配
        res = idx.search(pattern="2026 预算", roots=[self.data_root])
        self.assertEqual([r.path.name for r in res], ["预算_2026_终版.md"])

        # 通配符 + 扩展名过滤
        py_res = idx.search(pattern="notes*", extensions=["py"], roots=[self.data_root])
        self.assertEqual([r.path.name for r in py_res], ["notes_2026.py"])

        # 索引筛文件名 + 内容检索联动（同时跳过二进制）
        combo = idx.search(content_keyword="alpha", roots=[self.data_root], max_content_bytes=200)
        self.assertEqual(
            sorted(r.path.name for r in combo),
            ["2026_年度报告.txt", "预算_2026_终版.md"],
        )

        # 未变动目录在增量刷新时应被跳过
        second = idx.build_or_refresh([self.data_root])
        self.assertEqual(second.refreshed_dirs, 0)
        self.assertGreater(second.skipped_dirs, 0)

        # 新增文件后增量刷新可立刻搜到
        new_file = self.data_root / "projects" / "fresh_2026.txt"
        new_file.write_text("new", encoding="utf-8")
        third = idx.build_or_refresh([self.data_root])
        self.assertGreaterEqual(third.refreshed_dirs, 1)
        fresh = idx.search(pattern="fresh 2026", roots=[self.data_root])
        self.assertEqual([r.path.name for r in fresh], ["fresh_2026.txt"])

    def test_index_custom_location_move_delete_and_settings(self) -> None:
        idx = FileIndex(self.db_path)
        idx.build_or_refresh([self.data_root])
        old_count = idx.stats().file_count
        self.assertGreater(old_count, 0)

        # 迁移索引到新自定义目录
        new_db = self.base / "another_drive_sim" / "moved_index.db"
        idx.move_to(new_db, migrate=True)
        self.assertFalse(self.db_path.exists())
        self.assertTrue(new_db.exists())
        self.assertEqual(idx.stats().file_count, old_count)

        # 配置持久化自定义路径和模式
        settings_file = self.base / "settings.json"
        save_app_settings(
            AppSettings(index_db_path=new_db, search_mode=SEARCH_MODE_INDEX, workers=6),
            settings_file,
        )
        loaded = load_app_settings(settings_file)
        self.assertEqual(loaded.index_db_path, new_db)
        self.assertEqual(loaded.search_mode, SEARCH_MODE_INDEX)
        self.assertEqual(loaded.workers, 6)

        # 一键删除释放空间
        self.assertTrue(idx.delete())
        self.assertFalse(idx.exists())

    def test_v1_to_v2_lossless_migration_and_shrink(self) -> None:
        v1_db = self.base / "legacy_v1.db"
        conn = sqlite3.connect(str(v1_db))
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE directories (dir_key TEXT PRIMARY KEY, dir_path TEXT NOT NULL, mtime_ns INTEGER NOT NULL);
            CREATE TABLE files (
                id INTEGER PRIMARY KEY,
                dir_key TEXT NOT NULL,
                dir_path TEXT NOT NULL,
                name TEXT NOT NULL,
                name_lower TEXT NOT NULL,
                ext TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL
            );
            CREATE INDEX idx_files_dir_key ON files(dir_key);
            CREATE INDEX idx_files_ext ON files(ext);
            CREATE INDEX idx_files_name_lower ON files(name_lower);
            """
        )
        for d in range(25):
            dp = f"F:\\Workspaces\\Project_Alpha\\Module_{d:02d}\\SubFolder\\Assets"
            dk = dp.lower()
            conn.execute(
                "INSERT INTO directories (dir_key, dir_path, mtime_ns) VALUES (?, ?, ?)",
                (dk, dp, 1000 + d),
            )
            rows = [
                (
                    dk,
                    dp,
                    f"Quarterly_Report_2026_{d}_{i}.pdf",
                    f"quarterly_report_2026_{d}_{i}.pdf",
                    ".pdf",
                    4096 + i,
                    2000 + i,
                )
                for i in range(40)
            ]
            conn.executemany(
                "INSERT INTO files (dir_key, dir_path, name, name_lower, ext, size_bytes, mtime_ns) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('indexed_roots', '[\"F:\\\\Workspaces\"]')"
        )
        conn.commit()
        conn.close()

        idx = FileIndex(v1_db)
        self.assertEqual(idx.stats().schema_version, "1")
        self.assertEqual(idx.stats().file_count, 1000)

        comp = idx.compact()
        self.assertTrue(comp.migrated_from_v1)
        self.assertLess(comp.after_bytes, comp.before_bytes * 0.4)

        st = idx.stats()
        self.assertEqual(st.schema_version, "2")
        self.assertEqual(st.file_count, 1000)
        self.assertEqual(st.dir_count, 25)

        hits = idx.search(pattern="report 2026 _12_5", extensions=["pdf"])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].path.name, "Quarterly_Report_2026_12_5.pdf")
        self.assertEqual(hits[0].size_bytes, 4101)


if __name__ == "__main__":
    unittest.main()
