# Spatial-Guided Action Glyph 计划（dev/spatial）

> 目标：在同事已有的 **frame-level action glyph**（夹爪事件锚定的 RGB 2D 轨迹引导）之上，用 DepthAnything 等"外带模型"补**空间信息**，把纯 2D 的视觉引导升级为 **3D 感知**的引导。
>
> 本文档 = 现状解析 + 硬约束 + 核实过的前沿文献地图 + 推荐技术栈 + 风险与下一步。供学习与决策，**尚未进入实现**。
>
> 最后更新：2026-06-16 ｜ 分支：`dev/spatial`（Scribe 仓库）

---

## 0. 一句话结论

同事现在的引导是 **2D 图像平面**的轨迹 glyph，而抓取有大量**前后（朝/离相机）**运动，在 2D 里退化。我们只有 **RGB、无外参/手眼标定、无可用 EE 位姿**，所以能拿到的是**相对/序数 3D**（前后排序 + 接近方向），**不是度量 3D**。在这个约束下，"更好的空间信息"的正确做法不是逐帧 vanilla DepthAnything，而是**时序一致的跟踪+深度把已有轨迹抬成 3D**，并用桌面平面 + 已知尺寸做伪尺度锚定。**方向拥挤**（RT-Trajectory/TraceVLA/HAMSTER 已覆盖事件标记、2.5D 深度、折叠），故采用**复现优先**（§5.5）：先复现/对标 + 落地实用工具，创新点择机而非预设；唯一窄缝是"**免标定 RGB-only**"——把 RT-Trajectory 的核心依赖反过来攻击。

> **更新（2026-06-22）**：实测 **VGGT-Ω**（§5.6）——想用前馈三维重建显式拿内外参。结论：**三目融合度量重建不可达**（无标定+低共视），但**逐相机相对深度+内参+自洽点云可用**（env 第三人称最佳）。由此把 VGGT-Ω 的定位从"策略/引导输入"转向**数据链路 QC/优化**这一新问题（§5.7，分析中）。

---

## 1. 同事现有流水线解析（action glyph v1）

**位置**：`/data/robot/sam3_annotation_fold_laundry/runs/run_20260617_frame_level_action_glyph_v1_smoke`（仅产物，无生成代码在本机）。

**三个输入源**（见 `summary.json`）：
- `sam_episode_dir` → SAM3.1 在 `cam_env`（中相机）视频里的分割/跟踪结果；
- `gripper_episode_dir` → 夹爪开合事件（来自 robot gripper state，`frame_level_glyph_v0`）；
- `video_path` → `cam_env` 的 RGB MP4。

**逻辑**：
1. 用**夹爪 open/close 事件**切出关键时刻，每个事件带 `contact_frame_index`（接触帧）。
2. 每个事件生成一条**图像平面 2D 轨迹 glyph** = `start_xy` + `raw_trajectory_points`（一串 `[x, y]` 像素点，即被跟踪的接触点在图像里的路径）。
3. 逐帧给左/右臂打"预告"标签：当前帧距离下一次夹爪闭合还有多久（`time_to_target` 倒计时、`phase=preview`），该显示哪条 glyph，以及 `glyph_trainable` / `glyph_quality`。
4. 渲染 `action_glyph_overlay.mp4`（RGB + glyph）+ `frame_action_glyph_labels.jsonl` + review sheet。

**产物 schema**：
- `event_glyph_index.json`：每事件 `{arm, event_type(open/close), event_time_sec, event_frame_index, contact_frame_index, glyph:{start_xy, raw_trajectory_points:[[x,y]…]}}`。
- `frame_action_glyph_labels.jsonl`：逐帧、逐臂 `{gripper_state, is_closed, gripper_value, should_show_glyph, phase, target_event_id, target_close_time, time_to_target, glyph_ref, glyph_available, glyph_trainable, glyph_quality}`。
- `summary.json`：`num_frames / num_glyph_events / num_glyph_trainable_events / left|right_should_show_frames / …`。

**本质**：把"接下来夹爪要去哪、要闭合在哪"作为**未来动作的 2D 视觉预告**，以夹爪开合为语义骨架，叠加在当前帧上 —— 一种 **visual trace prompt**，可作训练信号也可供人审。

---

## 2. 核心问题：2D 退化

- glyph 的点是纯 `[x, y]` 像素。抓取/折叠是 **approach → pinch/close → lift → place → release**，其中**降向衣物、抬起、朝/离相机平移**这些**沿光轴（深度）**的运动，在 2D 图像平面上**互相退化、不可区分**。
- "向左滑" vs "向下压向衣物"在 2D 里可能长得一样；前后深度全丢。
- 这正是要用"外带模型"补空间信息的地方。

