# AutoCAD 插件

调用本机 **AutoCAD（macOS 与 Windows，如 AutoCAD 2024–2027 及 Windows AutoCAD LT 2024+）** 内置核心控制台引擎（`AcCoreConsole` / `accoreconsole.exe`）直接读写与绘制原生 `.dwg` / `.dxf` 图纸，**无需辅助功能、自动化或屏幕录制权限**，不抢占桌面焦点，零第三方 Python 依赖，并对模型返回内容进行宿主机路径、用户名、主机名与系统指纹脱敏。

## 平台支持与 Windows 专项优化

- **macOS**：自动扫描 `/Applications/Autodesk/AutoCAD *.app`（优先最新版本完整版 AutoCAD），读取 `Info.plist` Bundle ID 与公制模板 `acadiso.dwt`，预览优先使用系统 `qlmanage`。
- **Windows**：
  - 自动按优先级探测 Windows 注册表（`HKLM`/`HKCU\SOFTWARE\Autodesk\AutoCAD` 与 `App Paths`）、`Program Files\Autodesk` 及 `PATH` 中的 `accoreconsole.exe`（优先完整版 AutoCAD，同时兼容自带 `accoreconsole.exe` 与 AutoLISP 的 AutoCAD LT 2024+）。
  - 自动探测 `UserDataCache\Template\acadiso.dwt` 与 `%LOCALAPPDATA%\Autodesk\...\Template\acadiso.dwt`；若模板缺失则通过核心引擎直接初始化公制空白图。
  - 自动处理 Windows `accoreconsole.exe` 的 **UTF-16LE（含/无 BOM）/ UTF-8 / GB18030** 输出解码、`CREATE_NO_WINDOW` 静默无黑框执行、含空格路径双引号 `.scr` 封装与 BOM-free 脚本写入。
  - 自动检测 `.dwl` / `.dwl2` 锁文件状态（`status`/`open` 返回 `locked_by_app`），并在原子替换遇到文件占用时自动短暂重试并给出清晰提示。
  - 零依赖矢量预览链：优先调用本机 CLI SVG 工具（`resvg`/`rsvg-convert`/`inkscape`/`magick`）或系统预装 Microsoft Edge / Chrome Headless 渲染完整 SVG（含微软雅黑等中文字体），若均不可用则自动降级至内置纯 Python 标准库 PNG 光栅化器。

## 单工具统一入口（`autocad`）

全部功能收敛为 **1 个统一工具 `autocad`**（通过 `action` 参数路由）+ 1 个绘图工作流指令 `autocad_drafting_guide`：

| `action` | 功能说明 |
| --- | --- |
| `setup` | 自动探测并初始化本机 AutoCAD 路径、默认 DWG 保存格式与公制模板（首次调用任意动作时也会自动执行） |
| `status` | 检查 CAD 引擎可用性、配置来源、当前项目相对图纸清单（`project_drawings`）、选中图纸、锁状态（`locked_by_app`）、可撤销步数及图纸元数据 |
| `open` | 选择项目内 `.dwg`/`.dxf`（`path`）；支持 `create_if_missing: true` 从公制模板新建 `.dwg`，可选 `open_in_app: true` 在本机 AutoCAD 窗口打开 |
| `draw` | 单次原子事务创建/更新图层（颜色、线型、线宽 `lineweight`、打印开关 `plot`）并批量绘制直线、多段线、矩形、正多边形、圆、圆弧、椭圆、样条曲线、图案/纯色填充（`hatch`）、实心面（`solid`）、点、单行/多行文字（支持对齐/旋转）、块参照与线性/对齐/半径/直径/角度标注（超 30 个图元用 `spec_file`） |
| `entities` | 按图层与类型通配符回读模型空间图元（TSV），支持 `to_file` 先写临时文件再原子落盘至项目内文件（禁止覆盖当前源图或目录） |
| `modify` | 按句柄批量删除、移动、复制（`copy`）、旋转（`rotate`）、缩放（`scale`）、镜像（`mirror`）、修改图层或修改 ACI 颜色（1–256） |
| `lisp` | 在隔离的 `user.lsp` 中执行纯 AutoLISP 代码（默认只读，设 `save: true` 原子保存；超 3 KB 脚本用 `file`） |
| `command` | 执行语言无关的原生 AutoCAD 命令（如 `_.PURGE`、`_.AUDIT`、`_.FILLET`、`_.OFFSET`、`_.TRIM`、3D 建模等；拒绝 `SHELL`/`SH`/`STARTAPP`） |
| `undo` | 按写前快照回滚最近 N 步修改 |
| `export` | 另存为指定版本 `.dwg` 或导出 `.dxf` 到项目内相对路径（严格校验扩展名与格式一致，禁止覆盖源图） |
| `preview` | 回读真实几何（含完整 256 色 ACI + TrueColor、直线、多段线/旧式 2D POLYLINE、圆/圆弧、椭圆、有理 NURBS 样条、填充 E1–E4 边界、实心面、MTEXT 清洗文字、全套标注含半径/直径/角度与块内标注、块展开）生成暗底矢量 PNG 预览图（默认 `max_size=1600`，可设 `200..4096`），支持 `out_png`（禁止覆盖源图）与 `open_in_app: true` |

