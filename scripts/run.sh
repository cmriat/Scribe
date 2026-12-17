#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
PROJECT_ROOT="${SCRIPT_DIR}/.."
OUTPUT_DIR="${PROJECT_ROOT}/.visualizer_runtime"
HF_HOME="${PROJECT_ROOT}/.hf_cache"
HF_DATASETS_CACHE="${HF_HOME}/datasets"

# ---- 可改参数 ----
# 必填：LeRobot v2.1 目录、单个 .lance，或包含 episode_*.lance 的目录。
#   DATASET_ROOT=/path/to/dataset bash scripts/run.sh
DATASET_ROOT="${DATASET_ROOT:-}"
if [[ -z "${DATASET_ROOT}" ]]; then
  echo "[run.sh] 请指定数据集: DATASET_ROOT=/path/to/dataset bash scripts/run.sh" >&2
  exit 1
fi
# 页面上显示的数据集名，默认取目录名
REPO_ID="${REPO_ID:-local}"
PORT="${PORT:-9006}"
HOST="${HOST:-0.0.0.0}"
# ARM3D=true  -> 显示 3D 机械臂
# ARM3D=false -> 关闭 3D 机械臂面板
ARM3D="${ARM3D:-false}"
# Lance 视频默认按需 materialize，不在启动时全量扫完整数据集。
LANCE_PREENCODE_ALL="${LANCE_PREENCODE_ALL:-true}"
LANCE_PRELOAD_NEXT="${LANCE_PRELOAD_NEXT:-true}"
LANCE_VIDEO_WORKERS="${LANCE_VIDEO_WORKERS:-3}"
# Video materialization policy for Lance datasets:
#   copy     — `-c:v copy` remux (fast, preserves source bitrate). Default.
#   reencode — libx264 -preset fast -crf 23, with ffprobe frame-count
#              assertion before publish. Falls back to copy on validation
#              failure. ~7-20× smaller MP4s when source was recorded with
#              `speed-preset=ultrafast`. Recommended for HIL data review.
LANCE_VIDEO_POLICY="${LANCE_VIDEO_POLICY:-reencode}"
# 视频下发方式：
#   stream (默认) — 按 GOP 分段按需下发，打开 episode 不用等整集视频生成。
#   mp4           — 旧方式：先生成整集 MP4 再打开（LANCE_PREENCODE_ALL / PRELOAD_NEXT / VIDEO_WORKERS 只对它生效）。
SCRIBE_VIDEO_MODE="${SCRIBE_VIDEO_MODE:-stream}"
# stream + reencode 的分段磁盘缓存上限 (GB)，超出后自动删除最久未用的分段。
SCRIBE_SEGMENT_CACHE_GB="${SCRIBE_SEGMENT_CACHE_GB:-20}"

mkdir -p "${OUTPUT_DIR}" "${HF_DATASETS_CACHE}"
export HF_HOME HF_DATASETS_CACHE LANCE_PREENCODE_ALL LANCE_PRELOAD_NEXT LANCE_VIDEO_WORKERS LANCE_VIDEO_POLICY
export SCRIBE_VIDEO_MODE SCRIBE_SEGMENT_CACHE_GB
export PYTHONPATH="${PROJECT_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"

cd "${PROJECT_ROOT}"

# 优先使用 pixi env 里的 python，避免系统 python 没装依赖
PY="${PROJECT_ROOT}/.pixi/envs/default/bin/python"
if [[ ! -x "${PY}" ]]; then
  PY="python"
fi

echo "[run.sh] dataset : ${DATASET_ROOT}"
echo "[run.sh] repo-id : ${REPO_ID}"
echo "[run.sh] serving : http://${HOST}:${PORT}/"
echo "[run.sh] arm3d   : ${ARM3D}"
echo "[run.sh] lance   : preencode_all=${LANCE_PREENCODE_ALL}, preload_next=${LANCE_PRELOAD_NEXT}, video_workers=${LANCE_VIDEO_WORKERS}, video_policy=${LANCE_VIDEO_POLICY}"
echo "[run.sh] video      : mode=${SCRIBE_VIDEO_MODE}, segment_cache=${SCRIBE_SEGMENT_CACHE_GB}GB"

exec "${PY}" -m scribe \
      --root "${DATASET_ROOT}" \
      --repo-id "${REPO_ID}" \
      --output-dir "${OUTPUT_DIR}" \
      --host "${HOST}" \
      --port "${PORT}" \
      --3darm "${ARM3D}"