---

## 3. 硬约束与诚实边界

**约束（已与需求方确认）**：只有 RGB；**无相机外参 / 手眼标定**；**无可用 EE 位姿**。

**直接后果**：
- 拿不到**度量 3D**（真实厘米）。能做到的是**相对 / 序数 3D**：前后排序、靠近/远离方向、每集内一致的伪尺度。对"区分前后、给接近方向"的引导**已经够用**。
- Codex 初版推荐的"用 FK 投影真实 3D 轨迹"**被否**（没标定就投影不进图像）。AimBot（CoRL'25）那条"深度+外参+EE 位姿渲染准星"的路也**走不了**——但这恰恰是我们与它的差异点。

**升级位（先记不强求）**：若以后能补 **(a) 记录 EE 位姿**（LeRobot `observation.state` 很可能含关节角，可 FK）+ **(b) 给 cam_env 做一次性手眼标定**（env 相机大概率固定），glyph 立刻变**度量级**且可靠，质量跳一个台阶。

---

## 4. 文献地图（均已核实出处）

### 4.1 可视化动作引导 —— 我们的定位与空白

| 工作 | 出处 | 引导维度 | 用法 | 与本任务关系 |
|---|---|---|---|---|
| **TraceVLA** | ICLR 2025 (2412.10345) | **2D** 点轨迹（CoTracker） | 训练+推理 | **最近对标**：把 trace 画在 RGB 上喂 VLA，但画**过去**轨迹、纯 2D、非事件锚定、非衣物 |
| **AimBot** | CoRL 2025 (2508.08113) | 深度推导的 2D 准星/瞄准线 | 训练（策略输入） | 渲染**深度/几何**到 RGB —— 但**需要深度+外参+EE 位姿**（我们没有），只做刚体桌面 |
| **MolmoAct** | preprint (2508.07917) | **深度感知** token + 图像空间 trace | 训练+推理 | 最接近"深度感知轨迹 trace"，但桌面刚体、无事件锚定 |
| **HAMSTER** | ICLR 2025 (2502.05485) | 2D EE 折线（VLM→低层策略） | 训练+推理 | 2D 轨迹作 VLM↔控制器接口，我们的 glyph 正好套这架构 + 深度 + 事件 |
| **RT-Trajectory** | ICLR 2024 (2311.01977) | 2D 草图（含 2.5D 变体） | 训练+推理 | "轨迹画在图上 conditioning 策略"最直接先例；2.5D 是已有的深度雏形 |
| **Magma** | CVPR 2025 (2502.13130) | 2D Trace-of-Mark | 预训练 | 把"trace-of-mark"作预训练目标；我们的事件锚定 glyph 是其结构化特例 |
| **MOKA / PIVOT / RoboPoint / ReKep / VoxPoser / SuSIE / ATM / Track2Act / Im2Flow2Act / General Flow** | RSS/CoRL/ICML/ICLR 2023–24 | 2D 标记/关键点 或 3D 值图/流 | 多为推理时 prompt 或训练信号 | 关键点/流/子目标等其他引导形态；3D 的（VoxPoser/ReKep/General Flow）**活在度量空间、不渲染回图像** |

**这块没那么空——RT-Trajectory 深读后必须诚实校准**：
- RT-Trajectory **已经**做了:sketch 上画 open/close 圆点(≈事件锚定)、**2.5D 高度通道(≈深度有用,67% vs 2D 50% 已证)**、人工画提示、towel fold 75%。→ "事件锚定 / 深度有用 / 折叠"**单拎都不新**。
- 更尖的威胁是 **HAMSTER**:VLM 从单 RGB+语言预测带开合标注的 2D 路径,**高层免标定**,和我们最像。
- 真正剩下的**唯一窄缝 = 反过来攻击 RT-Trajectory 的核心依赖**:它整条可扩展自动标注**依赖相机外参+EE 位姿投影**;我们 **RGB-only/免标定**,用图像里检测夹爪/接触点代替投影。

→ **诚实定位**:方向拥挤;能立住的只有 **conjunction**(免标定 RGB-only × 圈点稀疏提示 × 单目相对深度替代 2.5D × 衣物专门化),重心压在"**免标定**"。**故走复现优先**(§5.5),创新点择机。

### 4.2 RGB-only 把 2D 轨迹抬成时序一致 3D —— 技术栈

