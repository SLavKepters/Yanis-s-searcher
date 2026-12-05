"""文件搜索器桌面端（现代化 Tkinter GUI），支持与 Windows 文件资源管理器双向联动。

视觉与交互设计：
- 极浅冷灰底色 (#F3F4F6) + 纯白卡片 (#FFFFFF) + 1px 细边框 (#E5E7EB)
- 主题蓝实心主按钮 (#0078D4)，输入焦点蓝色高亮，列表表头浅灰 + 斑马纹
- Microsoft YaHei UI / Segoe UI 统一字体层级
- 支持方案 A（实时多线程）与方案 B（本地 SQLite 索引 + 自定义存放位置）自由切换
"""

from __future__ import annotations

from collections import Counter
import ctypes
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable

from file_index import (
    FileIndex,
    SEARCH_MODE_INDEX,
    SEARCH_MODE_REALTIME,
    load_app_settings,
    save_app_settings,
)
from file_searcher import (
    SearchResult,
    format_size,
    get_common_user_dirs,
    iter_search_files,
    list_available_drives,
)
from register_context_menu import (
    install_context_menu,
    is_installed,
    uninstall_context_menu,
)
from search_history import HistoryStore, SearchRecord

SCOPE_COMMON = "常用个人目录（桌面/文档/下载等）"
SCOPE_ALL_DRIVES = "全盘搜索（所有本地磁盘）"
SCOPE_CUSTOM = "指定目录"
MAX_DISPLAY_RESULTS = 5000

# --- 现代浅色主题色彩与字体规范 ---
BG_APP = "#F3F4F6"
BG_CARD = "#FFFFFF"
BG_SUBTLE = "#F9FAFB"
BG_ZEBRA = "#FAFAFA"
BG_SELECTED = "#E0F2FE"
BG_BTN_HOVER = "#F3F4F6"
BG_DISABLED = "#F3F4F6"
BG_PRIMARY_DISABLED = "#E5E7EB"

BORDER_CARD = "#E5E7EB"
BORDER_INPUT = "#D1D5DB"

PRIMARY = "#0078D4"
PRIMARY_HOVER = "#106EBE"
PRIMARY_ACTIVE = "#005A9E"

TEXT_TITLE = "#111827"
TEXT_BODY = "#374151"
TEXT_MUTED = "#6B7280"
TEXT_DISABLED = "#9CA3AF"

FONT_TITLE = ("Microsoft YaHei UI", 11, "bold")
FONT_BODY = ("Microsoft YaHei UI", 10)
FONT_BODY_BOLD = ("Microsoft YaHei UI", 10, "bold")
FONT_MUTED = ("Microsoft YaHei UI", 9)
FONT_TABLE = ("Microsoft YaHei UI", 9)
FONT_TABLE_HEAD = ("Microsoft YaHei UI", 9, "bold")
FONT_PATH = ("Segoe UI", 9)


def sanitize_cli_dir(raw: str | None) -> str | None:
    """清理 Windows 右键传入目录路径时可能出现的尾随引号（如盘符 C:\\\"）。"""
    if not raw:
        return None
    cleaned = raw.strip().strip('"').strip("'")
    if not cleaned:
        return None
    if os.name == "nt" and len(cleaned) == 2 and cleaned[1] == ":":
        cleaned += "\\"
    return cleaned


def enable_windows_dpi_awareness() -> None:
    """在 Windows 高分屏下启用 DPI 感知，避免界面模糊。"""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def set_windows_app_id(app_id: str = "Yanis.FileSearcher.Desktop.1") -> None:
    """设置独立 Windows AppUserModelID，防止任务栏把窗口归并并显示为 Python 图标。"""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def resolve_app_icon_path() -> Path | None:
    """按打包目录 -> PyInstaller 临时解包目录 -> 源码目录顺序定位应用图标。"""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "app_icon.ico")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "app_icon.ico")
    candidates.append(Path(__file__).resolve().parent / "app_icon.ico")

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def apply_window_icon(root: tk.Tk) -> None:
    """为主窗口、所有子弹窗及 Windows 任务栏应用放大镜图标。"""
    if os.name != "nt":
        return
    ico_path = resolve_app_icon_path()
    if ico_path is None and not getattr(sys, "frozen", False):
        fallback_path = Path(__file__).resolve().parent / "app_icon.ico"
        try:
            from build_launcher import generate_app_icon

            generate_app_icon(fallback_path)
            ico_path = fallback_path
        except Exception:
            return
    if ico_path is None:
        return
    try:
        root.iconbitmap(default=str(ico_path))
    except tk.TclError:
        pass


def reveal_in_explorer(path: Path) -> None:
    """在 Windows 文件资源管理器中打开并高亮选中目标文件。"""
    if os.name == "nt":
        subprocess.Popen(["explorer", f"/select,{path}"])
    else:
        open_folder(path.parent)


def open_file(path: Path) -> None:
    """使用系统默认程序打开文件。"""
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(path)])


def open_folder(path: Path) -> None:
    """打开文件所在目录。"""
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(path)])


class ModernButton(tk.Frame):
    """扁平现代按钮：支持主题蓝主按钮与白底细边框次级按钮。"""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        text: str,
        command: Callable[[], None] | None = None,
        variant: str = "secondary",
        state: str = tk.NORMAL,
        padx: int = 12,
        pady: int = 5,
    ) -> None:
        self._variant = variant
        self._state = state

        border_color = PRIMARY if variant == "primary" else BORDER_INPUT
        super().__init__(
            parent,
            bg=border_color,
            bd=0,
            highlightthickness=0,
        )

        self._btn = tk.Button(
            self,
            text=text,
            command=command,
            relief=tk.FLAT,
            bd=0,
            highlightthickness=0,
            padx=padx,
            pady=pady,
            font=FONT_BODY_BOLD if variant == "primary" else FONT_BODY,
            cursor="hand2" if state == tk.NORMAL else "arrow",
        )
        pad = 0 if variant == "primary" else 1
        self._btn.pack(fill=tk.BOTH, expand=True, padx=pad, pady=pad)

        self._btn.bind("<Enter>", self._on_enter)
        self._btn.bind("<Leave>", self._on_leave)
        self._apply_colors(hover=False)
        self._btn.configure(state=state)

    def _apply_colors(self, *, hover: bool) -> None:
        if self._state == tk.DISABLED:
            if self._variant == "primary":
                bg, fg, border = BG_PRIMARY_DISABLED, TEXT_DISABLED, BG_PRIMARY_DISABLED
            else:
                bg, fg, border = BG_DISABLED, TEXT_DISABLED, BORDER_CARD
            self.configure(bg=border)
            self._btn.configure(
                bg=bg,
                fg=fg,
                disabledforeground=TEXT_DISABLED,
                activebackground=bg,
                activeforeground=fg,
                cursor="arrow",
            )
            return

        if self._variant == "primary":
            bg = PRIMARY_HOVER if hover else PRIMARY
            self.configure(bg=bg)
            self._btn.configure(
                bg=bg,
                fg="#FFFFFF",
                activebackground=PRIMARY_ACTIVE,
                activeforeground="#FFFFFF",
                cursor="hand2",
            )
        else:
            bg = BG_BTN_HOVER if hover else BG_CARD
            border = "#9CA3AF" if hover else BORDER_INPUT
            self.configure(bg=border)
            self._btn.configure(
                bg=bg,
                fg=TEXT_BODY,
                activebackground=BORDER_CARD,
                activeforeground=TEXT_TITLE,
                cursor="hand2",
            )

    def _on_enter(self, _event: object = None) -> None:
        if self._state != tk.DISABLED:
            self._apply_colors(hover=True)

    def _on_leave(self, _event: object = None) -> None:
        self._apply_colors(hover=False)

    def configure(self, cnf: dict[str, Any] | None = None, **kwargs: Any) -> Any:  # type: ignore[override]
        btn_opts: dict[str, Any] = {}
        if "state" in kwargs:
            self._state = kwargs.pop("state")
            btn_opts["state"] = self._state
        if "text" in kwargs:
            btn_opts["text"] = kwargs.pop("text")
        if "command" in kwargs:
            btn_opts["command"] = kwargs.pop("command")

        res = super().configure(cnf, **kwargs) if (cnf or kwargs) else None
        if btn_opts:
            self._btn.configure(**btn_opts)
            self._apply_colors(hover=False)
        return res

    config = configure


