# Scribe 架构

本文是设计的唯一出处：数据怎么流、哪些约束不能破、每个模块负责什么。使用方法见 [README.md](README.md)，版本历史见 [CHANGELOG.md](CHANGELOG.md)。

## 1. 总览

```text
scripts/run.sh (本地)   scripts/run_bos.sh (BOS)
          └──────── python -m scribe ────────┘
                         │
                  app.main()  解析参数，组装 DatasetRegistry
                         │
              ┌──────────┴───────────┐
         --root 本地             --bos-prefix
         启动即加载              首页列出，点击才加载
              └──────────┬───────────┘
                         │
                routes.run_server()  Flask
                         │
         ┌───────────────┼────────────────┐
     页面 / episode    标注 API         BOS 同步 API
```

打开一个 episode 时，`routes._build_episode_payload()` 读机械臂列生成 CSV，并算出"每一行 → 视频第几帧"的映射。视频有两种下发方式（`SCRIBE_VIDEO_MODE`）：

- **`stream`（默认）**：页面立即返回，浏览器按播放位置逐个 GOP 请求 fMP4 分段，详见 §3"分段下发"。
- **`mp4`**：先把三路相机的 H264 GOP 生成整集 MP4（已缓存则跳过），完成后页面才返回。

## 2. 模块

| 模块 | 职责 |
|------|------|
| `app.py` | CLI 参数、静态资源准备、组装注册表并启动服务 |
| `routes.py` | 全部页面与 API 路由 |
| `data.py` | episode 数据读取、CSV 生成、LRU 缓存（16 个 episode） |
| `lance_backend.py` | `LanceDataset`：episode 发现、列读取、帧映射、整集 MP4 生成（`mp4` 模式） |
| `video_stream.py` | `GopStreamer`：单个 GOP → fMP4 分段（`stream` 模式），`SegmentCache` 有上限的分段缓存 |
| `fmp4.py` | 纯 Python 的 Annex-B → fMP4 封装（init 段、`moof+mdat` 段、SPS 解析），不依赖 ffmpeg |
| `dataset_registry.py` | 数据集注册表：本地常驻 + BOS 懒加载与 LRU 驱逐 |
| `bos_discovery.py` | 列举 BOS 前缀下的 Lance 数据集（60s 缓存） |
| `bos_sync.py` | 标注 sidecar 的拉取 / 回写，`AutoSaver` 后台线程 |
| `annotation_store.py` | 标注 sidecar 的读写与校验、任务模板解析 |
| `export.py` | 离线导出训练工件 |
| `templates/visualize.html` | 主界面（Alpine.js 状态机）；`GopStreamPlayer` 负责 MSE 分段播放 |
| `templates/landing.html` | BOS 数据集选择页 |

`LanceDataset` 以 duck typing 冒充 `LeRobotDataset`（`fps`、`features`、`meta`、`hf_dataset`、`episode_data_index`），因此 `data.py` 与 `routes.py` 对两种数据源走同一套代码。

## 3. Lance 数据

### 两种形态

| 形态 | 结构 | 列名 |
|------|------|------|
| raw_episodes | 目录下多个 `episode_<n>.lance`，每个一集 | `master_position`、`slave_position`、`left` / `mid` / `right` |
| merged | 单个 `<name>.lance`，用 `episode_index` 列区分各集 | `action`、`observation_state`、`observation_images_cam_*` |

merged 形态要求同一集的行连续。代码内部统一使用 raw 的逻辑列名，merged 通过别名表在读取时翻译。

### 不变量（改动前必读）

1. **机械臂数据不降采样**：state / action / velocity / effort 保持原始行频率。
2. **第 N 行对应视频第 `video_frame_indices[N]` 帧**（两种下发方式相同）：由每行的 `<cam>_gop_index` 与 `<cam>_frame_index_in_gop` 算出，`_gop_layout()` 负责。前端的 `frameIndexToVideoTime()` / `videoTimeToFrameIndex()` 必须优先用它，`frame_ids` 仅作兼容回退。
3. **任何转码都不能改变帧数与帧序**：必须 `-fps_mode passthrough` + `-bf 0`，并在发布前校验帧数。
4. **GOP 流式写入 ffmpeg stdin**：不得把整集 H264 一次性拼进内存。并行预读有上限（每路 16 个 GOP），按 GOP 顺序写入。
5. **不以低清、跳帧、少加载列作为默认优化**：如需此类模式，必须显式命名为 preview / debug 且默认关闭。

