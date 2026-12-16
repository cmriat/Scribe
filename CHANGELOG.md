# Changelog

本文件遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 格式。

## [0.4.0] - 2026-12-14

### Changed

- **视频改为按 GOP 分段按需下发**（`SCRIBE_VIDEO_MODE=stream`，默认）：每个 GOP 作为一个 fMP4 分段，浏览器经 Media Source Extensions 按播放位置拉取，不再等整集 MP4 生成。约 3 分钟的 episode（20 核配额，`reencode`）冷打开 30 s → 约 2.2 s（本地与 BOS 相近；分段已缓存时 1.5 s），任意 seek 0.2–0.8 s。帧映射不变，时间戳直接由帧号计算；浏览器画面与源 GOP 的逐帧像素比对通过。旧方式保留为 `SCRIBE_VIDEO_MODE=mp4`。
- `reencode` 的分段缓存有容量上限（`SCRIBE_SEGMENT_CACHE_GB`，默认 20），超出自动删最久未用的；`copy` 不落盘。旧的 `lance_runtime/videos/` 整集缓存在 `stream` 模式下不再使用，可手动删除。

### Performance

- 曲线首屏绘制 3.6 s → 0.15 s，切换 episode 6.9 s → 1.2 s：Dygraph 实例不再进入 Alpine 响应式代理；颜色与线型在构造时传入，不再画两遍。

### Security

- 仓库里不再出现真实 BOS 桶路径、endpoint 和区域：`run_bos.sh` 从本地 `.secrets/bos_credentials.env`（或 shell）读取 `BOS_PREFIX`、`AWS_ENDPOINT_URL`、`AWS_DEFAULT_REGION`，缺任何一项直接报错。**升级后需在凭据文件里补这三行**（格式见 README）。

### Added

- `tests/` 与 `pixi run test`（并入 `pixi run check`）：fMP4 封装、行→帧映射、分段缓存的单元测试。
- BOS 首页按采集日（数据集名的 YYYYMMDD）分组，每天可单独折叠，另有全部展开 / 全部折叠；折叠状态和"最新在前 / 最早在前"（默认最新在前）都记在浏览器里。Open 在新标签页打开。
- BOS 首页在 Open 右侧显示每个 merged 数据集的实际时长与集数（各集首末时间戳之差之和），后台读取，不拖慢首页。

## [0.3.2] - 2026-11-26

### Performance

实测见 ARCHITECTURE.md §3。BOS 上的长 episode 首次打开从 ~49 s 降到 ~6 s；本地短 episode 从 ~5 s 降到 ~1.3 s。

- GOP blob 有上限地并行预读后按序写入 ffmpeg（BOS 读取 100 MB/s → 1.5 GB/s），仍保持流式、不整集进内存。
- `reencode` 按 GOP 切段并行编码后无损拼接，preset 由 `fast` 改为 `veryfast`（同 CRF，PSNR 差 0.4 dB，体积不变）；全帧比对确认与源逐帧对齐。
- 帧数校验由 `ffprobe -count_frames`（整片解码，10–17 s）改为 `-count_packets`（0.1 s），结果一致。
- 打开数据集 2.5 s → 0.3–0.5 s：分辨率读 schema 元数据，不再下载 GOP 探测；首尾行一次 `take`；BOS 根目录直接尝试打开，不再用 fsspec 探测 `_versions`。
- episode 页面与 JSON 响应 gzip 压缩（18 MB → 5 MB，耗时 ~160 ms）。

已有视频缓存继续有效，无需清理。

## [0.3.1] - 2026-11-26

### Fixed

- **BOS 打开数据集"卡死"**：`scripts/run_bos.sh` 把 BOS endpoint 域名加入 `NO_PROXY`，BOS 请求不再经过 `http(s)_proxy`。实测同一数据集读 GOP blob 从 0.15 MB/s 提升到 46 MB/s，单请求延迟从 1.3–2.2s 降到 0.035s。
- **深链接失效**：landing 模式下直接访问 `/bos/<name>/episode_N`（书签 / 重启后）会按需发现并注册数据集，找不到返回 404，不再落到 HuggingFace Hub 查询。

### Removed

- **HuggingFace Hub 模式**：去掉 `--load-from-hf-hub`、匿名浏览首页和所有对 huggingface.co 的请求。数据来源只剩本地（`--root`）与 BOS（`--bos-prefix`），二者必选其一；未知数据集统一返回 404。

### Changed

- `routes.py` 的数据集解析收敛为 `_resolve_dataset()`，各 API 路由不再重复错误处理样板。
- 文档重组：README 精简，设计内容集中到新增的 `ARCHITECTURE.md`，`CLAUDE.md` 只保留工作手册。
- BOS 凭据改为只保存在本地 `.secrets/bos_credentials.env`（gitignored、`chmod 600`），`run_bos.sh` 启动时自动加载；脚本内不再出现 AK/SK。
- `pixi run serve` 指向 `scripts/run_bos.sh`。
- `.gitignore` 忽略 `pipeline/` 下的外部模型仓库与权重，仅放行顶层 `.py` 脚本。

