# GPU Compute (Isolated Offline GPU Container: CUDA + WebGL2/OpenGL)

Runs Python training, tests, and GPU-accelerated OpenGL/WebGL2 rendering jobs on this computer's GPUs inside an isolated, network-disabled Docker container bound strictly to the open project, and returns sanitized logs and results. Standard library only on the host, no third-party Python dependencies.

## 安全与隔离架构

本插件将所有显卡计算与渲染任务完全隔离在离线 Docker 容器中，防止宿主机网络、文件、环境变量、时区及进程信息泄露：

1. **虚拟化 GPU 透传（CUDA + 图形双管线）**：
   - **CUDA 计算**：通过 WSL2 GPU-PV（`/dev/dxg`）与 `--gpus all` 使用本机 NVIDIA 显卡进行 PyTorch、CUDA C++、OptiX、Blender Cycles 等高算力任务，不抢占宿主机显示。
   - **OpenGL / WebGL2 硬件加速渲染**：只读挂载 WSL2 图形运行库 `/usr/lib/wsl/lib`，配合容器内 **Mesa D3D12（`GALLIUM_DRIVER=d3d12`）** 驱动无头或虚拟显示（`Xvfb`）下的 Chromium / Playwright / Three.js / OpenGL 渲染，硬件加速直达本机显卡而非 CPU 软渲染。
2. **内核级彻底断网（`--network=none` + `--pull=never`）**：每个任务容器只有回环网卡 `lo`，并强制禁止 Docker 后台拉取远端镜像（`--pull=never`）与关闭守护进程日志落盘（`--log-driver=none`），确保无任何隐式联网行为且不占满宿主机 Docker 数据盘。
3. **最小文件系统挂载与宿主机路径护栏**：仅将目标项目目录挂载为 `/workspace`（默认跟随当前活动项目目录，也可在宿主机插件设置 **Workspace directory** / `GPU_COMPUTE_WORKSPACE` 中指定要挂载的宿主机绝对目录，留空则恢复默认；自动拒绝盘符/根目录、用户主目录、系统目录、UNC 网络路径及与插件/日志缓存/配置目录重叠的高危路径）；容器根文件系统为只读（`--read-only`），加上 `--cap-drop=ALL`、`--security-opt=no-new-privileges:true`（Linux 下并自动以当前宿主机 UID:GID 运行），宿主机用户目录、系统配置及其他应用完全不可见。Windows 下仅只读挂载 `/usr/lib/wsl/lib` 与最多 4 个 NVIDIA `nv_disp*` 驱动目录，不暴露其他系统驱动。
4. **日志防符号链接逃逸与资源配额限制**：权威日志始终写入容器不可见的宿主机私有缓存目录，且在写入前逐行完成脱敏（跨分页不拆分泄露）；写入项目内 `log_file` 时仅在启动容器前一次性以防符号链接/Windows 重解析点方式安全打开句柄，不再按路径重开或回读 `/workspace`。支持通过宿主机插件设置限制 CPU（`GPU_COMPUTE_CPUS`）、内存（`GPU_COMPUTE_MEMORY`）、`/dev/shm`（`GPU_COMPUTE_SHM_SIZE`）、最大进程数（`GPU_COMPUTE_PIDS_LIMIT`）及 PyTorch 单进程显存比例（`GPU_COMPUTE_VRAM_FRACTION`）。
5. **零宿主机指纹与风控信号脱敏**：
   - 容器内固定 `TZ=UTC`，全部时间戳为 UTC（`Z`），不泄露宿主机本地时区；
   - 零宿主机环境变量继承；
   - `gpu_info` 在断网容器内探测显卡、PyTorch 与 Mesa OpenGL 状态，不返回宿主机 OS、绝对路径、用户名或硬件 GPU UUID；
   - `gpu_processes` 仅展示本插件受管作业、容器内进程数与显存汇总数值，绝不暴露宿主机其他运行中的程序；
   - 禁止工具参数传入 `python_path` 或自定义镜像，杜绝任意宿主机程序执行。