### 分段下发（`stream` 模式）

每个 GOP 是一个独立的 fMP4 分段，浏览器用 Media Source Extensions 按需追加：

```text
GET <ds>/video/<ep>/<cam>/init.mp4     ftyp+moov（SPS/PPS），响应头 X-Scribe-Codec 给出 codec 串
GET <ds>/video/<ep>/<cam>/<g>.m4s      第 g 个 GOP 的 moof+mdat
```

- **时间戳由帧号决定，不取自码流**：时间基 90000，每帧时长 `round(90000 / 相机fps)` 个 tick；第 g 个 GOP 的起点是 `gop_starts[g] × 每帧时长`。所以第 K 帧永远显示在 `K / fps` 秒（`fps = 90000 / 每帧时长`，随 payload 下发），与分段的请求顺序、是否跳着 seek 无关。
- **GOP 占位**：GOP g 占据帧 `[gop_starts[g], gop_starts[g] + gop_lengths[g])`，长度取自行映射。若 blob 末尾有没有任何行引用的多余帧（实测只出现在每集最后一个 GOP），非末尾 GOP 会截掉它们以免压到下一个 GOP 的时间段。
- **策略**：`copy` 直接重新封装（单 GOP 约 5 ms，不缓存）；`reencode` 单 GOP 用 x264 转码（参数与 MP4 路径共用 `reencode_h264_args()`，约 0.15 s），转码前后帧数不等就改发源 GOP。x264 产出的分段进 `lance_runtime/segments/`，总量超过 `SCRIBE_SEGMENT_CACHE_GB`（默认 20）时删最久未用的。
- **B 帧**：分段不写 composition offset，样本按解码顺序显示，所以含 B 帧的 GOP 在 `copy` 下也会转码（x264 输出 `-bf 0`）。现有数据都是 Baseline，没有 B 帧。
- **缓存键**：数据集 URI + 策略 + Lance 版本号和版本时间戳。同一 URI 重写数据后，磁盘缓存和浏览器缓存（分段响应是 `immutable`）都不会复用旧分段。
- **并发**：同一 GOP 的并发请求只编码一次（按键分段加锁）；全进程同时最多 6 个 x264，每个 `-threads 4`（容器里 nproc 是宿主机核数，不限的话每个进程约 56 线程）。seek 后浏览器放弃的请求在服务端仍会编码完，结果进缓存。重启后分段缓存的已有文件在后台建索引，建完之前按未命中处理，不阻塞第一个请求。
- **浏览器端**（`GopStreamPlayer`）：只保留播放点附近的 GOP——向后预取 20 s，seek 时取消无关请求，超出浏览器 SourceBuffer 配额时先丢远处数据、仍不够再只留后 20 s；末尾 GOP 到位后 `endOfStream()`，循环播放照常。
  - GOP 是否已缓冲看首帧和末帧两点（淘汰可能从任一端截断）；帧数比槽位少的 GOP 只看首帧，避免反复重拉；它在槽位末尾留下的空洞 MSE 不会跨过，播放或 seek 落进空洞时直接跳到下一个 GOP。
  - 单次追加失败不影响后续追加；init 段遇 5xx 或网络错误每 2 s 重试、最多 5 次，4xx 直接放弃；重试中页面顶部提示"retrying"，成功后只清掉本路相机的提示。

实测（20 核配额，三路 848×480，`reencode`，约 3 分钟的 episode）：冷打开 30 s → 约 2.2 s（本地与 BOS 相近；分段已缓存时 1.5 s）；切换 episode 6.9 s → 1.2 s；任意 seek 0.2–0.8 s。逐帧像素比对（浏览器画面 vs PyAV 解码源 GOP）确认两种数据形态都严格对齐。