## 首次自动配置与设置覆盖

- **开箱自动探测**：首次使用插件时自动定位本机 AutoCAD 核心引擎与公制模板并默认采用 `2018` DWG 格式，结果持久化在本机 `~/.autocad-bridge/config.json` 中（仅本机使用，不向模型暴露）。
- **设置项覆盖与热重启**：可在插件详情页的 **设置** 中手动指定 `AutoCAD application path`（`AUTOCAD_APP_PATH`，支持 `.app`、Windows 安装目录或 `accoreconsole.exe` 路径）、macOS `AutoCAD bundle identifier`（`AUTOCAD_BUNDLE_ID`）和 `Default DWG save format`（`AUTOCAD_DWG_FORMAT`）。保存后会自动重启插件使其立即生效。

## 授权与安全边界说明

- **逐次弹窗或始终允许**：作为主机插件（`kind: "host"`），每次调用 `autocad` 前都会弹窗询问（拒绝 / 允许一次 / 始终允许），可随时在插件详情页「授权与权限」中切换或撤销。
- **结构化动作的项目相对路径约束**：`open`、`draw`、`entities`、`modify`、`export`、`preview`、`undo` 等结构化文件操作仅接受并返回当前项目目录（`${PROJECT_DIR}`）内的相对路径，拒绝绝对路径、`..` 穿越、符号链接/Windows 重解析点、Windows 保留设备名及破坏性覆盖当前源图。
- **原始 `lisp` / `command` 的本机执行边界**：`lisp` 与 `command` 会在本机 AutoCAD 核心引擎中执行 AutoLISP 表达式与原生 CAD 命令（虽已在隔离 `user.lsp` 加载并拦截 `SHELL`/`SH`/`STARTAPP`，但 AutoLISP 语言本身仍具备本机 CAD 引擎级文件/命令能力）。请仅在信任并核对具体脚本或命令后再批准对应调用。
- **零联网 + 出口脱敏**：插件本身完全不联网；所有返回给模型的文本与报错均自动过滤宿主机路径、用户名、主机名与系统指纹。

## 限制

- **不支持 macOS AutoCAD LT**（缺少 AutoLISP 引擎）；Windows 需完整版 AutoCAD 或支持 AutoLISP 与 `accoreconsole.exe` 的 AutoCAD LT 2024+。
- **仅支持纯 AutoLISP**（核心控制台不支持 `vla-*` / `vlax-*` ActiveX/COM 函数）。
- 若同一 `.dwg` 正在 AutoCAD 桌面窗口中打开（存在 `.dwl`/`.dwl2` 锁），请先保存并关闭后再执行写入操作。