> 关键区分：**相对/仿射不变深度** `D⁻¹ = α·d + β` 有**尺度 α 和平移 β 两个未知**，单靠一个平面解不出来；**度量深度**模型直接给绝对尺度，部分还预测内参（无标定可用）。

- **单目深度**
  - *度量、免内参*（无标定可直接用）：**UniDepth v2**（2502.20110，预测内参+逐像素不确定性）、**Apple Depth Pro**（ICLR 2025，锐边、~0.3s）、**MoGe-2**（2507.02546，度量点图）。
  - *相对*（需外部锚尺度）：**Depth Anything V2**（NeurIPS 2024，含 indoor/outdoor 度量变体）、**Marigold**（CVPR 2024 Oral，细节最锐但逐帧尺度漂）。
  - *需焦距*：**Metric3D / Metric3D v2**（ICCV 2023 / TPAMI，v2 还出法线）。
- **视频/时序一致深度**（消逐帧抖）
  - **Video Depth Anything**（CVPR 2025）：**实时 30FPS**，**全片共享一个 scale+shift** → 正是保持轨迹时序一致的关键属性（**主力**）。
  - **DepthCrafter**（CVPR 2025 Highlight，~2FPS）：扩散先验，夹爪细指边界更锐（离线可选）。
  - **CUT3R**（CVPR 2025）：在线有状态，少数**真度量**、世界系一致的视频模型。
- **2D 点跟踪**（喂入 query 点 = 你的 glyph 点）
  - **BootsTAPIR**（ACCV 2024，2402.00847）：TAP-Vid 最强鲁棒性+遮挡精度。
  - **CoTracker3**（2410.11831）：真实视频伪标签，联合遮挡处理 → 可见衣物邻点带着夹爪点穿过遮挡。
  - **Track-On**（ICLR 2025）：在线/因果，实时部署最合适。
- **2D→3D 抬升**
  - **SpatialTracker V2**（ICCV 2025）：前馈、**联合预测深度+位姿+运动**于世界系，**无需外参输入**（最强集成项；v1 的 ARAP 刚性先验**不适配衣物**）。
  - **Seurat**（CVPR 2025 Highlight）：**只从 2D 轨迹推相对深度随时间**，**无深度网、无内参**（最轻量）。
  - **TAPIP3D**（2504.14717）：单目模式可用。
- **尺度锚定（相对→一致伪度量）**
  - **RANSAC 桌面平面拟合**（标准 PCL 流程）→ 把夹爪点高度表达为"离桌面有符号距离"（每集一致的垂直坐标）。
  - **坑（P1）**：仿射深度两未知，单平面只定 1 参数族 → **必须**配一个**已知真实尺寸**（桌宽/相机高）或改用度量深度模型。
  - **坑（P2）**：低纹理衣物同时破坏深度估计和平面 inlier。**坑（P3）**：倾角/单应分解歧义。**坑（P4）**：接触边界处深度偏差最大（最该准的地方最不准）。

### 4.3 深度/3D 对策略到底有没有用？（决定要不要做路线 3）

- **形式比"加深度"更重要**。**DP3**（RSS 2024）同策略换输入：**点云 78.3** ≫ RGB 40.7 ≈ depth 32.0 ≈ RGB-D 34.7 —— "RGB-D 与 depth 很接近，远不如点云"。
- **Point Cloud Matters / OBSBench**（NeurIPS 2024 D&B，125 任务）：点云常胜，但**无少样本优势**、外观变化下 PointNet 掉到~0、**RGB-D 仅时好时坏地胜过 RGB**；起作用的是**显式 3D 坐标**而非"depth 当通道"。
- **SpatialVLA / DepthVLA**（2025）：在**精确空间/布局泛化**任务上深度明显有用（DepthVLA 真机 78.5% vs 65.0%）；但 LIBERO 饱和处仅边际。
- **结论**：深度/3D 在**精确、接触密集、布局泛化**任务**且以显式 3D 几何给入**时可靠有用；**channel-stack、外观驱动、反光/无纹理、饱和基准**上中性到无用。→ **路线 3（depth 当输入模态）必须用消融证明，不能默认有效。**

---

## 5. 推荐技术路线

### 三条路线（分阶段，可共存）

