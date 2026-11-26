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

打开一个 episode 时，`routes._build_episode_payload()` 并行做两件事，都完成后才返回：

1. **视频**：把该 episode 三路相机的 H264 GOP 生成 MP4（已缓存则跳过）。
2. **数据**：读机械臂列生成 CSV，并算出"每一行 → MP4 第几帧"的映射。

## 2. 模块

| 模块 | 职责 |
|------|------|
| `app.py` | CLI 参数、静态资源准备、组装注册表并启动服务 |
| `routes.py` | 全部页面与 API 路由 |
| `data.py` | episode 数据读取、CSV 生成、LRU 缓存（16 个 episode） |
| `lance_backend.py` | `LanceDataset`：episode 发现、列读取、GOP → MP4、帧映射 |
| `dataset_registry.py` | 数据集注册表：本地常驻 + BOS 懒加载与 LRU 驱逐 |
| `bos_discovery.py` | 列举 BOS 前缀下的 Lance 数据集（60s 缓存） |
| `bos_sync.py` | 标注 sidecar 的拉取 / 回写，`AutoSaver` 后台线程 |
| `annotation_store.py` | 标注 sidecar 的读写与校验、任务模板解析 |
| `export.py` | 离线导出训练工件 |
| `templates/visualize.html` | 主界面（Alpine.js 状态机） |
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
2. **第 N 行对应 MP4 第 `video_frame_indices[N]` 帧**：由每行的 `<cam>_gop_index` 与 `<cam>_frame_index_in_gop` 算出，`_gop_layout()` 负责。前端的 `frameIndexToVideoTime()` / `videoTimeToFrameIndex()` 必须优先用它，`frame_ids` 仅作兼容回退。
3. **任何转码都不能改变帧数与帧序**：必须 `-fps_mode passthrough` + `-bf 0`，并在发布前校验帧数。
4. **GOP 流式写入 ffmpeg stdin**：不得把整集 H264 一次性拼进内存。并行预读有上限（每路 16 个 GOP），按 GOP 顺序写入。
5. **不以低清、跳帧、少加载列作为默认优化**：如需此类模式，必须显式命名为 preview / debug 且默认关闭。

### 视频生成策略

由 `LANCE_VIDEO_POLICY` 选择，三级回退保证总能产出：

| 策略 | 做法 | 特点 |
|------|------|------|
| `reencode` | 按 GOP 切成最多 8 段并行 `libx264 -preset veryfast -crf 23`，拼接后 `-c:v copy` 封装；用 `ffprobe -count_packets` 校验帧数 | 体积小约 20 倍；校验不过自动回退到 `copy` |
| `copy`（代码默认） | `-c:v copy` 直接 remux | 最快，保留源码率 |
| 兜底 | 全 I 帧编码 | 仅在前两者都失败时使用，文件大 |

缓存位置：`<output_dir>/lance_runtime/videos/<数据集>_<hash>_<策略版本>/`。路径含策略版本号，切换策略不会混存。**缓存目前没有容量上限，需手动清理。**

性能实测（128 核配额，BOS，三路 848×480）：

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
- **注册表**：本地数据集常驻；BOS 数据集首次访问时构造，超过 `SCRIBE_DATASET_LRU` 后驱逐最久未用的。驱逐时回写标注，但保留同步状态，避免未同步的本地编辑被旧数据覆盖。
- **标注同步**：打开数据集时把 `<uri>/annotations/` 拉到 `<output_dir>/bos_annotation_cache/<ns>__<name>/annotations/`，**只拉一次**；此后读写都在本地。回写由 Save 按钮、`AutoSaver`、LRU 驱逐、进程退出触发。
- **凭据**：只存在于本地 `.secrets/bos_credentials.env`，由 `run_bos.sh` 加载，不进入代码与文档。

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
| `/local_videos/<ds>/<path>` | GET | 生成的 MP4 |
| `<ds>/api/episode-curation` | GET / POST | 读取 / 更新取舍决策 |
| `<ds>/api/episode-curation/export-delete-list` | GET | 导出待删列表 |
| `<ds>/api/segment-annotations` | GET / POST | 读取 / 新增或更新分段 |
| `<ds>/api/segment-annotations/<id>` | DELETE | 删除分段 |
| `<ds>/api/frame-events` | GET / POST | 读取 / 新增或更新帧事件 |
| `<ds>/api/frame-events/<id>` | DELETE | 删除帧事件 |
| `<ds>/api/task-annotation-config` | GET | 任务模板 |
| `/api/bos/refresh` | POST | 刷新 BOS 数据集列表 |
| `<ds>/api/sync-now` | POST | 立即回写该数据集标注 |
| `<ds>/api/sync-status` | GET | 同步状态 |

## 7. 已知限制

- **单用户**：BOS 回写直接覆盖，无冲突检测（`bos_sync._check_remote_changed_since` 是预留插入点）；标注文件锁仅单进程有效。
- **首次打开要等**：当前 episode 的视频完整生成后页面才返回，`reencode` 下约 1 万帧/3 秒（受 CPU 配额限制）。下一集在后台预生成。
- **视频缓存无上限**，长期使用会占满磁盘。
- **大 payload**：CSV 与帧映射整集一次下发（长集 8–18 MB，gzip 后约 1/4）。
- **时间基准**：前端以第一路视频为准，它异常会影响整体联动。
- **Lance 上的标注与导出**尚未做专项验证。
- **没有自动化测试**，帧对齐靠人工核对。
