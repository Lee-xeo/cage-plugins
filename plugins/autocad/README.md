# AutoCAD 插件

调用本机完整版 **AutoCAD（如 AutoCAD 2027）** 内置核心引擎直接读写与绘制原生 `.dwg` / `.dxf` 图纸，**无需辅助功能、自动化或屏幕录制权限**，不抢占桌面焦点，也不向模型暴露宿主机路径或本机系统指纹。

## 安全与防泄露设计

- **严格项目相对路径沙箱**：所有工具只接受并返还当前共享项目目录（`${PROJECT_DIR}`）内的相对路径（如 `drawings/plan.dwg`），拒绝绝对路径、`..` 目录穿越与符号链接。
- **出口脱敏保护**：面向模型的工具描述、工作流指令、执行结果和报错信息均保持平台中性，并自动过滤宿主机用户名、主机名与绝对路径，防止宿主机环境信息进入模型上下文。
- **原子写入与快照撤销**：每次写操作前自动保存快照至 `~/.autocad-bridge/history/`，写入临时文件校验成功后再原子替换，支持 `autocad_undo` 随时回滚。

## 功能与工具列表

本插件提供 10 个 MCP 工具（均带 `autocad_` 前缀）和 1 个绘图工作流指令 `autocad_drafting_guide`：

| 工具名 | 功能说明 |
| --- | --- |
| `autocad_status` | 检查 CAD 引擎可用性、当前选中的项目相对图纸路径、可撤销步数，以及图纸单位、范围、图元数量和图层列表 |
| `autocad_open` | 选择并验证项目内的 `.dwg`/`.dxf` 相对路径；支持 `create_if_missing: true` 从公制模板新建 `.dwg`，可选 `open_in_app: true` 在本机 AutoCAD 窗口打开 |
| `autocad_draw` | 单次原子事务中创建图层并批量绘制直线、多段线、矩形、圆、圆弧、点、单行/多行文字、块参照及线性/对齐标注；超过约 30 个图元请用 `spec_file` 传入项目内 JSON 文件 |
| `autocad_entities` | 按图层与类型通配符从真实 `.dwg` 回读模型空间图元（TSV 格式），支持 `to_file` 全量导出至项目内文件 |
| `autocad_modify` | 按句柄批量删除、移动、修改图层或修改 ACI 颜色 |
| `autocad_lisp` | 在核心引擎中执行纯 AutoLISP 代码（默认只读，设 `save: true` 可原子保存；超 3 KB 脚本请用 `file` 传入项目内 `.lsp` 文件） |
| `autocad_command` | 执行语言无关的原生 AutoCAD 命令（如 `_.PURGE _A * _N`、`_.CIRCLE 0,0 10`） |
| `autocad_undo` | 回滚最近一次（或指定步数）的图纸修改快照 |
| `autocad_export` | 另存为指定版本 `.dwg` 或导出 `.dxf` 到项目内相对路径 |
| `autocad_preview` | 回读图纸真实几何并生成 `1024×1024` 暗底矢量 PNG 预览图供目视检查；支持 `open_in_app: true` 在本机 AutoCAD 窗口打开该图纸 |

## 首次使用

1. 安装完整版 AutoCAD for Mac（默认 `/Applications/Autodesk/AutoCAD 2027/AutoCAD 2027.app`，可在插件设置中修改 `AUTOCAD_APP_PATH` / `AUTOCAD_BUNDLE_ID`）。
2. 在工作台中打开一个本机共享项目文件夹（未打开项目时插件不启动）。
3. 无需配置任何 macOS 系统隐私权限，安装后即可直接使用。

## 限制与注意事项

- **不支持 AutoCAD LT for Mac**：AutoCAD LT for Mac 缺少 AutoLISP 引擎，需使用完整版 AutoCAD。
- **仅支持纯 AutoLISP**：不支持 ActiveX（`vla-*` / `vlax-*`）函数。
- **桌面端同步提示**：若同一 `.dwg` 正在 AutoCAD 窗口中处于未保存打开状态，请先保存或关闭后再由插件写入；写入后可用 `autocad_preview(open_in_app=true)` 重新在桌面端打开。