| | **路线 1：深度增强 2D glyph（MVP）** | **路线 2：3D 抬升轨迹（核心，推荐）** | **路线 3：稠密空间 + 模型消融** |
|---|---|---|---|
| 做法 | 现 pipeline 上加逐帧/视频深度，沿 glyph 采样 `z`，重渲染**深度着色轨迹 + 接近/退离箭头 + 事件目标环** | 用 **2D 跟踪 + 视频深度 + 3D 抬升 + 桌面锚尺度**，把 glyph 抬成**时序一致相对 3D 轨迹**，渲染 3D 箭头/环 + 侧/俯视小插图，标签存 `(u,v,z_rel)+置信度+来源` | 在 2 之上把**稠密 depth(+法线)当额外输入模态**喂 policy/VLA，跑 RGB-only vs +2D glyph vs +3D glyph vs +depth 通道的**消融** |
| 价值 | 立刻解决前后退化、改动最小、接得上同事代码 | RGB-only 下"更好空间信息"的诚实答案，直接升级"被跟踪轨迹"表示 | 最丰富、且是干净的下游消融（接 ICRA 数据中心故事） |
| 风险 | 逐帧抖、相对尺度、接触处深度弱 | 多组模型+算力、仍伪度量、衣物/遮挡是硬骨头 | 工作量最大、depth 通道收益未证（须消融） |

### 推荐的 RGB-only 技术栈（路线 2 的具体落地）

```
SAM/TAP glyph 点
  → 2D 跟踪    : BootsTAPIR 或 CoTracker3（遮挡鲁棒；实时则 Track-On）
  → 视频深度   : Video Depth Anything（全片共享 scale+shift，时序一致；离线锐边用 DepthCrafter）
  → 2D→3D 抬升 : SpatialTracker V2（前馈，深度+位姿+运动）或 Seurat（无深度网/无内参，最轻）
  → 尺度锚定   : UniDepth v2（度量+内参+不确定性）+ RANSAC 桌面平面 + 一个已知真实尺寸（桌宽/相机高）
  ⇒ 输出：相对-度量（一致到已知锚点）的 3D 轨迹
```

### 表示层（怎么把 3D 编码成对人/模型都有用）

- **深度着色 + 尺寸调制的轨迹**（近暖粗 / 远冷细）+ 时间方向箭头 —— 改动最小，立即读出前后。
- **3D 接近/退离箭头**（事件处）—— 区分"降向衣物" vs "平移"。
- **事件目标环 / 准星**（带深度环）—— 突出 endpoint，不被长折线淹没。
- **侧/俯视小插图**（人审高价值；训练慎用，可能学到渲染伪影）。
- **稠密 depth(+法线)通道**（路线 3，作额外输入模态，须消融）。

---

## 5.5 复现优先计划（决策已定：先复现/对标 + 实用工具，创新点择机）

### 三篇可复现性（已核实）

| | RT-Trajectory | TraceVLA | HAMSTER |
|---|---|---|---|
| 代码/权重 | ❌ 无 | ✅ MIT 权重+推理可跑(`FrankZheng2022/tracevla`) | ⚠️ 仅高层 VILA-13b(licence 不明) |
| 标定依赖 | 需外参+EE | **不需要**(CoTracker 纯图像) | 训练需/高层推理不需 |
| 维度·事件 | 2D+2.5D·有标记 | 2D·无 | 2D路径·有(低层 3D) |
| 复用价值 | 机制 + **有标定 oracle 上界** | **开源条件化参照 + 免标定标注流水线** | RGB-only 分层模板 |

→ **复现起点 = 先跑 TraceVLA**(唯一开箱即跑),借它的 CoTracker 免标定标注;RT-Trajectory 只复现机制 + 在仿真做 oracle 对照;HAMSTER 当 RGB-only 分层参考。

### 分阶段(P0→P3)

| 阶段 | 内容 | 落点/数据 | 成功判据 | 量级 |
|---|---|---|---|---|
| **P0 工具跑通** | VDA 深度 + CoTracker3/BootsTAPIR 跟踪 + SAM 掩码,产同步 overlay 缓存 | cam_env RGB,无标定 | 非遮挡片段 >90% 可用,失败打标 | S |
| **P1 机制复现** | 在 vla_foundry diffusion-policy 上复现条件化:RGB / +2D glyph / +相对深度通道;稀疏圈点 vs 稠密曲线 | pusht 闭环回归 + 同事 cloth overlay | 消融表;视觉引导在≥1 受控任务上 > RGB-only | M |
| **P2 自有 benchmark** | 积木 L1–L4 采集 + 训各变体 | 8×H20,vla_foundry manifest 按 level 过滤,~30–50 rollout/条件 | level 级成功率曲线 + 失败谱;量化 2D 在哪退化 | M/L |
| **P3 决策** | 比 复现/积木/cloth/pusht 结果 → 论文 or 工具 | — | 仅当"免标定逼近 oracle"或"稀疏胜稠密"成立才写 novelty | S |

