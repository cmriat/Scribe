# Scribe

**机器人操作数据集的可视化与标注工具。** 打开一个 Lance / LeRobot v2.1 数据集，逐帧对照多路相机、关节曲线和 3D 机械臂，并直接在时间轴上做标注。

![Scribe 界面](assets/CHANGELOG/image.png)

- **看**：多相机同步播放、关节时序曲线、SBS1 双臂 3D 联动；每一行机械臂数据严格对应原始相机帧，不降采样、不跳帧。
- **标**：Episode 取舍（Keep / Delete）、阶段分段（Segment）、帧级事件（Frame Event），全部写入 sidecar，不改原始数据。
- **读**：本地目录，或直接从 BOS / S3 对象存储在线浏览，无需整份下载。

当前版本 v0.4.0，变更记录见 [CHANGELOG.md](CHANGELOG.md)，设计细节见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 安装

依赖由 [pixi](https://pixi.sh) 管理：

```bash
pixi install                      # 安装依赖
pixi run vendor                   # 下载前端依赖（只需一次）
pixi run build-pylance-wheel      # 安装带 blob 支持的 pylance（Lance 数据集必需）
```

## 启动

### 本地数据集

```bash
DATASET_ROOT=/path/to/dataset bash scripts/run.sh     # http://localhost:9006
```

`DATASET_ROOT` 可以是 LeRobot v2.1 目录、单个 `.lance`，或包含 `episode_*.lance` 的目录，后端自动识别。

### BOS / S3 在线浏览

```bash
# 一次性：把 AK/SK 写入本地凭据文件（已 gitignore，不会被提交）
mkdir -p .secrets && chmod 700 .secrets
cat > .secrets/bos_credentials.env <<'EOF'
export AWS_ACCESS_KEY_ID=<your-ak>
export AWS_SECRET_ACCESS_KEY=<your-sk>
export AWS_ENDPOINT_URL=https://<endpoint>
export AWS_DEFAULT_REGION=<region>
export BOS_PREFIX=bos://<bucket>/<path>/
EOF
chmod 600 .secrets/bos_credentials.env

# 之后每次启动
pixi run serve                                        # http://localhost:9016
```

首页列出 `BOS_PREFIX` 下的所有 Lance 数据集，点击即打开。临时浏览别的前缀：`BOS_PREFIX=bos://<bucket>/<path>/ pixi run serve`（优先于凭据文件里的值）。仓库里不写真实桶名和 endpoint。

> 标注在打开时从 BOS 拉到本地，编辑落本地，再自动回写。目前是**单用户**设计：多人同时标注同一数据集会互相覆盖。

## 常用开关

以环境变量传入，两个启动脚本通用。

| 变量 | 脚本默认 | 说明 |
|------|----------|------|
| `PORT` / `HOST` | `9006`（本地）/ `9016`（BOS），`0.0.0.0` | 监听地址 |
| `ARM3D` | `false` | 显示 3D 机械臂面板 |
| `SCRIBE_VIDEO_MODE` | `stream` | `stream` 按 GOP 分段按需下发，打开即播；`mp4` 为旧方式，先生成整集 MP4 |
| `LANCE_VIDEO_POLICY` | `reencode` | `reencode` 转码后体积小 7–20 倍；`copy` 不转码、最快 |
| `SCRIBE_SEGMENT_CACHE_GB` | `20` | `stream` + `reencode` 的分段磁盘缓存上限，超出自动删最久未用的 |
| `LANCE_PRELOAD_NEXT` | `true` | 仅 `mp4`：后台预加载下一个 episode |
| `LANCE_PREENCODE_ALL` | `true`（本地）/ `false`（BOS） | 仅 `mp4`：启动后后台生成全部 episode 视频 |
| `LANCE_VIDEO_WORKERS` | `3` | 仅 `mp4`：视频生成并发数（对应三路相机） |
| `SCRIBE_DATASET_LRU` | `3` | BOS 模式下同时常驻内存的数据集数 |
| `AUTOSAVE_INTERVAL_S` | `60` | BOS 模式下标注自动回写间隔（秒） |

## 快捷键

| 按键 | 功能 |
|------|------|
| `Space` | 播放 / 暂停 |
| `←` / `→` | 前 / 后一帧 |
| `↑` / `↓` | 上 / 下一个 episode |

## 标注与导出

标注保存在 `<dataset_root>/annotations/`，任务模板（阶段顺序、颜色、事件类型）在 [`scribe/configs/default_task.yaml`](scribe/configs/default_task.yaml) 中定义，可按数据集覆盖。

把分段标注导出为训练工件（clip manifest、逐帧 progress、stage 先验）：

```bash
DATASET_ROOT=/path/to/dataset pixi run export
```

## 仓库结构

```
scribe/      主程序包（Flask 后端 + Alpine.js 前端）
scripts/     启动与安装脚本
tools/       数据转换：训练 Lance → LeRobot v2.1
pipeline/    空间信息（深度 / 三维重建）实验脚本与方案
robot_assets/ SBS1 双臂 URDF 与网格
```

## 开发

```bash
pixi run check        # lint + 格式 + 语法
pixi run lint-fix     # 自动修复
pixi run format       # 格式化
```

## License

可视化部分基于 [lerobot v0.3.3](https://github.com/huggingface/lerobot) 提取改造，原始代码遵循 Apache License 2.0。