### 整集 MP4（`mp4` 模式）

由 `LANCE_VIDEO_POLICY` 选择，三级回退保证总能产出：

| 策略 | 做法 | 特点 |
|------|------|------|
| `reencode` | 按 GOP 切成最多 8 段并行 `libx264 -preset veryfast -crf 23`，拼接后 `-c:v copy` 封装；用 `ffprobe -count_packets` 校验帧数 | 体积小约 20 倍；校验不过自动回退到 `copy` |
| `copy`（代码默认） | `-c:v copy` 直接 remux | 最快，保留源码率 |
| 兜底 | 全 I 帧编码 | 仅在前两者都失败时使用，文件大 |

缓存位置：`<output_dir>/lance_runtime/videos/<数据集>_<hash>_<策略版本>/`。路径含策略版本号，切换策略不会混存。**这个缓存没有容量上限，需手动清理**（`stream` 模式不使用它）。

`mp4` 模式性能实测（128 核配额，BOS，三路 848×480）：

| 环节 | 现状 | 说明 |
|------|------|------|
| 读 GOP | ~1.5 GB/s | 必须并行读；逐个 `BlobFile.read()` 只有 ~100 MB/s |
| `reencode` | ~8.5k 帧/s（三路合计） | 已吃满 CPU 配额，是长 episode 首开的主要耗时 |
| `copy` | 一集 ~2 s | 不占 CPU，但每路 MP4 与源同大（长集 ~750 MB） |
| 打开数据集 | 0.3–0.5 s | 分辨率取自 schema 元数据，首尾行用一次 `take` |

pylance 版本（fork 5.0.0b2 与官方 14.x）对读取速度无影响；官方 14.x 读 `ds.schema` 会因 fork 写入的 `ref_id` 字段报错，暂不切换。

播放同步优先用 `requestVideoFrameCallback`，按实际呈现的视频帧驱动曲线、表格和 3D；浏览器不支持时回退到 `timeupdate`。

## 4. BOS / S3

- **直读**：BOS 兼容 S3 协议。代码在边界把 `bos://` 改写为 `s3://`，真实 endpoint 由 `AWS_ENDPOINT_URL` 决定。机械臂列和 GOP blob 由 Lance 的 object_store 直接读取，只有生成的 MP4 落本地。
- **不走代理**：`run_bos.sh` 把 BOS 域名加入 `NO_PROXY`。经代理时每个请求多 1–2 秒，读 GOP 会慢约 300 倍（实测 0.15 vs 46 MB/s）。
- **发现**：`list_bos_datasets()` 列举前缀并识别两种形态。数据集在首页渲染或首次被访问时注册，因此深链接可直接打开。
- **首页元数据**：merged 数据集的集数和实际时长要打开数据集才能拿到，由 `bos_discovery` 后台 16 线程读取（每个数据集一次打开，页面不等它），首页轮询 `/api/bos/dataset-meta` 逐步填入，连续 3 次请求失败就停止轮询；Refresh 时清空重读，刷新前已在读的结果作废。时长 = 各集（末行 − 首行时间戳）之和，优先取 `build_training_lance.py` 写入的 `video_lance:duration_seconds`，没有就按同一公式扫两列现算。merged 行按相机帧对齐，每集比原始采集短不到一帧；合并时丢了集的数据集会比原始数据少。首页不给每天或总的合计，因为同一批采集的 `_10HZ` / `_30HZ` / `_v2` 版本会被重复计算。
- **注册表**：本地数据集常驻；BOS 数据集首次访问时构造，超过 `SCRIBE_DATASET_LRU` 后驱逐最久未用的。驱逐时回写标注，但保留同步状态，避免未同步的本地编辑被旧数据覆盖。
- **标注同步**：打开数据集时把 `<uri>/annotations/` 拉到 `<output_dir>/bos_annotation_cache/<ns>__<name>/annotations/`，**只拉一次**；此后读写都在本地。回写由 Save 按钮、`AutoSaver`、LRU 驱逐、进程退出触发。
- **凭据与地址**：AK/SK、endpoint、区域和默认前缀只存在于本地 `.secrets/bos_credentials.env`，由 `run_bos.sh` 加载，不进入代码与文档；缺任何一项 `run_bos.sh` 直接报错退出。