## [0.3.0] - 2026-06-14

### Summary

v0.3.0 新增**直接从 BOS / S3 在线浏览 Lance 数据集**的能力。启动时给一个对象存储前缀（`--bos-prefix bos://.../`），Scribe 会列出该前缀下所有 Lance 数据集形成一个登录页（landing page）；点击任意数据集即按需打开，机械臂列和相机 GOP blob 通过 Lance 的 object_store 直接从 BOS 流式读取，无需先把整份数据集下载到本地。标注 sidecar 在打开时从 BOS 拉到本地缓存，编辑落本地文件，再由后台线程 / Save / 驱逐 / 退出时自动回写 BOS。

> 数据直读原理：BOS 与 S3 协议兼容，代码在边界把 `bos://` 改写成 `s3://`，真实 endpoint 由 `AWS_ENDPOINT_URL` 指定；凭据走标准 `AWS_*` 环境变量。只有 materialize 出来的 MP4 会缓存到本地 runtime 目录。
>
> 本版本为**单用户 MVP**：未实现多用户并发冲突检测，多人同时标注同一数据集会互相覆盖。

### Added

- 新增 `--bos-prefix bos://.../`（或 `s3://`）CLI 入口，进入 landing 模式；与 `--root` / `--repo-id` / `--load-from-hf-hub` 互斥。
- 新增 `scribe/bos_discovery.py`：列举 BOS 前缀下的 Lance 数据集，识别两种形态——`merged`（单个 `<name>.lance`）与 `raw_episodes`（含 `episode_*.lance` 的目录），带 60s 进程内缓存。
- 新增 `scribe/dataset_registry.py`：进程级数据集注册表，LRU 懒加载远程 `LanceDataset`，slug 冲突自动消歧，驱逐时 flush 标注。
- 新增 `scribe/bos_sync.py`：标注 sidecar 的 pull / push 桥接层 + `AutoSaver` 后台周期回写线程。
- 新增 `scribe/templates/landing.html`：数据集选择登录页。
- 新增 `scripts/run_bos.sh`：BOS landing 模式启动脚本（凭据走环境变量，不硬编码）。
- `LanceDataset` / episode 发现支持 `bos://` / `s3://` URI 直读（scheme 改写 + Lance object_store）。
- 新增 landing / 同步相关路由：
  - `GET /`（landing 模式下渲染数据集列表）
  - `POST /api/bos/refresh`（清缓存、刷新列表）
  - `POST /<ns>/<name>/api/sync-now`（立即回写该数据集标注到 BOS）
  - `GET /<ns>/<name>/api/sync-status`（查询同步状态）
- 新增配置项：
  - `--autosave-interval-s`（默认 60）：标注后台回写 BOS 的间隔。
  - `SCRIBE_DATASET_LRU`（默认 3）：同时常驻内存的远程数据集数量上限。
  - `AWS_*` / `AWS_ENDPOINT_URL`：BOS 访问凭据与 endpoint。
- 新增依赖 `s3fs==2025.3.0`：供 `fsspec.ls` / `fsspec.exists`（BOS 发现与标注同步）使用。

### Changed

- 数据集不再只能在进程启动时固定加载一个；landing 模式下由 `DatasetRegistry` 在用户点击时按需构造。
- 远程数据集的标注上下文指向本地 sync 缓存槽（`<output_dir>/bos_annotation_cache/<ns>__<name>/annotations/`），标注 CRUD 仍是纯 `pathlib` 本地写。

### Known Limitations

- 单用户 MVP：`_check_remote_changed_since` 为 stub（恒返回 False，直接覆盖），无多用户冲突检测。
- 远程模式下首次打开 episode 仍需等待三路视频从 BOS 拉取并 materialize 完成。
- Lance 数据集上的标注链路（curation / segment / frame event / export）整体仍待专项验证（沿用 v0.2.0 边界）。

## [0.2.0] - 2026-04-27

### Summary

v0.2.0 主要完成 Scribe 对本地 Lance 数据集的可视化适配，让单个 `.lance` episode 或包含 `episode_*.lance` 的目录可以直接进入原有的多相机视频、时序曲线、表格和 3D 机械臂联动界面。本版本重点保证“原始数据可视化”：机械臂行数据不降采样，相机画面尽量保持 Lance 中的 H264 GOP 原始内容，仅做浏览器可播放的 MP4 materialize。

> 说明：本版本尚未完成 Lance 数据集上的标注流程测试与专项适配。Episode curation、segment annotation、frame event 等标注能力仍以既有 LeRobot 本地数据集为主；Lance 标注验证和必要修正放到下一个版本。

### Added

