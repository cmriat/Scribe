#!/usr/bin/env bash
set -euo pipefail

# =====================================================================
# Scribe —— 直接从 BOS 可视化 Lance 数据集（landing 模式）
# BOS_PREFIX 指向放着数据集的 BOS 目录前缀，该前缀下的每个 <name>.lance /
# 含 episode_*.lance 的子目录都会出现在登录页。前缀与 endpoint 都写在本地
# 凭据文件里（见下），不进仓库；临时换前缀：BOS_PREFIX=bos://<bucket>/<path>/ pixi run serve
# =====================================================================
# 命令行传入的前缀优先于凭据文件里的
BOS_PREFIX_FROM_SHELL="${BOS_PREFIX:-}"

# ---- 路径（加载凭据文件需要，提前定义）----
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
PROJECT_ROOT="${SCRIPT_DIR}/.."

# ---- BOS / S3 凭据与地址 ----
# Lance 的 object_store 把 bos:// 当 s3:// 直读，凭据走标准 AWS_* 变量。
# AK/SK、endpoint、区域和默认前缀只保存在本地文件 ${PROJECT_ROOT}/.secrets/bos_credentials.env：
#   - 内容（每行一个）：export AWS_ACCESS_KEY_ID=... / export AWS_SECRET_ACCESS_KEY=... /
#     export AWS_ENDPOINT_URL=https://... / export AWS_DEFAULT_REGION=... / export BOS_PREFIX=bos://.../
#   - 该文件已加入 .gitignore 且 chmod 600，禁止提交；AI 助手不得读取/打印其内容。
#   - 需要换位置时，用环境变量 SCRIBE_BOS_ENV_FILE 指定另一个路径。
# 文件不存在时，沿用原先在 shell 里 export AWS_* 的方式。
BOS_ENV_FILE="${SCRIBE_BOS_ENV_FILE:-${PROJECT_ROOT}/.secrets/bos_credentials.env}"
if [[ -f "${BOS_ENV_FILE}" ]]; then
  # set -a：即使文件里没写 export，变量也会传递给子进程
  set -a
  # shellcheck source=/dev/null
  source "${BOS_ENV_FILE}"
  set +a
else
  echo "[run_bos.sh] 提示: 未找到凭据文件 ${BOS_ENV_FILE}，将沿用当前 shell 的 AWS_* 环境变量。" >&2
fi
BOS_PREFIX="${BOS_PREFIX_FROM_SHELL:-${BOS_PREFIX:-}}"
missing=()
for var in BOS_PREFIX AWS_ENDPOINT_URL AWS_DEFAULT_REGION; do
  [[ -n "${!var:-}" ]] || missing+=("${var}")
done
if (( ${#missing[@]} )); then
  echo "[run_bos.sh] 缺少 ${missing[*]}。请在 ${BOS_ENV_FILE} 里补上（或先在 shell 里 export），例如：" >&2
  echo "            export AWS_ENDPOINT_URL=https://<endpoint>" >&2
  echo "            export AWS_DEFAULT_REGION=<region>" >&2
  echo "            export BOS_PREFIX=bos://<bucket>/<path>/" >&2
  exit 1
fi
export AWS_ENDPOINT_URL AWS_DEFAULT_REGION

# ---- BOS 直连，不走 http(s)_proxy ----
# BOS 在内网可直连（~35ms/请求）；经本机代理每个请求要 1-2s，Lance 读 GOP blob
# 是大量小请求，会慢几十倍，表现为点进数据集后"卡死"。
BOS_HOST="${AWS_ENDPOINT_URL#*://}"
BOS_HOST="${BOS_HOST%%[:/]*}"
export NO_PROXY="${NO_PROXY:+${NO_PROXY},}${BOS_HOST}"
export no_proxy="${no_proxy:+${no_proxy},}${BOS_HOST}"

# ---- 其余一般不用改 ----
OUTPUT_DIR="${PROJECT_ROOT}/.visualizer_runtime"
HF_HOME="${PROJECT_ROOT}/.hf_cache"
HF_DATASETS_CACHE="${HF_HOME}/datasets"

PORT="${PORT:-9016}"
HOST="${HOST:-0.0.0.0}"
ARM3D="${ARM3D:-false}"                 # true=显示 3D 机械臂面板
AUTOSAVE_INTERVAL_S="${AUTOSAVE_INTERVAL_S:-60}"  # 标注后台回写 BOS 的间隔(秒)

# Lance 视频按需 materialize 的开关（含义见 run.sh）
LANCE_PREENCODE_ALL="${LANCE_PREENCODE_ALL:-false}"
LANCE_PRELOAD_NEXT="${LANCE_PRELOAD_NEXT:-true}"
LANCE_VIDEO_WORKERS="${LANCE_VIDEO_WORKERS:-3}"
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

if [[ -z "${AWS_ACCESS_KEY_ID:-}" || -z "${AWS_SECRET_ACCESS_KEY:-}" ]]; then
  echo "[run_bos.sh] 警告: 未读到 AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY。" >&2
  echo "            请把 BOS AK/SK 写入 ${BOS_ENV_FILE}，或先在自己的 shell 里 export。" >&2
fi

# 优先用 pixi env 里的 python
PY="${PROJECT_ROOT}/.pixi/envs/default/bin/python"
if [[ ! -x "${PY}" ]]; then
  PY="python"
fi

echo "[run_bos.sh] bos-prefix : ${BOS_PREFIX}"
echo "[run_bos.sh] endpoint   : ${AWS_ENDPOINT_URL}"
echo "[run_bos.sh] serving    : http://${HOST}:${PORT}/"
echo "[run_bos.sh] arm3d      : ${ARM3D}"
echo "[run_bos.sh] lance      : preencode_all=${LANCE_PREENCODE_ALL}, preload_next=${LANCE_PRELOAD_NEXT}, video_workers=${LANCE_VIDEO_WORKERS}, video_policy=${LANCE_VIDEO_POLICY}"
echo "[run_bos.sh] video      : mode=${SCRIBE_VIDEO_MODE}, segment_cache=${SCRIBE_SEGMENT_CACHE_GB}GB"

exec "${PY}" -m scribe \
      --bos-prefix "${BOS_PREFIX}" \
      --output-dir "${OUTPUT_DIR}" \
      --host "${HOST}" \
      --port "${PORT}" \
      --autosave-interval-s "${AUTOSAVE_INTERVAL_S}" \
      --3darm "${ARM3D}"