## 有头渲染（Headed Rendering）说明

- **强依赖 `DISPLAY` 的有头程序（如 headed Chromium、PyGame、Open3D、MuJoCo）**：调用 `gpu_run` 时传入 `"virtual_display": true`，插件会自动在离线容器内启动隔离的虚拟显示器 `Xvfb`（`1280x720x24 +extension GLX +render`），结合 Mesa D3D12 实现硬件加速渲染，并可将截图（PNG）或录屏（`ffmpeg` 输出 MP4）写回 `/workspace` 供查看，全程不接触宿主机屏幕与网络。
- **人类实时鼠标/键盘交互预览（如旋转 Three.js / WebGL2 场景）**：保持计算/测试容器断网，人类直接在宿主机浏览器访问项目本地预览端口即可享受原生满帧交互，不向 Claude 开放额外权限。

## 构建离线全能镜像

本目录自带 [Dockerfile](Dockerfile)（基于 `pytorch/pytorch:2.6.0-cuda12.6-cudnn9-runtime`，预装 Mesa D3D12、`xvfb`、`ffmpeg`、`pytest` 与 `playwright` + Chromium）：

```powershell
docker build -t gpu-compute-sandbox:latest .
```

如仅需纯 CUDA 计算，也可先在本地拉取 `pytorch/pytorch:2.6.0-cuda12.6-cudnn9-runtime` 后在 **Container image**（`GPU_COMPUTE_IMAGE`）中填写该镜像名：`gpu_info`（通过标准输入流式探针执行）与纯 Python/CUDA `gpu_run` 可直接使用；但 `GPU_COMPUTE_VRAM_FRACTION` 显存比例钩子（`/opt/gpu-sandbox/sitecustomize.py`）、`pytest` 及 WebGL2/Xvfb 有头渲染（`virtual_display: true`）需使用上述 `Dockerfile` 构建的镜像。若需使用 `runner: "uv"`，请在所用镜像中预装 `uv`。因强制启用 `--pull=never`，所有镜像须提前在本地构建或导入。

## 工具

| 工具 | 作用 |
| --- | --- |
| `gpu_info` | 在断网容器内查询显卡型号、驱动、显存、利用率、温度、资源配额、PyTorch CUDA 及 OpenGL/WebGL2 加速状态 |
| `gpu_processes` | 列出当前由 `gpu_run` 启动的受管作业、容器内进程数与显存汇总（不暴露宿主机其他进程） |
| `gpu_run` | 在 `--network=none` 隔离 GPU 容器内运行 `python`、`python -m pytest` 或 `uv --offline`；可选 `virtual_display: true` 启用虚拟 X11 显示器 |
| `gpu_job` | 查看任务状态、分页读取日志，或通过 `action: "cancel"` 强制销毁容器及其全部子进程 |

## 权限与数据流向

- `commands`：在宿主机调用 `docker` 启动、查询和销毁隔离容器。
- `files`：仅将共享项目目录挂载进容器 `/workspace`，以及在本机缓存目录保存任务日志。
- 不声明 `network` 权限：插件自身与所启动的容器均完全离线（`--network=none`）。
- 单任务日志默认上限 **100 MiB**（可通过宿主机 `GPU_COMPUTE_MAX_LOG_BYTES` 调整），超限时在日志末尾标记截断并继续排空输出，避免打满磁盘或阻塞任务。
- Windows 注意：若宿主机 `python3` 指向 Microsoft Store 占位别名，请确保系统中安装了 Python 3.8+ 并在「应用执行别名」中关闭 `python3.exe` 占位开关（或依赖 Cage 的 `python` 解析）。

## 测试

```powershell
# 单元测试
python -m unittest discover -s tests -v

# 实机 RTX GPU + WebGL2 + 安全隔离验证
$env:GPU_COMPUTE_TEST_GPU = "1"
python -m unittest discover -s tests -v
Remove-Item Env:GPU_COMPUTE_TEST_GPU
```

## License

MIT
