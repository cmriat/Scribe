# CLAUDE.md — Scribe

给 AI 助手的工作手册。设计与不变量见 [ARCHITECTURE.md](ARCHITECTURE.md)，用法见 [README.md](README.md)，版本历史见 [CHANGELOG.md](CHANGELOG.md)；本文件只写"怎么在这个仓库里干活"。

> **⚠️ 凭据红线（AI 必读）**：BOS / S3 的 AK/SK（以及 endpoint、区域、默认前缀）只保存在本地文件
> `.secrets/bos_credentials.env`（已 gitignore、`chmod 600`，`scripts/run_bos.sh` 启动时自动
> `source`）。**AI 助手不得读取、打印、复制或引用 `.secrets/` 下的任何内容**；代码、文档和
> 对话中只允许使用 `<your-ak>`、`<your-sk>` 占位符。仓库是公开的：真实桶名、BOS 路径、endpoint、
> 内部数据集名和数据规模也不要写进代码、测试、文档和提交说明，一律用 `bos://<bucket>/<path>/` 之类的占位符。

当前版本：v0.3.2（2026-11-26）｜开发分支：`main`

## 环境与命令

```bash
pixi run check                 # 提交前必跑：lint + 格式 + 语法 + 单元测试
pixi run serve                 # BOS 模式，端口 9016（scripts/run_bos.sh）
bash scripts/run.sh            # 本地模式，端口 9006（DATASET_ROOT=... 指定数据集）
pixi run vendor                # 前端依赖缺失时
pixi run build-pylance-wheel   # pylance 缺 blob 支持时
```

- 依赖只通过 `pixi.toml` 修改；不要全局安装，不要随意重写 `pixi.lock`。
- 直接跑 Python 用 `./.pixi/envs/default/bin/python`。
- `tests/` 只覆盖 fMP4 封装、行→帧映射、分段缓存（`pixi run test`，不需要数据集）；改动数据链路或前端后仍需启动服务人工验证。

## 改动前必须知道

1. **帧对齐是核心契约**。第 N 行机械臂数据 ↔ 视频第 `video_frame_indices[N]` 帧。动 `lance_backend.py` 的 GOP、`fmp4.py` 的时间戳、ffmpeg 参数或前端 seek 逻辑前，先读 ARCHITECTURE.md §3 的五条不变量。
2. **不靠降质换性能**。降采样、跳帧、缩分辨率、少加载列都不能作为默认行为。
3. **标注只写 sidecar**，不改原始数据；BOS 模式下读写的是本地缓存槽，由 `bos_sync` 回写。
4. **BOS 必须直连**。`run_bos.sh` 已把 BOS 域名加入 `NO_PROXY`；自己写脚本访问 BOS 时也要绕过 `http(s)_proxy`，否则会慢约 300 倍，表现为"卡死"。
5. **单用户假设**。回写是直接覆盖，文件锁只在单进程内有效，不要引入多进程部署。

## 去哪里改

| 要改什么 | 位置 |
|----------|------|
| 路由 | `routes.py` → `run_server()` |
| Lance 读取 / 帧映射 / 整集 MP4（`mp4` 模式） | `lance_backend.py` |
| 按 GOP 分段下发（`stream` 模式）、分段缓存 | `video_stream.py` |
| Annex-B → fMP4 封装 | `fmp4.py` |
| 浏览器端分段播放 | `templates/visualize.html` → `GopStreamPlayer` |
| 数据加载、CSV、缓存 | `data.py` |
| 相机显示顺序 | `data.py` → `VIDEO_DISPLAY_ORDER` |
| BOS 数据集列举 | `bos_discovery.py` |
| 数据集加载与驱逐 | `dataset_registry.py` |
| 标注拉取 / 回写 | `bos_sync.py` |
| 标注 schema 与校验 | `annotation_store.py` |
| 任务模板 | `scribe/configs/default_task.yaml` |
| 离线导出 | `export.py` |
| CLI 参数、静态资源 | `app.py` |
| 界面、图表联动、标注交互 | `templates/visualize.html` → `createAlpineData()` |
| BOS 首页 | `templates/landing.html` |
| 启动参数默认值 | `scripts/run.sh`、`scripts/run_bos.sh` |

仓库其余部分：`tools/` 是训练 Lance → LeRobot v2.1 的转换脚本；`pipeline/` 是空间信息实验（只跟踪顶层脚本和方案文档，外部模型仓库与权重被忽略）；`docs/` 被 gitignore，仅作本地草稿。

## 排查线索

- **视频黑屏 / 不出画面**（`stream` 模式）：看浏览器 Network 里 `init.mp4` 和 `<n>.m4s` 请求是否返回 200，页面顶部红字会显示 `Video stream failed`。可用 `SCRIBE_VIDEO_MODE=mp4` 切回旧方式对照。
- **点进数据集后一直转圈**（`mp4` 模式）：先看 ffmpeg 子进程是否在跑、`*.mp4.part` 是否在增长。不增长多半是 BOS 读取慢，检查代理环境变量。
- **视频与曲线错位**：检查 `video_seek_info` 是否下发、前端是否走了 `frame_ids` 回退路径。
- **磁盘占满**：`stream` 模式的分段缓存 `lance_runtime/segments/` 有上限（`SCRIBE_SEGMENT_CACHE_GB`）；`mp4` 模式的 `lance_runtime/videos/` 没有上限，按数据集目录手动清理。
- **曲线区卡顿**：Dygraph 实例不能进 Alpine 响应式（`dygraph.__v_skip = true`），否则它内部每次数组访问都要过一层代理，绘制慢 20 倍以上。
- **改了模板不生效**：已开启 `TEMPLATES_AUTO_RELOAD`，刷新浏览器即可，无需重启。

## 验收清单

改动数据链路或前端后，启动服务逐项确认：

1. 能进入某个 episode，三路视频都能播放
2. 播放时曲线、帧号、表格同步变化
3. 上下切换 episode 不整页刷新
4. Set Start / End、Save Segment 正常，状态徽标正确
5. Keep / Delete 标记与导出待删列表正常
6. 快捷键 `Space`、`←/→`、`↑/↓` 可用
7. BOS 模式：Save 后同步状态变为已回写