### 结果预判(用来判断深度何时该赢)

| 难度 | 2D 圈点 | +相对深度增量 | 主要失败模式 |
|---|---|---|---|
| L1 平铺单块 | RGB+圈 较 RGB **+15~25**(估) | ~0–5 | 圈到抓的偏移、接近高度 |
| L2 多块分离 | 圈点 ≳ 稠密曲线 | 仅重叠时 +3~8 | tracker 身份互换、误抓邻块 |
| **L3 堆叠/遮挡/异高** | 不够 | **+8~18**(估,关键) | 上下块混淆、撞栈、深度尺度不一致 |
| L4 点到点 | 平面够;放置高度/栈后需 3D | 视垂直放置 混合 | 遮挡目标 RGB 不可恢复 |

> 总预判:**2D 圈点全程 > RGB-only;2D+深度在 L1–L2 ≈ 2D,L3 明显赢,L4 看放置高度**。稠密曲线在等数据下多半不如稀疏圈点(除非编码避障/抬升时机)。**硬件 rollout 方差可能淹没 <10–15 点的差异**——要够多 rollout。

### 创新点何处冒头(择机,按可发性排;给出"证伪实验")

1. **免标定 RGB-only 标注逼近有标定 oracle**(最对口 RT-Trajectory 软肋)。实验:小标定子集上,RT 式有标定 2D/2.5D vs CoTracker+VDA 标注,同策略同数据。**差 >10 点即杀**。可发性 中高。
2. **单目相对深度找回大部分 2.5D 增益**(无标定)。实验:堆叠块上 RGB+2D vs +VDA深度 vs 有标定 2.5D oracle;**VDA 找回 ≥70% oracle 增益**算成立。可发性 高(若跨相机稳)。
3. **稀疏圈点/事件提示 ≥ 稠密曲线**(等数据)。**稠密稳赢 >5 点即杀**。可发性 中。
4. **cloth 事件锚定提示 → 刚体迁移**(样本效率 +≥20%)。可发性 中。
5. (支撑)**tracker/深度置信度当 per-sample loss 权重** 提升带噪自动标签学习。单独 低,作配菜强。

### 最高杠杆首建(一切的地基)

**overlay-cache + manifest 生成器**:一个脚本吃 RGB episode + 用户圈点,吐出同步的 提示图 / 相对深度 / 2D 轨迹 / SAM 掩码 / 置信度 + vla_foundry manifest,覆盖整张消融矩阵(RGB / 2D / 2D+深度 / 稠密曲线 / 事件 glyph)。先建它的原因:**后续每个阶段都依赖它**,且能在烧 GPU 前先暴露 tracker 互换/深度闪烁/事件时序错 等失败模式。最小交付:缓存 PNG/NPY + JSON manifest + 20 样本 HTML 查看器(按 level/提示类型/置信度/来源 过滤)。

### 进展

- ✅ VDA 已拉到 `Scribe/pipeline/Video-Depth-Anything`,自带一层 `pixi.toml`(对齐上游 pin,CUDA12.1,Small 权重任务);`pixi install` 进行中。
- 接口:`run.py --save_npz` → 每帧深度数组;`--metric` 分支的点云反投影 `(x-cx)/fx*z` 可直接复用作"像素+深度→3D"。
- ✅ **VGGT-Ω 已拉到 `Scribe/pipeline/vggt-omega`**,独立 `pixi.toml`,两权重(512+256text)已下,H20 真权重跑通;三元组提取/渲染脚本就绪。三目融合实测证伪、env 单视可用(详见 §5.6)。

## 5.6 VGGT-Ω 实测：三目融合证伪 + 单视可用（2026-06-22）

**动机**：RGB 路线拥挤，尝试"先显式做桌面 3D 重建，把相机内外参 / 夹爪位姿整出来"。候选 = **VGGT-Ω**（CVPR 2026 Oral，牛津 VGG + Meta；原版 VGGT 一作 Jianyuan Wang）。

**它是什么**：前馈大模型，输入 N 张图 → 逐图 **相机内参+外参 + 稠密深度 + depth_conf + register tokens**（可选 text-alignment embedding）。**无独立 point-map / track 头**（原版有，Ω 砍掉换 register）。关键性质：**up-to-scale、坐标系任意（首相机锚原点），非度量**；显存省（1帧6G/100帧13G/500帧43G）；明确支持动态场景（Sintel 相机精度 +77%）；**FAIR Noncommercial Research 许可——输出禁商用**。

