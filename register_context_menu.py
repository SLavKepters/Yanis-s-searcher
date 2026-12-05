"""将文件搜索器注册到 Windows 文件资源管理器右键菜单（写入 HKCU，无需管理员权限）。"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

try:
    import winreg
except ImportError:  # 非 Windows 环境兼容
    winreg = None  # type: ignore[assignment]

MENU_KEY_NAME = "QuickFileSearcher"
DEFAULT_MENU_LABEL = "用 Yanis's Searcher 搜索此处"
DEFAULT_ICON = "shell32.dll,-23"
LAUNCHER_EXE_NAME = "Yanis's searcher.exe"

# 右键文件夹、文件夹空白处、磁盘盘符三个位置
TARGET_SHELL_ROOTS = (
    r"Software\Classes\Directory\shell",
    r"Software\Classes\Directory\Background\shell",
    r"Software\Classes\Drive\shell",
)


def is_frozen_app() -> bool:
    """判断当前是否运行在 PyInstaller/Nuitka 打包后的独立可执行文件中。"""
    return bool(getattr(sys, "frozen", False))


def resolve_pythonw(executable: str | Path | None = None) -> Path:
    """优先定位与当前 Python 同目录的 pythonw.exe，避免启动 GUI 时弹出黑框。"""
    exe_path = Path(executable or sys.executable).resolve()
    if exe_path.name.lower() == "pythonw.exe":
        return exe_path
    candidate = exe_path.with_name("pythonw.exe")
    return candidate if candidate.exists() else exe_path


def build_command(
    script_path: Path | None,
    arg_placeholder: str,
    python_exe: Path | None = None,
    launcher_exe: Path | None = None,
) -> str:
    """构造写入注册表的命令行字符串（打包模式或存在同目录 EXE 启动器时优先直接调用 EXE）。"""
    if launcher_exe is not None:
        return f'"{Path(launcher_exe).resolve()}" "{arg_placeholder}"'

    if python_exe is None and script_path is None and is_frozen_app():
        return f'"{Path(sys.executable).resolve()}" "{arg_placeholder}"'

    resolved_script = (
        Path(script_path).resolve()
        if script_path is not None
        else (Path(__file__).resolve().parent / "gui_searcher.py")
    )
    if python_exe is None:
        candidate_exe = resolved_script.parent / LAUNCHER_EXE_NAME
        if candidate_exe.is_file():
            return f'"{candidate_exe}" "{arg_placeholder}"'

    exe = resolve_pythonw(python_exe)
    return f'"{exe}" "{resolved_script}" "{arg_placeholder}"'


def build_menu_entries(
    script_path: Path | None = None,
    python_exe: Path | None = None,
    launcher_exe: Path | None = None,
) -> list[tuple[str, str]]:
    """返回 (注册表子键路径, 启动命令) 列表。"""
    resolved_launcher = launcher_exe
    if (
        resolved_launcher is None
        and script_path is None
        and python_exe is None
        and is_frozen_app()
    ):
        resolved_launcher = Path(sys.executable).resolve()

    gui_script: Path | None
    if resolved_launcher is not None:
        gui_script = None
    elif script_path is not None:
        gui_script = Path(script_path).resolve()
    else:
        gui_script = Path(__file__).resolve().parent / "gui_searcher.py"

    entries: list[tuple[str, str]] = []
    for root in TARGET_SHELL_ROOTS:
        placeholder = "%V" if "Background" in root else "%1"
        key_path = f"{root}\\{MENU_KEY_NAME}"
        cmd = build_command(
            gui_script,
            placeholder,
            python_exe=python_exe,
            launcher_exe=resolved_launcher,
        )
        entries.append((key_path, cmd))
    return entries


def _require_windows() -> None:
    if winreg is None:
        raise RuntimeError("右键菜单注册功能仅支持 Windows 系统。")


def install_context_menu(
    *,
    label: str = DEFAULT_MENU_LABEL,
    script_path: Path | None = None,
    python_exe: Path | None = None,
    launcher_exe: Path | None = None,
    icon: str = DEFAULT_ICON,
) -> list[str]:
    """向 HKCU 写入右键菜单项，返回写入的键路径列表。"""
    _require_windows()
    entries = build_menu_entries(
        script_path=script_path,
        python_exe=python_exe,
        launcher_exe=launcher_exe,
    )
    written: list[str] = []

    for key_path, command in entries:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, label)
            if icon:
                winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, icon)
        cmd_key_path = f"{key_path}\\command"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, cmd_key_path) as cmd_key:
            winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, command)
        written.append(key_path)

    return written


def _delete_key_if_exists(subkey: str) -> bool:
    assert winreg is not None
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
        return True
    except FileNotFoundError:
        return False


def uninstall_context_menu() -> list[str]:
    """从 HKCU 移除右键菜单项，返回实际移除的键路径列表。"""
    _require_windows()
    removed: list[str] = []
    for root in TARGET_SHELL_ROOTS:
        key_path = f"{root}\\{MENU_KEY_NAME}"
        _delete_key_if_exists(f"{key_path}\\command")
        if _delete_key_if_exists(key_path):
            removed.append(key_path)
    return removed


def get_install_status() -> dict[str, bool]:
    """查询各位置右键菜单的注册状态。"""
    _require_windows()
    status: dict[str, bool] = {}
    for root in TARGET_SHELL_ROOTS:
        key_path = f"{root}\\{MENU_KEY_NAME}"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{key_path}\\command"):
                status[key_path] = True
        except FileNotFoundError:
            status[key_path] = False
    return status


def is_installed() -> bool:
    """只要所有目标位置均已注册则返回 True。"""
    try:
        status = get_install_status()
    except RuntimeError:
        return False
    return bool(status) and all(status.values())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="register_context_menu",
        description="将文件搜索器接入或移出 Windows 文件资源管理器右键菜单。",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--install", action="store_true", help="添加右键菜单（当前用户，无需管理员权限）")
    group.add_argument("--uninstall", action="store_true", help="移除右键菜单")
    group.add_argument("--status", action="store_true", help="查看当前注册状态")
    parser.add_argument("--label", default=DEFAULT_MENU_LABEL, help="自定义右键菜单显示名称")
    args = parser.parse_args(argv)

    try:
        if args.install:
            written = install_context_menu(label=args.label)
            print("已成功注册到 Windows 文件资源管理器右键菜单：")
            for k in written:
                print(f"  - HKCU\\{k}")
            print("提示：Windows 11 用户请在右键后点击“显示更多选项”或使用 Shift+右键 查看。")
        elif args.uninstall:
            removed = uninstall_context_menu()
            if removed:
                print("已移除以下右键菜单项：")
                for k in removed:
                    print(f"  - HKCU\\{k}")
            else:
                print("当前未检测到已注册的右键菜单项。")
        elif args.status:
            status = get_install_status()
            for k, ok in status.items():
                mark = "已注册" if ok else "未注册"
                print(f"  [{mark}] HKCU\\{k}")
    except (RuntimeError, OSError) as exc:
        print(f"操作失败: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
