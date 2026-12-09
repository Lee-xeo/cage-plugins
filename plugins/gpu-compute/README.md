# GPU Compute

Runs Python training and test jobs on the GPUs of the computer running Cage, in the project you have open, and hands the logs and results back to Claude. Each run is shown to you for approval first. Standard library only, no dependencies.

## 工作原理

1. Claude 在 Cage 环境里改好共享项目中的代码。环境里没有你的显卡。
2. Claude 调用 `gpu_run`，Cage 弹出确认窗口，列出要运行的命令、目录和参数。你点「允许」后，插件在这台电脑上、在同一个项目目录里直接启动程序，使用本机的驱动、CUDA/ROCm/MPS 和 Python 环境。
3. 程序在后台运行，标准输出和错误输出按顺序写进同一份日志。几分钟内能跑完的测试会直接返回退出码和日志末尾；更长的训练先返回 `job_id`，Claude 再用 `gpu_job` 等待、翻看完整日志或取消。

插件通过 `${PROJECT_DIR}` 拿到当前项目在这台电脑上的真实路径，Claude 只需要给出项目内的相对路径（如 `src`、`train.py`），不需要知道宿主机上的目录结构。

## 第一次使用

1. 这台电脑需要 Python 3.8 及以上（Cage 用它启动插件），以及能用 GPU 的训练环境，例如装有 CUDA 版 PyTorch 的 conda 环境或项目虚拟环境。NVIDIA 显卡需要安装驱动，`nvidia-smi` 能正常输出即可。
2. 在 Cage 的「插件」→「插件市场」安装「本地 GPU 计算」。
3. 打开插件详情页的「设置」，在 **Python interpreter** 里填写训练用的解释器，例如：
   - Windows：`C:\Users\you\miniconda3\envs\train\python.exe`
   - macOS / Linux：`/home/you/miniconda3/envs/train/bin/python`
   - 项目内的虚拟环境：`.venv/bin/python` 或 `.venv\Scripts\python.exe`（相对项目根目录）

   留空时使用启动插件的 Python。Claude 也可以在单次调用里用 `python_path` 指定别的解释器。
4. 打开一个从这台电脑共享的项目。没有打开共享项目时插件不会启动，这是 `${PROJECT_DIR}` 的规则。
5. 对 Claude 说「先看看本机 GPU」，确认 `gpu_info` 返回的 `python.cuda_available` 为 `true`。

注意：在 Cage 环境里创建的 `.venv` 是 Linux 下的环境，宿主机是 Windows 或 macOS 时不能直接用，请在宿主机上另建训练环境。

## 示例

- 「用本机 GPU 跑一下 `tests/test_model.py`，失败的话看日志修好再跑。」
- 「用 0 号卡训练 3 个 epoch：`python train.py --epochs 3`，日志写到 `runs/train.log`，跑完告诉我最终的 loss。」
- 「刚才的训练还在跑吗？显存占用多少？」

## 工具

| 工具 | 作用 |
| --- | --- |
| `gpu_info` | 显卡型号、驱动、显存、利用率、温度（`nvidia-smi` / `rocm-smi` / macOS 系统报告），以及所用 Python 中 PyTorch 能否看到 CUDA、ROCm 或 MPS |
| `gpu_processes` | 正在占用显存的进程；由 `gpu_run` 启动的会标出 `job_id` |
| `gpu_run` | 以 `python`、`python -m pytest` 或 `uv` 启动程序，不经过 shell。可设 `cwd`、`python_path`、`cuda_visible_devices`、`env`、`log_file`、`timeout_seconds`（默认 2 小时，最长 24 小时）和 `wait_seconds`（默认 120 秒，最长 1800 秒） |
| `gpu_job` | 不带 `job_id` 时列出最近的任务；带 `job_id` 时等待任务结束（`wait_seconds`）、返回日志末尾或从 `log_offset` 起分页读取，`action: "cancel"` 结束任务及其全部子进程 |

返回的日志会去掉终端颜色码，并只保留进度条（如 tqdm）每行最后的状态；日志文件本身保持原样。

## 授权

主机插件的每次调用都会弹出确认窗口，包括查看状态和跟进日志的 `gpu_info`、`gpu_processes`、`gpu_job`。「始终允许」按插件记录，选了之后 `gpu_run` 也不再询问。希望每次运行都亲自确认时，不要选「始终允许」，并让 Claude 在 `gpu_job` 里用较长的 `wait_seconds` 等待，减少弹窗次数。

确认窗口显示的参数不能超过 4000 字节。参数很多时，把配置写进项目里的文件，再把文件名传给脚本。

## 日志位置

- 指定 `log_file`（项目内的 `.log` 或 `.txt`）时，日志实时写入该文件，Claude 在环境里也能直接读取。同名文件会被覆盖。
- 未指定时写入本机缓存目录，保留最近 100 份：
  - Windows：`%LOCALAPPDATA%\gpu-compute\logs`
  - macOS：`~/Library/Caches/gpu-compute/logs`
  - Linux：`$XDG_CACHE_HOME/gpu-compute/logs`，默认 `~/.cache/gpu-compute/logs`

## 行为与限制

- 同时最多运行 4 个任务。
- 停用或重新加载插件、切换项目、退出 Cage 时，插件会结束它启动的所有任务（含子进程），避免显卡被看不见的任务占着。需要跑很久的训练，请在这段时间里保持项目打开。
- 超过 `timeout_seconds` 的任务会被结束：macOS / Linux 先发送 SIGTERM，10 秒后对整个进程组发送 SIGKILL；Windows 使用 `taskkill /T /F`。
- 任务的 Python 输出不缓冲（`PYTHONUNBUFFERED=1`），并默认使用 UTF-8 输出。
- `cwd`、`log_file` 和相对的 `python_path` 都限定在项目目录内，`..` 和指向项目外的链接会被拒绝。

## 权限与数据流向

- `commands`：在这台电脑上启动 Python、pytest 和 `uv`，查询状态时运行只读的 `nvidia-smi`、`rocm-smi`、`system_profiler`，结束 Windows 上的任务时运行 `taskkill`。
- `files`：在项目内写日志文件；在本机缓存目录保存日志。
- `network`：插件本身不访问任何网络地址。它启动的程序可能联网，例如 `uv run` 同步依赖、训练脚本下载数据集或模型权重，这部分由你运行的程序决定。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

默认的测试不需要 GPU：任务是普通 Python 程序，macOS / Linux 下用一个替身 `nvidia-smi` 检查输出解析。

在有 GPU 的电脑上，用装了 GPU 版 PyTorch 的 Python 运行，并设置 `GPU_COMPUTE_TEST_GPU=1`，会另外跑三项实机测试：`gpu_info` 能看到 GPU、`gpu_run` 在 GPU 上完成矩阵乘法、取消带 DataLoader 子进程的任务后所有进程退出并释放显存。

```powershell
$env:GPU_COMPUTE_TEST_GPU = "1"
<装了 PyTorch 的 python.exe> -m unittest discover -s tests -v
```

## License

MIT