**环境**：`Scribe/pipeline/vggt-omega`，独立 `pixi.toml`（torch 2.4.1+cu121、原生 SDPA 无需 xformers/flash-attn）。两权重已下：`vggt_omega_1b_512.pt`(4.3G 几何) + `vggt_omega_1b_256_text.pt`(5.1G 文本对齐)。H20 跑通，真权重 smoke 数值健全。

**实测**（`20260609_qz4_bigshirt_package_v1` ep0001，三帧 t=200/999/1600，三相机喂入）：

| 目标 | 结果 | 证据 |
|---|---|---|
| **三目融合成一片桌面点云** | ❌ **证伪** | 融合云碎裂/发散；right_wrist 深度时常塌成近平面(0.13–0.41)；far-field depth 飙到 7–11=远端乱猜 |
| **单相机自洽深度（尤其 env）** | ✅ **可用** | env 单视云裁离群轴后是连贯桌面+布料+夹爪的合理 3D 结构，带内参 |
| 内外参 + 相机轨迹 | ⚠️ 输出了但 up-to-scale 且跨相机不一致 | 帧间相机相对位姿在变（腕部随臂动=物理对，但无法跨帧对齐） |

**根因**：腕部 10–30cm 极近特写 vs env ~1m 广角，**三者共视内容太少**；无标定时多视图注册退化。env 静止相机本身无基线→多视三角化退化为单目先验。低纹理可变形衣物相对 VGGT 的刚体 SfM 训练分布 OOD。

**追加实测（回应"3 帧太少/间隔太大、手臂动幅大"的质疑，2026-06-22）**：澄清——上面"融合"喂的是**同一时刻的 3 张同步帧**（t=200/999/1600 是 3 次独立重建，非一次），故"间隔太大"不是融合的直接 confound；但"**每次只有 3 张近零共视的视图**"确实是 VGGT 最弱的配置。于是改喂**时序窗口密采样**（手臂大幅运动→给腕部相机制造基线，正是 SfM 需要的）：

- **A·右腕单相机 20 帧扫掠(t160–274,stride6)**：相机轨迹变得**平滑连贯**（中心 origin→(-0.45,+0.31,+0.50)抓取→回(+0.08,+0.20,+0.11)，std~0.19）——**单帧拿不到的 egomotion，时序能恢复**；点云比单帧成形。但 depth 仍在 **t208–232 极近特写抓取段塌成 0.75–1.13**、之后回升~5 → 塌陷跟"该帧本身无结构"走，不是帧数问题。
- **B·三相机紧窗口 18 帧(t180–230,6时刻×3)**：每相机 6 个时刻被钉到**稳定的单一位置**（左≈origin、env≈+0.87x、右≈+0.3x），**跨相机布局跨窗一致**；融合云出现**主导桌面平面+布料+夹爪**，比裸三元组明显成形。但 left_wrist 深度钉在~10 天花板（退化）、right_wrist 后段仍塌。

**修正结论**：原"融合证伪"应**软化为**——"**裸 3 同步视图太弱；时序窗口能改善相机轨迹与融合云成形度**"。但 ① 融合**正确性**（跨相机点是否落到同一桌面）尚未验证，目测成形可能由 env 单路好深度主导；② 结构性塌陷（极近特写无结构帧）与 up-to-scale、cloth OOD 仍在，帧数救不了。→ 这反而打开一个之前被低估的配置:**喂短时序 clip 而非孤立帧**，值得更严的"跨相机一致性"检验。产物 `seqA_rwrist/`、`seqB_fuse/`，脚本 `vggt_seq.py`。

**产物**：`work_triplet_qz4_ep0001/vggt_t*/`（`triplet_*.glb` 点云、`*.npz` 内外参+深度、`preview.png`、`env_only.png`）。脚本：`vggt_triplet.py`（lance三元组→VGGT→glb/npz）、`render_pointcloud.py`、`render_env_only.py`；抽帧复用 `lance_extract_cams.py`（Scribe 环境）。

**结论与转向**：放弃"融合三目度量重建"（无标定+低共视，物理不可达）。可用信号 = **逐相机相对深度 + 内参 + 自洽点云**，以 **env 第三人称为 3D 锚**。→ 由此引出新问题：**VGGT-Ω 更该用在数据链路（QC/优化）而非策略输入？** 见 §5.7。

