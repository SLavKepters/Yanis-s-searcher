# Yanis's Searcher

一款轻量级 Windows 本地文件搜索器，完全基于 Python 标准库开发（**零第三方依赖**），提供现代化浅色 Tkinter 桌面界面，支持实时多线程检索与本地 SQLite 索引双模式，并可一键集成到 Windows 文件资源管理器右键菜单。

## 主要功能

- **双搜索模式自由切换**
  - **方案 A（实时多线程扫描）**：基于 `os.scandir` + 多线程并发广度优先遍历，流式输出、支持随时取消。
  - **方案 B（本地 SQLite 紧凑索引）**：将文件名、目录和扩展名紧凑范式化存储，支持毫秒级检索、自定义索引库存放位置、增量/全量重建与数据库瘦身（WAL 截断 + `VACUUM`）。
- **灵活的匹配与过滤**
  - 多关键词模糊匹配（空格分隔、不限顺序）与通配符（`*`、`?`、`[]`）
  - 扩展名过滤、区分大小写、文本内容检索（自动跳过常见二进制与超大文件）
  - 支持「常用个人目录」「全盘搜索」「指定目录」三种范围
- **Windows 资源管理器双向联动**
  - 支持将「用 Yanis's Searcher 搜索此处」写入当前用户注册表（`HKCU`，**无需管理员权限**），右键文件夹、文件夹空白处或磁盘盘符即可直接定位搜索。
  - 搜索结果支持直接打开文件或定位所在文件夹。
- **搜索历史与访问记录**
  - 自动记录搜索关键词与命中的文件位置，并内置条数上限、过期清理与体积硬上限控制，防止无限膨胀。
- **原生无黑框启动器**
  - 提供 [build_launcher.py](build_launcher.py)，可调用 Windows 自带的 .NET Framework `csc.exe` 编译生成带自定义图标的轻量 `Yanis's searcher.exe` 启动器。

## 环境要求

- Windows 10 / 11
- Python 3.10+（内置 `tkinter` 与 `sqlite3`，无需安装任何第三方库）

## 快速开始

### 1. 克隆仓库

```powershell
git clone https://github.com/SLavKepters/Yanis-s-searcher.git
cd Yanis-s-searcher
```

### 2. 直接运行桌面端

```powershell
python gui_searcher.py
```

也可以指定启动时的初始搜索目录：

```powershell
python gui_searcher.py "D:\Projects"
```

### 3. （可选）生成双击启动器 `.exe`

```powershell
python build_launcher.py
```

运行后会在项目目录生成带图标的 `Yanis's searcher.exe`，双击即可无黑框启动界面。

### 4. （可选）注册 Windows 右键菜单

可以在桌面界面内一键开关，也可以通过命令行操作（仅写入当前用户 `HKCU`，无需管理员权限）：

```powershell
# 注册右键菜单
python register_context_menu.py --install

# 查看注册状态
python register_context_menu.py --status

# 卸载右键菜单
python register_context_menu.py --uninstall
```

> 提示：Windows 11 用户右键后可点击「显示更多选项」或使用 `Shift + 右键` 查看菜单项。

### 5. 命令行模式搜索

```powershell
python file_searcher.py --help
```

## 项目结构

```text
.
├── gui_searcher.py           # Tkinter 桌面端主程序
├── file_searcher.py          # 方案 A：多线程实时扫描引擎 & CLI
├── file_index.py             # 方案 B：SQLite 本地文件名索引引擎
├── search_history.py         # 搜索历史与文件访问记录存储
├── register_context_menu.py  # Windows 资源管理器右键菜单注册工具
├── build_launcher.py         # Windows 原生无黑框 EXE 启动器编译脚本
├── test_file_searcher.py     # 单元测试
├── app_icon.ico              # 应用图标
├── LICENSE                   # MIT 开源协议
└── README.md                 # 项目说明文档
```

## 运行测试

```powershell
python -m unittest test_file_searcher.py
```

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