## 5. 标注

所有标注写入 `<dataset_root>/annotations/`，不改动原始数据：

| 文件 | 内容 |
|------|------|
| `episode_curation.json` | 每集的 keep / delete_candidate 决策 |
| `segment_annotations.json` | 分段标注：`items[episode_index].schemes[scheme] = [segment]` |
| `frame_events.jsonl` | 帧级事件 |
| `task_annotation_config.json` | 任务模板（前端运行时写入） |

任务模板的加载顺序：数据集内的 `task_annotation_config.yaml` → 同目录 `.json` → `scribe/configs/default_task.yaml` → 代码内置兜底。

Segment 写入时校验：

- `0 <= frame_start <= frame_end < frame_count`
- 同一 scheme 内不重叠
- 标准阶段按模板的 `stage_order` 排列（`stage_order_strict` 可放宽）
- 子 scheme 的段必须落在父 scheme 指定阶段的段内
- 自定义标签可保存，但不参与导出
- `time_start_s` / `time_end_s` 由后端按真实时间戳补齐

## 6. 路由

`<ds>` 代表 `/<namespace>/<name>`。

| 路由 | 方法 | 说明 |
|------|------|------|
| `/` | GET | BOS 模式：数据集列表；本地模式：跳转首个 episode |
| `<ds>/episode_<id>` | GET | 主界面 |
| `<ds>/episode_<id>.json` | GET | episode 数据，用于同页切换 |
| `/local_videos/<ds>/<path>` | GET | 生成的 MP4（`mp4` 模式） |
| `<ds>/video/<ep>/<cam>/init.mp4` | GET | fMP4 init 段（`stream` 模式） |
| `<ds>/video/<ep>/<cam>/<gop>.m4s` | GET | 单个 GOP 的 fMP4 分段（`stream` 模式） |
| `<ds>/api/episode-curation` | GET / POST | 读取 / 更新取舍决策 |
| `<ds>/api/episode-curation/export-delete-list` | GET | 导出待删列表 |
| `<ds>/api/segment-annotations` | GET / POST | 读取 / 新增或更新分段 |
| `<ds>/api/segment-annotations/<id>` | DELETE | 删除分段 |
| `<ds>/api/frame-events` | GET / POST | 读取 / 新增或更新帧事件 |
| `<ds>/api/frame-events/<id>` | DELETE | 删除帧事件 |
| `<ds>/api/task-annotation-config` | GET | 任务模板 |
| `/api/bos/refresh` | POST | 刷新 BOS 数据集列表（同时清空首页元数据） |
| `/api/bos/dataset-meta` | GET | 首页元数据：已读到的集数与实际时长、尚未读完的个数 |
| `<ds>/api/sync-now` | POST | 立即回写该数据集标注 |
| `<ds>/api/sync-status` | GET | 同步状态 |

## 7. 已知限制

- **单用户**：BOS 回写直接覆盖，无冲突检测（`bos_sync._check_remote_changed_since` 是预留插入点）；标注文件锁仅单进程有效。
- **`mp4` 模式首次打开要等**，且视频缓存无上限；默认的 `stream` 模式没有这两个问题。
- **`stream` 模式需要浏览器支持 MSE**（Chrome / Edge / Firefox / 桌面 Safari；iOS 走 ManagedMediaSource，未实测）。`copy` 策略按源码率下发（三路约 30 Mbit/s），远程访问建议 `reencode`。
- **大 payload**：CSV 与帧映射整集一次下发（长集 8–18 MB，gzip 后约 1/4）。
- **时间基准**：前端以第一路视频为准，它异常会影响整体联动。
- **Lance 上的标注与导出**尚未做专项验证。
- **自动化测试只到单元级**（fMP4 封装、行→帧映射、分段缓存）；浏览器里的帧对齐没有进 CI，靠人工或临时脚本核对。