## 5.7 VGGT-Ω 用于 VLA 数据链路（QC / 优化）——Claude × Codex 联合研判（2026-06-22）

**两边独立分析高度一致**。核心共识：VGGT-Ω 在数据侧的正确定位 = **单相机（env 优先）、几何接地的 QC 弱信号 oracle**，不是度量重建层、不是接触估计器、不是多相机融合引擎（§5.6 已证伪）。

**关键战略分界（决定能做什么）**：
- **检测/QC 半边 = 可行（研究态 amber）**：不灌进训练，只做数据健康诊断 / 失败定位。
- **优化半边（过滤/重加权/课程/蒸馏）= 大多被 NC 许可堵死（red）**：任何让 VGGT 输出决定"训哪些数据 / 怎么加权 / 课程 / 辅助监督"的路径，触及商用训练即违 FAIR-NC。除非先解授权，"优化"这半边只能停在 noncommercial 研究。

**信号排序（价值×可行，最防御性在前）**：

| # | 信号 | 输入 | VGGT 独有价值 | NC 风险 | 证伪测试 |
|---|---|---|---|---|---|
| 1 | **env 逐 episode 几何 QC 分**（depth_conf + 桌面/布/夹爪相对深度连贯 + 时序稳定） | env | RGB 看着正常但几何塌陷也能抓 | 诊断 amber / 进训练 red | 盲标几何可用性，须胜 2D 糊/曝光/嵌入基线 |
| 2 | **腕部"无用视角"检测**（低 conf / 近平面塌陷 / 局部几何不连贯） | wrist | 锐利 RGB 但几何无用（贴布/被夹爪挡） | amber/red | 对人工"该腕视角对状态估计有用吗"标签 |
| 3 | **env 静止相机漂移/采集异常**（预测内外参跨帧应近常量） | env | 暴露几何不稳，非外观变化 | amber | 注入已知 crop/缩放/机位扰动能否分出 |
| 4 | env 时序深度不一致（小 RGB 运动却深度突变） | env | 2D 帧差没有的相对 3D 一致性通道 | red/amber | 须把"丢帧/损坏"和"真实布料运动"分开 |
| 5 | register 嵌入聚类去重/覆盖 | env | 可能几何感知分组 | amber/red | 须胜 DINO/CLIP 2D 嵌入 |
| 6–9 | 几何课程 / 弱接触高度 / fold-stage 弱标 / **深度蒸馏** | — | 弱 3D 难度轴 / 相对 z 序 | **多为 red** | 须 rollout 成功率提升，非训练 loss |
| 10 | 多相机融合 QC | 全 | — | — | **已证伪**（本设置错工具） |

**两边都强调的红线**：① 任何 VGGT 特有几何信号，先和便宜 2D 基线（Laplacian/光流/DINO/CLIP）对比，赢了才算有增量；② up-to-scale → 无绝对接触高度；③ 衣物 OOD → 须在 cloth 状态上专门验证，不能因刚体场景能跑就假设可靠；④ 时序无保证 → "坏数据"vs"模型抖动"会混淆，用稳健统计+阈值。

**最该先做的一件事**：**#1 env 逐 episode 几何 QC 分**（研究态、不进训练 → 规避 NC）。最便宜、单相机、锚定已验证的"env 单视可用"，能立刻产出"数据集体检"价值。参照 **Robo3R**(2602.10101) / VGGT-SLAM 2.0 / VGGT-Edit 的 VGGT-后处理思路。

## 6. 风险与开放问题

1. **无 cloth/contact 基准 —— 最大证据缺口**。深度/跟踪四组模型**没有一个**在夹爪接触点/可变形衣物上报过量化结果；SpatialTracker v1 的 ARAP 刚性先验**与衣物相悖**；深度偏差恰在接触边界最大。**必须在你自己的衣物 episode 上实测**。
2. **相对深度两未知（scale + shift）**：单 RANSAC 平面只解一个 → **必须**配度量模型或已知真实尺寸，否则只是"内部一致"而非伪度量。
3. **低纹理衣物同时破坏深度与平面 inlier**：视频深度与尺度锚定两级同时退化。
4. **时序一致是软约束、遮挡是失败模式**：抓取时夹爪点反复被衣物遮挡，**2D tracker 的遮挡处理是关键路径**，再获取误差直接传进 3D。
5. **depth 当输入对 RGB 预训练 VLA 收益未证**：路线 3 必须靠消融（rollout 成功率，非训练 loss）定夺。
6. **接触点定义**：glyph 点是夹爪尖 / TCP / 衣物接触点？不同来源对齐方式不同，影响抬升与监督语义。
7. **代码归属/接缝**：生成器代码不在本机；Scribe 是可视化层，核心计算可能落在同事 pipeline / 一个新模块。本分支先承载**计划 + 原型**，落地仓库待定。