class FocusEntry(tk.Frame):
    """带浅灰细边框与主题蓝聚焦高亮的现代化单行输入框。"""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        textvariable: tk.StringVar | None = None,
        font: tuple[Any, ...] = FONT_BODY,
        width: int | None = None,
        state: str = tk.NORMAL,
    ) -> None:
        super().__init__(
            parent,
            bg=BG_CARD,
            highlightbackground=BORDER_INPUT,
            highlightcolor=PRIMARY,
            highlightthickness=1,
            bd=0,
        )
        entry_kwargs: dict[str, Any] = {
            "textvariable": textvariable,
            "font": font,
            "bg": BG_CARD,
            "fg": TEXT_TITLE,
            "insertbackground": PRIMARY,
            "selectbackground": BG_SELECTED,
            "selectforeground": TEXT_TITLE,
            "disabledbackground": BG_SUBTLE,
            "disabledforeground": TEXT_MUTED,
            "readonlybackground": BG_SUBTLE,
            "relief": tk.FLAT,
            "bd": 0,
            "highlightthickness": 0,
        }
        if width is not None:
            entry_kwargs["width"] = width
        self.entry = tk.Entry(self, **entry_kwargs)
        self.entry.pack(fill=tk.BOTH, expand=True, padx=8, pady=5)
        self.entry.configure(state=state)

        self.entry.bind("<FocusIn>", self._on_focus_in)
        self.entry.bind("<FocusOut>", self._on_focus_out)
        self._sync_bg(state)

    def _on_focus_in(self, _event: object = None) -> None:
        if str(self.entry.cget("state")) == tk.NORMAL:
            super().configure(highlightbackground=PRIMARY)

    def _on_focus_out(self, _event: object = None) -> None:
        super().configure(highlightbackground=BORDER_INPUT)

    def _sync_bg(self, state: str) -> None:
        bg = BG_CARD if state == tk.NORMAL else BG_SUBTLE
        super().configure(bg=bg)

    def set_state(self, state: str) -> None:
        self.entry.configure(state=state)
        self._sync_bg(state)

    def bind_return(self, handler: Callable[[Any], Any]) -> None:
        self.entry.bind("<Return>", handler)


def create_card(
    parent: tk.Misc,
    title: str | None = None,
    *,
    padx: int = 14,
    pady: int = 12,
) -> tuple[tk.Frame, tk.Frame]:
    """创建纯白底色 + 1px 极浅灰边框的现代卡片容器。"""
    outer = tk.Frame(
        parent,
        bg=BG_CARD,
        highlightbackground=BORDER_CARD,
        highlightcolor=BORDER_CARD,
        highlightthickness=1,
        bd=0,
    )
    inner = tk.Frame(outer, bg=BG_CARD)
    inner.pack(fill=tk.BOTH, expand=True, padx=padx, pady=pady)
    if title:
        tk.Label(
            inner,
            text=title,
            font=FONT_TITLE,
            fg=TEXT_TITLE,
            bg=BG_CARD,
            anchor=tk.W,
        ).pack(fill=tk.X, pady=(0, 8))
    return outer, inner


def configure_modern_styles(root: tk.Misc) -> None:
    """配置全局现代浅色 ttk 样式（基于 clam 主题实现扁平化与精确配色）。"""
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")

    style.configure(
        "Modern.TCombobox",
        fieldbackground=BG_CARD,
        background=BG_SUBTLE,
        foreground=TEXT_TITLE,
        bordercolor=BORDER_INPUT,
        lightcolor=BORDER_INPUT,
        darkcolor=BORDER_INPUT,
        arrowcolor=TEXT_BODY,
        arrowsize=13,
        padding=(8, 4),
        font=FONT_BODY,
    )
    style.map(
        "Modern.TCombobox",
        fieldbackground=[("readonly", BG_CARD), ("disabled", BG_SUBTLE)],
        foreground=[("readonly", TEXT_TITLE), ("disabled", TEXT_MUTED)],
        bordercolor=[("focus", PRIMARY), ("hover", "#9CA3AF")],
        lightcolor=[("focus", PRIMARY), ("hover", "#9CA3AF")],
        darkcolor=[("focus", PRIMARY), ("hover", "#9CA3AF")],
        selectbackground=[("readonly", BG_CARD)],
        selectforeground=[("readonly", TEXT_TITLE)],
    )

    style.layout(
        "Modern.Treeview",
        [("Modern.Treeview.treearea", {"sticky": "nswe"})],
    )
    style.configure(
        "Modern.Treeview",
        background=BG_CARD,
        fieldbackground=BG_CARD,
        foreground=TEXT_BODY,
        borderwidth=0,
        relief="flat",
        rowheight=28,
        font=FONT_TABLE,
    )
    style.map(
        "Modern.Treeview",
        background=[("selected", BG_SELECTED)],
        foreground=[("selected", TEXT_TITLE)],
    )
    style.configure(
        "Modern.Treeview.Heading",
        background=BG_SUBTLE,
        foreground=TEXT_BODY,
        bordercolor=BORDER_CARD,
        lightcolor=BG_SUBTLE,
        darkcolor=BORDER_CARD,
        borderwidth=1,
        relief="flat",
        font=FONT_TABLE_HEAD,
        padding=(10, 7),
    )
    style.map(
        "Modern.Treeview.Heading",
        background=[("active", "#F3F4F6")],
        foreground=[("active", TEXT_TITLE)],
    )

    style.configure(
        "Modern.Vertical.TScrollbar",
        background="#D1D5DB",
        troughcolor=BG_SUBTLE,
        bordercolor=BG_SUBTLE,
        lightcolor="#D1D5DB",
        darkcolor="#D1D5DB",
        arrowcolor=TEXT_MUTED,
        relief="flat",
        width=11,
    )
    style.configure(
        "Modern.Horizontal.TScrollbar",
        background="#D1D5DB",
        troughcolor=BG_SUBTLE,
        bordercolor=BG_SUBTLE,
        lightcolor="#D1D5DB",
        darkcolor="#D1D5DB",
        arrowcolor=TEXT_MUTED,
        relief="flat",
        width=11,
    )

    style.configure(
        "Modern.TNotebook",
        background=BG_APP,
        borderwidth=0,
    )
    style.configure(
        "Modern.TNotebook.Tab",
        background=BG_APP,
        foreground=TEXT_MUTED,
        padding=(14, 7),
        font=FONT_BODY,
        borderwidth=0,
    )
    style.map(
        "Modern.TNotebook.Tab",
        background=[("selected", BG_CARD)],
        foreground=[("selected", TEXT_TITLE)],
    )

    # 下拉弹出列表字体与配色
    root.option_add("*TCombobox*Listbox.font", FONT_BODY)
    root.option_add("*TCombobox*Listbox.background", BG_CARD)
    root.option_add("*TCombobox*Listbox.foreground", TEXT_TITLE)
    root.option_add("*TCombobox*Listbox.selectBackground", BG_SELECTED)
    root.option_add("*TCombobox*Listbox.selectForeground", TEXT_TITLE)