- 新增 `LanceDataset` 后端适配层，用于在 Scribe 中 duck-type 兼容 LeRobotDataset 的关键字段和方法。
- 支持 `--root` / `DATASET_ROOT` 指向单个 `.lance` 目录，或指向包含多个 `episode_*.lance` 的目录。
- 支持从 Lance schema/metadata 发现 episode、相机列、关节名、任务文本和基础时序信息。
- 支持将 Lance 中的 H264 Annex B GOP blob 按需 materialize 为浏览器可播放的 MP4。
- 支持 `left` / `mid` / `right` 三路相机画面在原有 Scribe 前端中同步播放。
- 支持由 `*_gop_index` 和 `*_frame_index_in_gop` 计算每一行 robot state 对应的 MP4 内部帧号。
- 新增 `get_episode_video_seek_info()` 返回 Lance 专用 seek 映射，供前端按真实视频帧同步曲线、表格和 3D 机械臂。
- 新增 Lance runtime 视频缓存目录，缓存路径包含 `VIDEO_CACHE_VERSION`，避免不同 materialize 策略混用旧 MP4。
- 新增 Lance 启动和预加载配置：
  - `LANCE_PREENCODE_ALL=false`：默认不在启动时全量生成所有视频。
  - `LANCE_PRELOAD_NEXT=true`：打开当前 episode 后后台预加载下一集。
  - `LANCE_VIDEO_WORKERS=3`：默认三路相机并行 materialize。
- 新增 `pixi run build-pylance` 和 `pixi run build-pylance-wheel`，用于安装带 Lance blob 支持的 pylance 环境。

### Changed

- Lance 视频 materialize 从“一次性拼接完整 H264 bytes 后交给 ffmpeg”改为“逐 GOP blob 流式写入 ffmpeg stdin”，减少 Python 侧内存峰值。
- GOP first-row indices 和 row-to-video-frame 映射现在会按相机缓存，避免重复扫描 `*_gop_index` / `*_frame_index_in_gop`。
- 当前 episode 的视频 materialize 会与 CSV/metadata payload 构建并行执行，减少首次打开等待时间。
- 当前 episode 的视频生成仍会在返回视频 URL 前等待完成，避免前端拿到空文件或不存在的 MP4。
- 下一集预加载继续在后台执行，失败只记录日志，不阻塞当前页面。
- 三相机视频 materialize 默认并发从 1 提升到 3，更符合 `left` / `mid` / `right` 的常见数据结构。
- Scribe 前端播放同步优先使用 `requestVideoFrameCallback`，按实际呈现的视频帧驱动 Dygraph selection、表格和 3D 机械臂。
- README、CLAUDE 开发文档补充 Lance 数据格式、运行方式、性能开关、对齐原则和版本边界。

### Fixed

- 修复 Lance 首次打开时视频预加载失败只在后台 warning、页面可能表现为空视频的问题：当前 episode materialize 失败会向调用方抛出明确错误。
- 修复三路相机并行 materialize 时 episode 内部缓存缺少锁保护的潜在竞态。
- 修复 `annotation_store.py` 中未使用 import 导致的 lint 问题。
- 补齐 ruff format，使 `pixi run check` 通过。

### Verified

- `pixi run check` 通过：
  - `ruff check scribe/`
  - `ruff format --check scribe/`
  - `python -m py_compile ...`
- 使用真实 Lance 数据完成 smoke test：
  - 数据路径：`/home/jovyan/code/lance_data_collections/20260420_qz4_bigshirt/episode_0005.lance`
  - 三路相机 MP4 均成功 materialize。
  - `get_episode_video_seek_info()` 返回 `observation.images.left` / `mid` / `right` 的 seek 映射。
  - CSV、列信息和视频 seek 信息可正常生成。

### Known Limitations

- Lance 数据集上的标注流程尚未完成专项测试；下一版本需要验证并修正 sidecar 标注、frame event、segment annotation 与 Lance episode/frame 映射的兼容性。
- 首次打开某个 Lance episode 仍需等待当前 episode 的三路视频 materialize 完成；本版本优化了并发和内存，但没有改成“边生成边播放”。
- H264 copy remux 失败时会 fallback 到 intra-frame encode，文件更大、耗时更高。
- 当前 payload 仍会一次性生成整集 CSV；超长 episode 后续可继续优化为分块数据接口。

## [0.1.0] - 2026-04-03
### Screenshots
![alt text](assets/CHANGELOG/image.png)
### Added

- 多相机视频同步播放 + Dygraph 时序曲线
- SBS1 双臂 3D 联动（URDF 驱动）
- Episode Curation（Keep / Delete 标记）
- Sparse Stage Segment 标注
- Frame Event 帧级标注
- 离线导出训练工件（progress label、clip manifest）
- Dark / Light 主题切换
- Episode 同页切换（无刷新）

### Changed

- 包名重命名为 `scribe`，模块拆分为 `app` / `routes` / `data` / `annotation_store` / `export`
- 使用 pixi 管理依赖，ruff 进行代码检查
- 标注数据采用 sidecar 存储，不改写原始数据集