---

## 7. 下一步决策点（留给需求方）

1. **主轴路线**：1（MVP）/ 2（核心，推荐）/ 3（模型导向）—— 建议 1 先打通链路，2 为核心，3 留作下游消融。
2. **数据与规模**：先在哪几个 episode/数据集上做 smoke？衣物折叠 + 双臂。
3. **是否补标定/EE**：决定能否从"相对 3D"升到"度量 3D"（升级位）。
4. **落地仓库**：本 `dev/spatial`（Scribe）做原型，还是并入同事 `sam3_annotation_fold_laundry` 流水线。

---

## 附录：核实过的引用清单

**可视化动作引导**：PIVOT (ICML 2024, 2402.07872)・MOKA (RSS 2024, 2403.03174)・VoxPoser (CoRL 2023, 2307.05973)・RoboPoint (CoRL 2024, 2406.10721)・ReKep (CoRL 2024, 2409.01652)・SuSIE (ICLR 2024, 2310.10639)・RT-Trajectory (ICLR 2024, 2311.01977)・ATM (RSS 2024, 2401.00025)・Track2Act (ECCV 2024, 2405.01527)・Im2Flow2Act/Flow-as-Interface (CoRL 2024, 2407.15208)・General Flow (CoRL 2024, 2401.11439)・AVDC (ICLR 2024, 2310.08576)・TraceVLA (ICLR 2025, 2412.10345)・Magma (CVPR 2025, 2502.13130)・MolmoAct (preprint 2508.07917)・AimBot (CoRL 2025, 2508.08113)・HAMSTER (ICLR 2025, 2502.05485)・RoboBrain (CVPR 2025, 2502.21257)・ECoT (CoRL 2024, 2407.08693)。

**单目/视频深度**：Depth Anything (CVPR 2024)・Depth Anything V2 (NeurIPS 2024)・UniDepth v1 (CVPR 2024, 2403.18913)・UniDepth v2 (2502.20110)・Depth Pro (ICLR 2025)・Metric3D (ICCV 2023)・Metric3D v2 (TPAMI, 2404.15506)・Marigold (CVPR 2024 Oral)・MoGe (CVPR 2025) / MoGe-2 (2507.02546)・DUSt3R (CVPR 2024) / MASt3R (ECCV 2024)・Video Depth Anything (CVPR 2025)・DepthCrafter (CVPR 2025 Highlight)・ChronoDepth (CVPR 2025)・NVDS (ICCV 2023) / NVDS+ (TPAMI 2024)・CUT3R (CVPR 2025)・MonST3R (ICLR 2025)・Align3R (CVPR 2025 Highlight)。

**2D/3D 点跟踪**：TAP-Vid (NeurIPS 2022 D&B)・TAPIR (ICCV 2023)・CoTracker (ECCV 2024) / CoTracker3 (2410.11831)・BootsTAP/BootsTAPIR (ACCV 2024, 2402.00847)・PIPs (ECCV 2022) / PIPs++ (ICCV 2023)・Track-On (ICLR 2025)・TAPVid-3D (NeurIPS 2024 D&B)・SpatialTracker (CVPR 2024) / SpatialTracker V2 (ICCV 2025)・SceneTracker (TPAMI 2025)・TAPIP3D (2504.14717)・DELTA (ICLR 2025)・DOT (CVPR 2024)・Seurat (CVPR 2025 Highlight)。

**尺度锚定**：MonoPlane (2411.01226)・RSA (2410.02924)・Plane-geometry VO scale (2101.05995)・Ground-plane abs scale (1903.00912)。

**深度对策略是否有用**：DP3 (RSS 2024)・Point Cloud Matters/OBSBench (NeurIPS 2024 D&B)・SpatialVLA (RSS 2025, 2501.15830)・DepthVLA (2025)・PointVLA (2503.07511)・Act3D/RVT/RVT-2 (CoRL 2023 / RSS 2024)。

> 核实保留项（仅 arXiv、同行评审会议未定 或 一作姓名未核）：UniDepth v2 / MoGe-2 / CoTracker3 / TAPIP3D / SpatialTracker V2 是否需内参 / MolmoAct / DepthVLA 等；详见调研原文。**最大缺口：四组深度/跟踪模型均无可变形衣物/接触点的量化评测。**