class FileSearcherApp:
    def __init__(
        self,
        root: tk.Tk,
        initial_dir: str | None = None,
        history_store: HistoryStore | None = None,
        settings_path: str | Path | None = None,
    ) -> None:
        self.root = root
        self.root.title("Yanis's Searcher - Windows 文件搜索助手")
        self.root.geometry("1040x700")
        self.root.minsize(840, 560)
        self.root.configure(bg=BG_APP)
        apply_window_icon(self.root)

        configure_modern_styles(self.root)

        self._settings_path = Path(settings_path) if settings_path is not None else None
        self.settings = load_app_settings(self._settings_path)
        self.file_index = FileIndex(self.settings.index_db_path)

        self.history = history_store if history_store is not None else HistoryStore()
        try:
            self.history.cleanup_expired()
        except OSError:
            pass

        self.drives = list_available_drives()
        self.scope_var = tk.StringVar()
        self.dir_var = tk.StringVar()
        self.mode_var = tk.StringVar(value=self.settings.search_mode)
        self.index_badge_var = tk.StringVar()
        self.pattern_var = tk.StringVar()
        self.ext_var = tk.StringVar()
        self.content_var = tk.StringVar()
        self.case_var = tk.BooleanVar(value=False)
        self.include_sys_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="就绪：输入文件名关键词后按回车即可开始搜索。")

        self._stop_event: threading.Event | None = None
        self._worker: threading.Thread | None = None
        self._index_stop_event: threading.Event | None = None
        self._index_worker: threading.Thread | None = None
        self._result_queue: queue.Queue[SearchResult | tuple[str, str]] = queue.Queue()
        self._current_scan_dir = ""
        self._search_start_time = 0.0
        self._result_count = 0
        self._item_paths: dict[str, Path] = {}
        self._item_sizes: dict[str, int] = {}
        self._sort_reverse: dict[str, bool] = {}
        self._last_query = ""
        self._active_search_meta: dict[str, Any] | None = None
        self._matched_dir_counter: Counter[str] = Counter()

        self._build_ui()
        self._apply_initial_scope(initial_dir)
        self._refresh_context_menu_btn()
        self._refresh_keyword_history()
        self._refresh_index_badge()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        container = tk.Frame(self.root, bg=BG_APP)
        container.pack(fill=tk.BOTH, expand=True, padx=16, pady=14)

        # ================= 卡片 1：搜索范围 =================
        scope_card, scope_body = create_card(container, "搜索范围")
        scope_card.pack(fill=tk.X, pady=(0, 10))

        scope_grid = tk.Frame(scope_body, bg=BG_CARD)
        scope_grid.pack(fill=tk.X)

        scope_options = [SCOPE_COMMON, SCOPE_ALL_DRIVES, SCOPE_CUSTOM] + [
            f"磁盘 {d}" for d in self.drives
        ]
        tk.Label(
            scope_grid, text="范围：", font=FONT_BODY, fg=TEXT_BODY, bg=BG_CARD
        ).grid(row=0, column=0, sticky=tk.E, padx=(0, 6))

        self.scope_combo = ttk.Combobox(
            scope_grid,
            textvariable=self.scope_var,
            values=scope_options,
            state="readonly",
            width=30,
            style="Modern.TCombobox",
            font=FONT_BODY,
        )
        self.scope_combo.grid(row=0, column=1, sticky=tk.W, padx=(0, 14))
        self.scope_combo.bind("<<ComboboxSelected>>", self._on_scope_changed)

        tk.Label(
            scope_grid, text="目录：", font=FONT_BODY, fg=TEXT_BODY, bg=BG_CARD
        ).grid(row=0, column=2, sticky=tk.E, padx=(0, 6))

        self.dir_input = FocusEntry(
            scope_grid, textvariable=self.dir_var, font=FONT_PATH
        )
        self.dir_input.grid(row=0, column=3, sticky=tk.EW, padx=(0, 8))

        self.browse_btn = ModernButton(
            scope_grid, text="浏览...", command=self._choose_dir, padx=12, pady=4
        )
        self.browse_btn.grid(row=0, column=4)

        # 模式选择行（索引状态紧贴方案 B 右侧，缩短视线跨度）
        tk.Label(
            scope_grid, text="模式：", font=FONT_BODY, fg=TEXT_BODY, bg=BG_CARD
        ).grid(row=1, column=0, sticky=tk.E, padx=(0, 6), pady=(10, 0))

        mode_row = tk.Frame(scope_grid, bg=BG_CARD)
        mode_row.grid(row=1, column=1, columnspan=4, sticky=tk.W, pady=(10, 0))

        tk.Radiobutton(
            mode_row,
            text="方案A · 实时多线程扫描（零索引、最新）",
            variable=self.mode_var,
            value=SEARCH_MODE_REALTIME,
            command=self._on_mode_changed,
            font=FONT_BODY,
            fg=TEXT_BODY,
            bg=BG_CARD,
            activebackground=BG_CARD,
            activeforeground=TEXT_TITLE,
            selectcolor=BG_CARD,
            cursor="hand2",
            bd=0,
            highlightthickness=0,
        ).pack(side=tk.LEFT, padx=(0, 16))

        tk.Radiobutton(
            mode_row,
            text="方案B · 本地索引秒搜（毫秒级）",
            variable=self.mode_var,
            value=SEARCH_MODE_INDEX,
            command=self._on_mode_changed,
            font=FONT_BODY,
            fg=TEXT_BODY,
            bg=BG_CARD,
            activebackground=BG_CARD,
            activeforeground=TEXT_TITLE,
            selectcolor=BG_CARD,
            cursor="hand2",
            bd=0,
            highlightthickness=0,
        ).pack(side=tk.LEFT)

        tk.Label(
            mode_row,
            textvariable=self.index_badge_var,
            font=FONT_MUTED,
            fg=TEXT_MUTED,
            bg=BG_CARD,
        ).pack(side=tk.LEFT, padx=(12, 0))

        scope_grid.columnconfigure(0, minsize=56)
        scope_grid.columnconfigure(3, weight=1)

        # ================= 卡片 2：搜索条件 =================
        cond_card, cond_body = create_card(container, "搜索条件")
        cond_card.pack(fill=tk.X, pady=(0, 10))

        cond_grid = tk.Frame(cond_body, bg=BG_CARD)
        cond_grid.pack(fill=tk.X)

        # 第 0 列统一固定宽度并右对齐，确保所有右侧控件左边缘严格对齐成一条直线
        cond_grid.columnconfigure(0, minsize=112)
        cond_grid.columnconfigure(1, weight=1)

        tk.Label(
            cond_grid, text="文件名关键词：", font=FONT_BODY, fg=TEXT_BODY, bg=BG_CARD
        ).grid(row=0, column=0, sticky=tk.E, padx=(0, 8))

        kw_row = tk.Frame(cond_grid, bg=BG_CARD)
        kw_row.grid(row=0, column=1, sticky=tk.EW)

        self.pattern_entry = ttk.Combobox(
            kw_row,
            textvariable=self.pattern_var,
            values=self.history.recent_keywords(),
            style="Modern.TCombobox",
            font=FONT_BODY,
        )
        self.pattern_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.pattern_entry.bind("<Return>", lambda _e: self.start_search())

        # 主操作按钮紧贴关键词框右侧（输入即搜索动线）
        self.search_btn = ModernButton(
            kw_row,
            text="开始搜索",
            command=self.start_search,
            variant="primary",
            padx=18,
            pady=5,
        )
        self.search_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.stop_btn = ModernButton(
            kw_row,
            text="停止",
            command=self.stop_search,
            variant="secondary",
            state=tk.DISABLED,
            padx=12,
            pady=4,
        )
        self.stop_btn.pack(side=tk.LEFT)

        tk.Label(
            cond_grid,
            text="提示：不知道确切位置时，可输入空格分隔的多个关键词（如“报告 2026”）或通配符（如“*.pdf”）",
            font=FONT_MUTED,
            fg=TEXT_MUTED,
            bg=BG_CARD,
            anchor=tk.W,
        ).grid(row=1, column=1, sticky=tk.W, pady=(4, 10))

        tk.Label(
            cond_grid, text="扩展名（可选）：", font=FONT_BODY, fg=TEXT_BODY, bg=BG_CARD
        ).grid(row=2, column=0, sticky=tk.E, padx=(0, 8))

        filter_row = tk.Frame(cond_grid, bg=BG_CARD)
        filter_row.grid(row=2, column=1, sticky=tk.EW)

        self.ext_input = FocusEntry(
            filter_row, textvariable=self.ext_var, font=FONT_PATH, width=22
        )
        self.ext_input.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 14))
        self.ext_input.bind_return(lambda _e: self.start_search())

        tk.Label(
            filter_row, text="文本内容（可选）：", font=FONT_BODY, fg=TEXT_BODY, bg=BG_CARD
        ).pack(side=tk.LEFT, padx=(0, 6))

        self.content_input = FocusEntry(
            filter_row, textvariable=self.content_var, font=FONT_BODY
        )
        self.content_input.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.content_input.bind_return(lambda _e: self.start_search())

        # 复选框严格与上方输入框左边缘对齐
        opts_frame = tk.Frame(cond_grid, bg=BG_CARD)
        opts_frame.grid(row=3, column=1, sticky=tk.W, pady=(10, 0))

        tk.Checkbutton(
            opts_frame,
            text="区分大小写",
            variable=self.case_var,
            font=FONT_BODY,
            fg=TEXT_BODY,
            bg=BG_CARD,
            activebackground=BG_CARD,
            activeforeground=TEXT_TITLE,
            selectcolor=BG_CARD,
            cursor="hand2",
            bd=0,
            highlightthickness=0,
        ).pack(side=tk.LEFT, padx=(0, 18))

        tk.Checkbutton(
            opts_frame,
            text="包含系统与缓存目录（如 Windows、AppData、node_modules）",
            variable=self.include_sys_var,
            font=FONT_BODY,
            fg=TEXT_BODY,
            bg=BG_CARD,
            activebackground=BG_CARD,
            activeforeground=TEXT_TITLE,
            selectcolor=BG_CARD,
            cursor="hand2",
            bd=0,
            highlightthickness=0,
        ).pack(side=tk.LEFT)

        # ================= 辅助工具栏（分组清晰） =================
        tool_bar = tk.Frame(container, bg=BG_APP)
        tool_bar.pack(fill=tk.X, pady=(0, 10))

        ModernButton(
            tool_bar, text="清空结果", command=self.clear_results, padx=12, pady=4
        ).pack(side=tk.LEFT)

        # 细竖线分隔常规操作与数据/索引管理
        tk.Frame(tool_bar, width=1, height=22, bg=BORDER_INPUT).pack(
            side=tk.LEFT, padx=12
        )

        ModernButton(
            tool_bar, text="搜索历史", command=self._open_history_dialog, padx=12, pady=4
        ).pack(side=tk.LEFT)

        ModernButton(
            tool_bar,
            text="索引管理与路径",
            command=self._open_index_dialog,
            padx=12,
            pady=4,
        ).pack(side=tk.LEFT, padx=(8, 0))

        self.ctx_menu_btn = ModernButton(
            tool_bar,
            text="接入右键菜单",
            command=self._toggle_context_menu,
            padx=12,
            pady=4,
        )
        self.ctx_menu_btn.pack(side=tk.RIGHT)

        # ================= 卡片 3：扁平结果列表 + 底部操作栏 =================
        result_card = tk.Frame(
            container,
            bg=BG_CARD,
            highlightbackground=BORDER_CARD,
            highlightcolor=BORDER_CARD,
            highlightthickness=1,
            bd=0,
        )
        result_card.pack(fill=tk.BOTH, expand=True)

        table_frame = tk.Frame(result_card, bg=BG_CARD)
        table_frame.pack(fill=tk.BOTH, expand=True)

        columns = ("name", "folder", "size", "match")
        self.tree = ttk.Treeview(
            table_frame,
            columns=columns,
            show="headings",
            selectmode="browse",
            style="Modern.Treeview",
        )
        self.tree.heading("name", text="文件名", anchor=tk.W, command=lambda: self._sort_by("name"))
        self.tree.heading("folder", text="所在目录", anchor=tk.W, command=lambda: self._sort_by("folder"))
        self.tree.heading("size", text="大小", anchor=tk.E, command=lambda: self._sort_by("size"))
        self.tree.heading("match", text="内容命中", anchor=tk.W, command=lambda: self._sort_by("match"))

        self.tree.column("name", width=240, anchor=tk.W)
        self.tree.column("folder", width=450, anchor=tk.W)
        self.tree.column("size", width=95, anchor=tk.E)
        self.tree.column("match", width=190, anchor=tk.W)

        self.tree.tag_configure("even", background=BG_CARD)
        self.tree.tag_configure("odd", background=BG_ZEBRA)

        y_scroll = ttk.Scrollbar(
            table_frame,
            orient=tk.VERTICAL,
            command=self.tree.yview,
            style="Modern.Vertical.TScrollbar",
        )
        x_scroll = ttk.Scrollbar(
            table_frame,
            orient=tk.HORIZONTAL,
            command=self.tree.xview,
            style="Modern.Horizontal.TScrollbar",
        )
        self.tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)

        self.tree.grid(row=0, column=0, sticky=tk.NSEW)
        y_scroll.grid(row=0, column=1, sticky=tk.NS)
        x_scroll.grid(row=1, column=0, sticky=tk.EW)
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

        self.tree.bind("<Double-1>", lambda _e: self._open_selected())
        self.tree.bind("<Button-3>", self._show_row_menu)

        # 右键结果菜单
        self.row_menu = tk.Menu(
            self.root,
            tearoff=0,
            font=FONT_BODY,
            bg=BG_CARD,
            fg=TEXT_TITLE,
            activebackground=BG_SELECTED,
            activeforeground=TEXT_TITLE,
        )
        self.row_menu.add_command(label="打开文件", command=self._open_selected)
        self.row_menu.add_command(
            label="在资源管理器中定位", command=self._reveal_selected
        )
        self.row_menu.add_command(label="打开所在目录", command=self._open_selected_folder)
        self.row_menu.add_separator()
        self.row_menu.add_command(label="复制完整路径", command=self._copy_selected_path)

        # 列表与底栏之间 1px 细分割线
        tk.Frame(result_card, height=1, bg=BORDER_CARD).pack(fill=tk.X)

        footer = tk.Frame(result_card, bg=BG_CARD)
        footer.pack(fill=tk.X, padx=12, pady=9)

        ModernButton(
            footer, text="打开文件", command=self._open_selected, padx=10, pady=3
        ).pack(side=tk.LEFT)
        ModernButton(
            footer,
            text="在资源管理器中定位",
            command=self._reveal_selected,
            padx=10,
            pady=3,
        ).pack(side=tk.LEFT, padx=(6, 0))
        ModernButton(
            footer,
            text="打开所在目录",
            command=self._open_selected_folder,
            padx=10,
            pady=3,
        ).pack(side=tk.LEFT, padx=(6, 0))
        ModernButton(
            footer, text="复制路径", command=self._copy_selected_path, padx=10, pady=3
        ).pack(side=tk.LEFT, padx=(6, 0))

        tk.Label(
            footer,
            textvariable=self.status_var,
            font=FONT_MUTED,
            fg=TEXT_MUTED,
            bg=BG_CARD,
            anchor=tk.E,
        ).pack(side=tk.RIGHT, fill=tk.X, expand=True, padx=(14, 0))

        self.pattern_entry.focus_set()

    def _apply_initial_scope(self, initial_dir: str | None) -> None:
        cleaned = sanitize_cli_dir(initial_dir)
        if cleaned and Path(cleaned).is_dir():
            self.scope_var.set(SCOPE_CUSTOM)
            self.dir_var.set(str(Path(cleaned).resolve()))
        else:
            self.scope_var.set(SCOPE_COMMON)
            self.dir_var.set(str(Path.home()))
        self._update_dir_entry_state()

    def _on_scope_changed(self, _event: object = None) -> None:
        self._update_dir_entry_state()

    def _update_dir_entry_state(self) -> None:
        is_custom = self.scope_var.get() == SCOPE_CUSTOM
        self.dir_input.set_state(tk.NORMAL if is_custom else tk.DISABLED)

    def _choose_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.dir_var.get() or str(Path.home()))
        if chosen:
            self.scope_var.set(SCOPE_CUSTOM)
            self.dir_var.set(chosen)
            self._update_dir_entry_state()

    def _resolve_roots(self) -> list[Path]:
        scope = self.scope_var.get()
        if scope == SCOPE_COMMON:
            return get_common_user_dirs()
        if scope == SCOPE_ALL_DRIVES:
            return list_available_drives()
        if scope.startswith("磁盘 "):
            return [Path(scope.removeprefix("磁盘 "))]
        custom = sanitize_cli_dir(self.dir_var.get())
        if not custom:
            raise ValueError("请先选择或输入一个有效目录。")
        return [Path(custom)]

    def _parse_extensions(self) -> list[str]:
        raw = self.ext_var.get().replace(",", " ").replace(";", " ")
        return [tok.strip() for tok in raw.split() if tok.strip()]

    def start_search(self) -> None:
        if self._worker and self._worker.is_alive():
            self.stop_search()

        pattern = self.pattern_var.get().strip()
        extensions = self._parse_extensions()
        content_kw = self.content_var.get().strip() or None
        scope = self.scope_var.get()

        if (
            scope == SCOPE_ALL_DRIVES
            and not pattern
            and not extensions
            and not content_kw
        ):
            messagebox.showinfo(
                "提示", "全盘搜索请至少输入一个文件名关键词、扩展名或内容关键词。"
            )
            return

        try:
            roots = self._resolve_roots()
        except ValueError as exc:
            messagebox.showwarning("路径无效", str(exc))
            return

        use_index = self.mode_var.get() == SEARCH_MODE_INDEX
        if use_index:
            if not self.file_index.exists() or not self.file_index.covers_roots(roots):
                fallback = messagebox.askyesno(
                    "尚未覆盖该范围的索引",
                    "当前搜索范围尚未建立本地索引（或尚未包含该目录）。\n\n"
                    "点击「是」：本次临时使用方案A（实时多线程扫描）立即搜索；\n"
                    "点击「否」：打开「索引管理与路径」窗口，先选择存放位置并建立索引。",
                )
                if fallback:
                    use_index = False
                else:
                    self._open_index_dialog()
                    return

        self.clear_results()
        self._stop_event = threading.Event()
        self._result_queue = queue.Queue()
        self._current_scan_dir = ""
        self._search_start_time = time.monotonic()
        self._result_count = 0
        self._last_query = pattern or (content_kw or "")
        self._matched_dir_counter = Counter()
        self._active_search_meta = {
            "pattern": pattern,
            "scope": scope,
            "roots": roots,
            "extensions": extensions,
            "content_keyword": content_kw,
        }

        self.search_btn.configure(state=tk.DISABLED)
        self.stop_btn.configure(state=tk.NORMAL)
        self.status_var.set("正在从本地索引秒搜..." if use_index else "正在多线程扫描...")

        stop_event = self._stop_event
        case_sensitive = self.case_var.get()
        include_sys = self.include_sys_var.get()
        workers = self.settings.workers

        def _on_dir(current: Path) -> None:
            self._current_scan_dir = str(current)

        def _run() -> None:
            try:
                if use_index:
                    iterator = self.file_index.iter_search(
                        pattern=pattern,
                        roots=roots,
                        extensions=extensions or None,
                        content_keyword=content_kw,
                        case_sensitive=case_sensitive,
                        stop_event=stop_event,
                        max_results=MAX_DISPLAY_RESULTS,
                    )
                else:
                    iterator = iter_search_files(
                        roots,
                        pattern=pattern,
                        extensions=extensions or None,
                        content_keyword=content_kw,
                        case_sensitive=case_sensitive,
                        include_system_dirs=include_sys,
                        stop_event=stop_event,
                        on_dir=_on_dir,
                        max_results=MAX_DISPLAY_RESULTS,
                        workers=workers,
                    )
                for item in iterator:
                    self._result_queue.put(item)
                self._result_queue.put(("DONE", ""))
            except Exception as exc:
                self._result_queue.put(("ERROR", str(exc)))

        self._worker = threading.Thread(target=_run, daemon=True)
        self._worker.start()
        self.root.after(60, self._poll_results)

    def _poll_results(self) -> None:
        finished = False
        error_msg = ""
        processed = 0

        while processed < 120:
            try:
                msg = self._result_queue.get_nowait()
            except queue.Empty:
                break

            if isinstance(msg, tuple):
                kind, payload = msg
                if kind == "DONE":
                    finished = True
                    break
                if kind == "ERROR":
                    finished = True
                    error_msg = payload
                    break
            else:
                self._insert_result(msg)
                processed += 1

        elapsed = time.monotonic() - self._search_start_time
        if error_msg:
            self.search_btn.configure(state=tk.NORMAL)
            self.stop_btn.configure(state=tk.DISABLED)
            self.status_var.set(f"搜索出错：{error_msg}")
            messagebox.showerror("搜索出错", error_msg)
            return

        if finished:
            self.search_btn.configure(state=tk.NORMAL)
            self.stop_btn.configure(state=tk.DISABLED)
            self._commit_active_search_history()
            stopped = bool(self._stop_event and self._stop_event.is_set())
            prefix = "已停止" if stopped else "搜索完成"
            cap_note = (
                f"（已达显示上限 {MAX_DISPLAY_RESULTS} 条，可加关键词缩小范围）"
                if self._result_count >= MAX_DISPLAY_RESULTS
                else ""
            )
            self.status_var.set(
                f"{prefix}：共找到 {self._result_count} 个文件，耗时 {elapsed:.2f}s{cap_note}"
            )
            return

        scan_hint = self._current_scan_dir
        if len(scan_hint) > 48:
            scan_hint = "..." + scan_hint[-45:]
        self.status_var.set(
            f"正在扫描：{scan_hint} | 已找到 {self._result_count} 个 ({elapsed:.1f}s)"
        )
        self.root.after(60, self._poll_results)

    def _insert_result(self, item: SearchResult) -> None:
        match_text = (
            f"第 {item.line_number} 行: {item.matched_line}"
            if item.line_number is not None and item.matched_line is not None
            else ""
        )
        tag = "even" if self._result_count % 2 == 0 else "odd"
        iid = self.tree.insert(
            "",
            tk.END,
            values=(
                item.path.name,
                str(item.path.parent),
                format_size(item.size_bytes),
                match_text,
            ),
            tags=(tag,),
        )
        self._item_paths[iid] = item.path
        self._item_sizes[iid] = item.size_bytes
        self._matched_dir_counter[str(item.path.parent)] += 1
        self._result_count += 1

    def _reapply_zebra(self) -> None:
        for idx, iid in enumerate(self.tree.get_children("")):
            self.tree.item(iid, tags=("even" if idx % 2 == 0 else "odd",))

    def stop_search(self) -> None:
        if self._stop_event:
            self._stop_event.set()
        self.stop_btn.configure(state=tk.DISABLED)

    def clear_results(self) -> None:
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self._item_paths.clear()
        self._item_sizes.clear()
        self._result_count = 0
        self.status_var.set("结果已清空。")

    def _selected_path(self) -> Path | None:
        sel = self.tree.selection()
        if not sel:
            return None
        return self._item_paths.get(sel[0])

    def _open_selected(self) -> None:
        path = self._selected_path()
        if path is None:
            return
        try:
            open_file(path)
            self._record_file_hit_safe(path, "open_file")
        except OSError as exc:
            messagebox.showerror("打开失败", str(exc))

    def _reveal_selected(self) -> None:
        path = self._selected_path()
        if path is None:
            return
        try:
            reveal_in_explorer(path)
            self._record_file_hit_safe(path, "reveal_in_explorer")
        except OSError as exc:
            messagebox.showerror("定位失败", str(exc))

    def _open_selected_folder(self) -> None:
        path = self._selected_path()
        if path is None:
            return
        try:
            open_folder(path.parent)
            self._record_file_hit_safe(path, "open_folder")
        except OSError as exc:
            messagebox.showerror("打开目录失败", str(exc))

    def _copy_selected_path(self) -> None:
        path = self._selected_path()
        if path is None:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(str(path))
        self._record_file_hit_safe(path, "copy_path")
        self.status_var.set(f"已复制路径：{path}")

    def _refresh_keyword_history(self) -> None:
        self.pattern_entry.configure(values=self.history.recent_keywords())

    def _commit_active_search_history(self) -> None:
        meta = self._active_search_meta
        self._active_search_meta = None
        if not meta:
            return
        top_dirs = [d for d, _ in self._matched_dir_counter.most_common(5)]
        try:
            self.history.record_search(
                pattern=meta["pattern"],
                scope=meta["scope"],
                roots=meta["roots"],
                extensions=meta["extensions"],
                content_keyword=meta["content_keyword"],
                result_count=self._result_count,
                sample_dirs=top_dirs,
            )
            self._refresh_keyword_history()
        except OSError:
            pass

    def _record_file_hit_safe(self, path: Path, action: str) -> None:
        try:
            self.history.record_file_hit(
                path,
                query=self._last_query,
                action=action,
            )
        except OSError:
            pass

    def _replay_search_record(self, rec: SearchRecord) -> None:
        self.pattern_var.set(rec.pattern)
        self.ext_var.set(" ".join(rec.extensions))
        self.content_var.set(rec.content_keyword or "")
        if rec.scope in self.scope_combo["values"]:
            self.scope_var.set(rec.scope)
            if rec.scope == SCOPE_CUSTOM and rec.roots:
                self.dir_var.set(rec.roots[0])
            self._update_dir_entry_state()
        self.start_search()

    def _open_history_dialog(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("搜索历史与文件地址记录")
        dialog.geometry("880x520")
        dialog.minsize(700, 420)
        dialog.configure(bg=BG_APP)
        dialog.transient(self.root)

        wrap = tk.Frame(dialog, bg=BG_APP)
        wrap.pack(fill=tk.BOTH, expand=True, padx=14, pady=12)

        summary_card, summary_inner = create_card(wrap, padx=12, pady=9)
        summary_card.pack(fill=tk.X, pady=(0, 10))
        summary_var = tk.StringVar()
        tk.Label(
            summary_inner,
            textvariable=summary_var,
            font=FONT_MUTED,
            fg=TEXT_BODY,
            bg=BG_CARD,
            anchor=tk.W,
        ).pack(fill=tk.X)

        notebook = ttk.Notebook(wrap, style="Modern.TNotebook")
        notebook.pack(fill=tk.BOTH, expand=True)

        # --- 标签页 1：搜索关键词历史 ---
        search_tab = tk.Frame(
            notebook,
            bg=BG_CARD,
            highlightbackground=BORDER_CARD,
            highlightthickness=1,
            bd=0,
        )
        notebook.add(search_tab, text="搜索关键词历史")

        s_cols = ("time", "pattern", "ext", "scope", "count")
        s_tree = ttk.Treeview(
            search_tab, columns=s_cols, show="headings", style="Modern.Treeview"
        )
        s_tree.heading("time", text="时间", anchor=tk.W)
        s_tree.heading("pattern", text="关键词", anchor=tk.W)
        s_tree.heading("ext", text="扩展名", anchor=tk.W)
        s_tree.heading("scope", text="搜索范围", anchor=tk.W)
        s_tree.heading("count", text="命中数", anchor=tk.E)
        s_tree.column("time", width=155, anchor=tk.W)
        s_tree.column("pattern", width=210, anchor=tk.W)
        s_tree.column("ext", width=90, anchor=tk.W)
        s_tree.column("scope", width=240, anchor=tk.W)
        s_tree.column("count", width=70, anchor=tk.E)
        s_tree.tag_configure("even", background=BG_CARD)
        s_tree.tag_configure("odd", background=BG_ZEBRA)

        s_scroll = ttk.Scrollbar(
            search_tab,
            orient=tk.VERTICAL,
            command=s_tree.yview,
            style="Modern.Vertical.TScrollbar",
        )
        s_tree.configure(yscrollcommand=s_scroll.set)
        s_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        s_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        # --- 标签页 2：已访问文件地址 ---
        hit_tab = tk.Frame(
            notebook,
            bg=BG_CARD,
            highlightbackground=BORDER_CARD,
            highlightthickness=1,
            bd=0,
        )
        notebook.add(hit_tab, text="已访问文件地址")

        h_cols = ("time", "name", "drive", "dir", "query", "action")
        h_tree = ttk.Treeview(
            hit_tab, columns=h_cols, show="headings", style="Modern.Treeview"
        )
        h_tree.heading("time", text="时间", anchor=tk.W)
        h_tree.heading("name", text="文件名", anchor=tk.W)
        h_tree.heading("drive", text="盘符", anchor=tk.CENTER)
        h_tree.heading("dir", text="所在目录", anchor=tk.W)
        h_tree.heading("query", text="关联关键词", anchor=tk.W)
        h_tree.heading("action", text="操作", anchor=tk.W)
        h_tree.column("time", width=150, anchor=tk.W)
        h_tree.column("name", width=165, anchor=tk.W)
        h_tree.column("drive", width=55, anchor=tk.CENTER)
        h_tree.column("dir", width=250, anchor=tk.W)
        h_tree.column("query", width=110, anchor=tk.W)
        h_tree.column("action", width=85, anchor=tk.W)
        h_tree.tag_configure("even", background=BG_CARD)
        h_tree.tag_configure("odd", background=BG_ZEBRA)

        h_scroll = ttk.Scrollbar(
            hit_tab,
            orient=tk.VERTICAL,
            command=h_tree.yview,
            style="Modern.Vertical.TScrollbar",
        )
        h_tree.configure(yscrollcommand=h_scroll.set)
        h_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        h_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        search_records_map: dict[str, SearchRecord] = {}
        hit_paths_map: dict[str, Path] = {}

        action_labels = {
            "open_file": "打开文件",
            "reveal_in_explorer": "定位文件",
            "open_folder": "打开目录",
            "copy_path": "复制路径",
        }

        def _reload() -> None:
            for iid in s_tree.get_children():
                s_tree.delete(iid)
            for iid in h_tree.get_children():
                h_tree.delete(iid)
            search_records_map.clear()
            hit_paths_map.clear()

            for idx, rec in enumerate(self.history.recent_searches(limit=200)):
                iid = s_tree.insert(
                    "",
                    tk.END,
                    values=(
                        rec.timestamp.replace("T", " "),
                        rec.pattern
                        or (
                            f"[内容] {rec.content_keyword}"
                            if rec.content_keyword
                            else "-"
                        ),
                        " ".join(rec.extensions),
                        rec.scope,
                        rec.result_count,
                    ),
                    tags=("even" if idx % 2 == 0 else "odd",),
                )
                search_records_map[iid] = rec

            for idx, hit in enumerate(self.history.recent_file_hits(limit=200)):
                p = Path(hit.file_path)
                iid = h_tree.insert(
                    "",
                    tk.END,
                    values=(
                        hit.timestamp.replace("T", " "),
                        p.name,
                        hit.drive,
                        hit.directory,
                        hit.query,
                        action_labels.get(hit.action, hit.action),
                    ),
                    tags=("even" if idx % 2 == 0 else "odd",),
                )
                hit_paths_map[iid] = p

            st = self.history.stats()
            summary_var.set(
                f"搜索记录：{st.search_count}/{st.max_search_records} 条   ·   "
                f"文件地址：{st.file_hit_count}/{st.max_file_records} 条   ·   "
                f"自动保留：{st.retention_days} 天   ·   "
                f"磁盘占用：{format_size(st.size_bytes)} / {format_size(st.max_file_bytes)}"
            )
            self._refresh_keyword_history()

        def _on_search_double_click(_event: object = None) -> None:
            sel = s_tree.selection()
            if not sel:
                return
            rec = search_records_map.get(sel[0])
            if rec is not None:
                dialog.destroy()
                self._replay_search_record(rec)

        def _on_hit_double_click(_event: object = None) -> None:
            sel = h_tree.selection()
            if not sel:
                return
            p = hit_paths_map.get(sel[0])
            if p is None:
                return
            if not p.exists():
                messagebox.showwarning(
                    "文件不存在", f"原文件已移动或删除：\n{p}", parent=dialog
                )
                return
            reveal_in_explorer(p)

        s_tree.bind("<Double-1>", _on_search_double_click)
        h_tree.bind("<Double-1>", _on_hit_double_click)

        tk.Label(
            wrap,
            text="提示：双击搜索记录可重搜，双击文件地址可在资源管理器中定位",
            font=FONT_MUTED,
            fg=TEXT_MUTED,
            bg=BG_APP,
            anchor=tk.W,
        ).pack(fill=tk.X, pady=(8, 0))

        bar = tk.Frame(wrap, bg=BG_APP)
        bar.pack(fill=tk.X, pady=(8, 0))

        def _cleanup_now() -> None:
            removed = self.history.cleanup_expired()
            _reload()
            messagebox.showinfo(
                "清理完成",
                f"已完成过期与超限检查，本次清理 {removed} 条记录。",
                parent=dialog,
            )

        def _clear_all() -> None:
            if not messagebox.askyesno(
                "确认清空", "确定要清空全部搜索关键词与文件地址记录吗？", parent=dialog
            ):
                return
            self.history.clear_all()
            _reload()

        def _open_store_dir() -> None:
            folder = self.history.path.parent
            folder.mkdir(parents=True, exist_ok=True)
            open_folder(folder)

        ModernButton(bar, text="立即清理过期记录", command=_cleanup_now, padx=10, pady=4).pack(
            side=tk.LEFT
        )
        ModernButton(bar, text="清空全部历史", command=_clear_all, padx=10, pady=4).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        ModernButton(bar, text="打开存储目录", command=_open_store_dir, padx=10, pady=4).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        ModernButton(bar, text="关闭", command=dialog.destroy, padx=14, pady=4).pack(
            side=tk.RIGHT
        )

        _reload()
        self._fit_dialog_geometry(dialog, 900, 540)

    def _show_row_menu(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        row_id = self.tree.identify_row(event.y)
        if row_id:
            self.tree.selection_set(row_id)
            self.row_menu.tk_popup(event.x_root, event.y_root)

    def _sort_by(self, col: str) -> None:
        reverse = self._sort_reverse.get(col, False)
        items = list(self.tree.get_children(""))

        def _sort_key(iid: str) -> int | str:
            if col == "size":
                return self._item_sizes.get(iid, 0)
            return str(self.tree.set(iid, col)).lower()

        items.sort(key=_sort_key, reverse=reverse)
        for idx, iid in enumerate(items):
            self.tree.move(iid, "", idx)
        self._sort_reverse[col] = not reverse
        self._reapply_zebra()

    def _refresh_context_menu_btn(self) -> None:
        if os.name != "nt":
            self.ctx_menu_btn.configure(state=tk.DISABLED)
            return
        if is_installed():
            self.ctx_menu_btn.configure(text="移除右键菜单")
        else:
            self.ctx_menu_btn.configure(text="接入右键菜单")

    def _toggle_context_menu(self) -> None:
        try:
            if is_installed():
                uninstall_context_menu()
                messagebox.showinfo("已移除", "已从 Windows 文件资源管理器右键菜单移除。")
            else:
                if getattr(sys, "frozen", False):
                    exe_path = Path(sys.executable).resolve()
                    install_context_menu(
                        launcher_exe=exe_path,
                        icon=f"{exe_path},0",
                    )
                else:
                    install_context_menu(script_path=Path(__file__).resolve())
                messagebox.showinfo(
                    "已接入",
                    "已添加到 Windows 文件资源管理器右键菜单！\n"
                    "在文件夹、空白处或磁盘盘符上右键即可使用。\n"
                    "（Windows 11 请点击“显示更多选项”或按 Shift+右键）",
                )
        except Exception as exc:
            messagebox.showerror("操作失败", str(exc))
        finally:
            self._refresh_context_menu_btn()

    def _on_close(self) -> None:
        self.stop_search()
        if self._index_stop_event:
            self._index_stop_event.set()
        self.root.destroy()

    def _on_mode_changed(self) -> None:
        self.settings.search_mode = self.mode_var.get()
        try:
            save_app_settings(self.settings, self._settings_path)
        except OSError:
            pass
        self._refresh_index_badge()

    def _refresh_index_badge(self) -> None:
        st = self.file_index.stats()
        if st.exists:
            self.index_badge_var.set(
                f"· 已索引 {st.file_count:,} 文件 ({format_size(st.size_bytes)})"
            )
        else:
            self.index_badge_var.set("· 索引未建立（点“索引管理与路径”配置）")

    def _fit_dialog_geometry(
        self, dialog: tk.Toplevel, default_w: int, default_h: int
    ) -> None:
        """按当前 DPI 实际渲染尺寸自动撑开弹窗，防止任何按钮被裁剪或重叠。"""
        dialog.update_idletasks()
        max_w = max(600, int(dialog.winfo_screenwidth() * 0.9))
        max_h = max(420, int(dialog.winfo_screenheight() * 0.88))
        req_w = dialog.winfo_reqwidth() + 28
        req_h = dialog.winfo_reqheight() + 24
        w = min(max(default_w, req_w), max_w)
        h = min(max(default_h, req_h), max_h)
        dialog.geometry(f"{w}x{h}")
        dialog.minsize(min(req_w, max_w), min(req_h, max_h))

    def _open_index_dialog(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("本地索引管理与存放位置（方案 B）")
        dialog.configure(bg=BG_APP)
        dialog.transient(self.root)

        wrap = tk.Frame(dialog, bg=BG_APP)
        wrap.pack(fill=tk.BOTH, expand=True, padx=14, pady=12)

        # --- 存放位置卡片 ---
        path_card, path_body = create_card(wrap, "索引数据库存放位置（可自由放到任意磁盘）")
        path_card.pack(fill=tk.X, pady=(0, 10))

        path_row = tk.Frame(path_body, bg=BG_CARD)
        path_row.pack(fill=tk.X)

        db_path_var = tk.StringVar(value=str(self.file_index.db_path))
        path_input = FocusEntry(
            path_row, textvariable=db_path_var, font=FONT_PATH, state="readonly"
        )
        path_input.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

        stats_var = tk.StringVar()
        roots_var = tk.StringVar()
        progress_var = tk.StringVar(value="就绪：可随时选择存放位置并增量刷新索引。")

        def _refresh_view() -> None:
            st = self.file_index.stats()
            db_path_var.set(str(st.db_path))
            if st.exists:
                updated = st.last_updated.replace("T", " ") if st.last_updated else "未知"
                ver_tag = "V2 紧凑" if st.schema_version == "2" else "V1 旧版（建议点压缩瘦身）"
                stats_var.set(
                    f"状态：已建立 ({ver_tag})   ·   文件数：{st.file_count:,}   ·   "
                    f"目录数：{st.dir_count:,}   ·   磁盘占用：{format_size(st.size_bytes)}   ·   更新：{updated}"
                )
                roots_text = "、".join(st.indexed_roots) if st.indexed_roots else "无"
            else:
                stats_var.set("状态：尚未建立索引（当前不占任何磁盘空间）")
                roots_text = "无"
            roots_var.set(f"已索引范围：{roots_text}")
            self._refresh_index_badge()

        def _change_db_location() -> None:
            if self._index_worker and self._index_worker.is_alive():
                messagebox.showinfo(
                    "提示", "请先等待或停止当前正在进行的索引构建。", parent=dialog
                )
                return
            current = self.file_index.db_path
            chosen = filedialog.asksaveasfilename(
                parent=dialog,
                title="选择索引数据库存放位置",
                initialdir=(
                    str(current.parent) if current.parent.exists() else str(Path.home())
                ),
                initialfile=current.name or "file_index.db",
                defaultextension=".db",
                filetypes=[("SQLite 索引数据库", "*.db"), ("所有文件", "*.*")],
            )
            if not chosen:
                return
            target = Path(chosen)
            migrate = True
            if self.file_index.exists():
                migrate = messagebox.askyesno(
                    "是否迁移现有索引",
                    f"新位置：{target}\n\n"
                    "点击「是」：将现有索引迁移到新位置并删除旧文件；\n"
                    "点击「否」：清理旧索引文件，稍后在新位置重新建立。",
                    parent=dialog,
                )
            try:
                moved = self.file_index.move_to(target, migrate=migrate)
                self.settings.index_db_path = moved
                save_app_settings(self.settings, self._settings_path)
                _refresh_view()
                progress_var.set(f"索引位置已更新为：{moved}")
            except OSError as exc:
                messagebox.showerror("更改路径失败", str(exc), parent=dialog)

        def _open_db_dir() -> None:
            folder = self.file_index.db_path.parent
            folder.mkdir(parents=True, exist_ok=True)
            open_folder(folder)

        change_btn = ModernButton(
            path_row, text="更改位置...", command=_change_db_location, padx=12, pady=4
        )
        change_btn.pack(side=tk.LEFT, padx=(0, 6))
        ModernButton(path_row, text="打开目录", command=_open_db_dir, padx=12, pady=4).pack(
            side=tk.LEFT
        )

        # --- 状态信息卡片 ---
        info_card, info_body = create_card(wrap, "当前索引状态")
        info_card.pack(fill=tk.X, pady=(0, 10))
        tk.Label(
            info_body,
            textvariable=stats_var,
            font=FONT_BODY,
            fg=TEXT_BODY,
            bg=BG_CARD,
            anchor=tk.W,
            wraplength=760,
            justify=tk.LEFT,
        ).pack(fill=tk.X)
        tk.Label(
            info_body,
            textvariable=roots_var,
            font=FONT_MUTED,
            fg=TEXT_MUTED,
            bg=BG_CARD,
            anchor=tk.W,
            wraplength=760,
            justify=tk.LEFT,
        ).pack(fill=tk.X, pady=(4, 0))

        # --- 构建与维护卡片 ---
        action_card, action_body = create_card(wrap, "建立 / 刷新与空间维护")
        action_card.pack(fill=tk.BOTH, expand=True)

        full_rebuild_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            action_body,
            text="完全重建（不勾选则仅增量刷新有变动的目录，速度更快）",
            variable=full_rebuild_var,
            font=FONT_BODY,
            fg=TEXT_BODY,
            bg=BG_CARD,
            activebackground=BG_CARD,
            activeforeground=TEXT_TITLE,
            selectcolor=BG_CARD,
            cursor="hand2",
            bd=0,
            highlightthickness=0,
        ).pack(anchor=tk.W, pady=(0, 10))

        # 第一行：索引构建 / 刷新按钮组
        build_btns_frame = tk.Frame(action_body, bg=BG_CARD)
        build_btns_frame.pack(fill=tk.X)

        # 细横线分隔构建组与空间维护组，避免拥挤重叠
        tk.Frame(action_body, height=1, bg=BORDER_CARD).pack(fill=tk.X, pady=10)

        # 第二行：空间维护按钮组（压缩瘦身 + 删除索引）
        maint_btns_frame = tk.Frame(action_body, bg=BG_CARD)
        maint_btns_frame.pack(fill=tk.X)

        stop_build_btn = ModernButton(
            build_btns_frame, text="停止构建", state=tk.DISABLED, padx=12, pady=4
        )

        def _set_building_state(building: bool) -> None:
            state = tk.DISABLED if building else tk.NORMAL
            for b in action_buttons:
                b.configure(state=state)
            change_btn.configure(state=state)
            stop_build_btn.configure(state=tk.NORMAL if building else tk.DISABLED)

        def _start_index_build(roots_to_index: list[Path], label: str) -> None:
            if self._index_worker and self._index_worker.is_alive():
                return
            self._index_stop_event = threading.Event()
            stop_evt = self._index_stop_event
            full_rebuild = full_rebuild_var.get()
            include_sys = self.include_sys_var.get()
            _set_building_state(True)
            progress_var.set(f"正在为「{label}」构建索引...")

            progress_state = {"dirs": 0, "files": 0, "cur": ""}
            done_box: dict[str, Any] = {}

            def _on_prog(d_cnt: int, f_cnt: int, cur_path: Path) -> None:
                progress_state["dirs"] = d_cnt
                progress_state["files"] = f_cnt
                progress_state["cur"] = str(cur_path)

            def _run_build() -> None:
                try:
                    res = self.file_index.build_or_refresh(
                        roots_to_index,
                        include_system_dirs=include_sys,
                        full_rebuild=full_rebuild,
                        stop_event=stop_evt,
                        on_progress=_on_prog,
                    )
                    done_box["result"] = res
                except Exception as exc:
                    done_box["error"] = str(exc)

            self._index_worker = threading.Thread(target=_run_build, daemon=True)
            self._index_worker.start()

            def _poll_build() -> None:
                if not dialog.winfo_exists():
                    return
                if "error" in done_box:
                    _set_building_state(False)
                    progress_var.set(f"构建失败：{done_box['error']}")
                    messagebox.showerror("索引构建失败", done_box["error"], parent=dialog)
                    return
                if "result" in done_box:
                    res = done_box["result"]
                    _set_building_state(False)
                    _refresh_view()
                    prefix = "已取消" if res.cancelled else "索引更新完成"
                    progress_var.set(
                        f"{prefix}：共索引 {res.indexed_files:,} 个文件（刷新 {res.refreshed_dirs} 目录，"
                        f"跳过未变 {res.skipped_dirs} 目录，耗时 {res.elapsed_seconds:.2f}s）"
                    )
                    return
                cur_text = progress_state["cur"]
                if len(cur_text) > 46:
                    cur_text = "..." + cur_text[-43:]
                progress_var.set(
                    f"正在扫描：{cur_text} | 已扫 {progress_state['dirs']} 目录，新增/刷新 {progress_state['files']} 文件"
                )
                dialog.after(100, _poll_build)

            dialog.after(100, _poll_build)

        def _stop_build() -> None:
            if self._index_stop_event:
                self._index_stop_event.set()
            stop_build_btn.configure(state=tk.DISABLED)

        stop_build_btn.configure(command=_stop_build)

        def _build_current_scope() -> None:
            try:
                roots = self._resolve_roots()
            except ValueError as exc:
                messagebox.showwarning("路径无效", str(exc), parent=dialog)
                return
            _start_index_build(roots, self.scope_var.get())

        def _compact_index() -> None:
            if not self.file_index.exists():
                messagebox.showinfo("提示", "当前没有已建立的索引文件。", parent=dialog)
                return
            if self._index_worker and self._index_worker.is_alive():
                return
            _set_building_state(True)
            stop_build_btn.configure(state=tk.DISABLED)
            progress_var.set("正在执行无损结构优化与空间回收（VACUUM）...")
            done_box: dict[str, Any] = {}

            def _run_compact() -> None:
                try:
                    done_box["result"] = self.file_index.compact()
                except Exception as exc:
                    done_box["error"] = str(exc)

            self._index_worker = threading.Thread(target=_run_compact, daemon=True)
            self._index_worker.start()

            def _poll_compact() -> None:
                if not dialog.winfo_exists():
                    return
                if "error" in done_box:
                    _set_building_state(False)
                    progress_var.set(f"压缩失败：{done_box['error']}")
                    messagebox.showerror("压缩失败", done_box["error"], parent=dialog)
                    return
                if "result" in done_box:
                    res = done_box["result"]
                    _set_building_state(False)
                    _refresh_view()
                    saved = max(0, res.before_bytes - res.after_bytes)
                    pct = (saved / res.before_bytes * 100.0) if res.before_bytes > 0 else 0.0
                    mig = "（已自动升级为 V2 紧凑结构）" if res.migrated_from_v1 else ""
                    progress_var.set(
                        f"压缩瘦身完成{mig}：{format_size(res.before_bytes)} → "
                        f"{format_size(res.after_bytes)}（节省 {pct:.1f}%，耗时 {res.elapsed_seconds:.2f}s）"
                    )
                    return
                dialog.after(100, _poll_compact)

            dialog.after(100, _poll_compact)

        def _delete_index() -> None:
            if not self.file_index.exists():
                messagebox.showinfo("提示", "当前没有已建立的索引文件。", parent=dialog)
                return
            if not messagebox.askyesno(
                "确认删除索引",
                f"确定删除索引文件以释放空间吗？\n{self.file_index.db_path}",
                parent=dialog,
            ):
                return
            try:
                self.file_index.delete()
                _refresh_view()
                progress_var.set("已删除本地索引文件。")
            except OSError as exc:
                messagebox.showerror("删除失败", str(exc), parent=dialog)

        btn_common = ModernButton(
            build_btns_frame,
            text="索引常用个人目录",
            variant="primary",
            command=lambda: _start_index_build(get_common_user_dirs(), SCOPE_COMMON),
            padx=12,
            pady=5,
        )
        btn_all = ModernButton(
            build_btns_frame,
            text="索引全盘所有磁盘",
            command=lambda: _start_index_build(list_available_drives(), SCOPE_ALL_DRIVES),
            padx=12,
            pady=4,
        )
        btn_current = ModernButton(
            build_btns_frame,
            text="索引当前所选范围",
            command=_build_current_scope,
            padx=12,
            pady=4,
        )
        btn_compact = ModernButton(
            maint_btns_frame,
            text="压缩瘦身（无损升级 V2）",
            command=_compact_index,
            padx=12,
            pady=4,
        )
        btn_delete = ModernButton(
            maint_btns_frame,
            text="删除索引释放空间",
            command=_delete_index,
            padx=12,
            pady=4,
        )
        action_buttons = [btn_common, btn_all, btn_current, btn_compact, btn_delete]

        btn_common.pack(side=tk.LEFT)
        btn_all.pack(side=tk.LEFT, padx=(8, 0))
        btn_current.pack(side=tk.LEFT, padx=(8, 0))
        stop_build_btn.pack(side=tk.LEFT, padx=(8, 0))

        btn_compact.pack(side=tk.LEFT)
        btn_delete.pack(side=tk.LEFT, padx=(8, 0))
        tk.Label(
            maint_btns_frame,
            text="无损优化表结构并回收空闲页，体积通常可缩小约 75%～85%",
            font=FONT_MUTED,
            fg=TEXT_MUTED,
            bg=BG_CARD,
        ).pack(side=tk.LEFT, padx=(12, 0))

        tk.Label(
            action_body,
            textvariable=progress_var,
            font=FONT_MUTED,
            fg=PRIMARY,
            bg=BG_CARD,
            wraplength=760,
            justify=tk.LEFT,
            anchor=tk.W,
        ).pack(fill=tk.X, pady=(12, 0))

        bottom = tk.Frame(wrap, bg=BG_APP)
        bottom.pack(fill=tk.X, pady=(10, 0))
        ModernButton(bottom, text="关闭", command=dialog.destroy, padx=16, pady=4).pack(
            side=tk.RIGHT
        )

        _refresh_view()
        self._fit_dialog_geometry(dialog, 820, 520)


def main(argv: list[str] | None = None) -> int:
    set_windows_app_id()
    enable_windows_dpi_awareness()
    args = sys.argv[1:] if argv is None else argv
    initial_dir = args[0] if args else None

    root = tk.Tk()
    FileSearcherApp(root, initial_dir=initial_dir)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
