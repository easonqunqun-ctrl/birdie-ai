#!/bin/bash
# 双击运行。只在临时副本中安装依赖、生成素材、运行测试。
set -u -o pipefail
umask 077
if [ "${GOLF_CLEAN_PID:-}" != "$$" ]; then
  exec /usr/bin/env -i HOME="$HOME" LANG=en_US.UTF-8 GOLF_CLEAN_PID="$$" \
    PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$HOME/.local/bin:$HOME/Library/Python/3.9/bin:/Applications/Docker.app/Contents/Resources/bin" \
    /bin/bash "$0"
fi

ROOT=$(cd "$(dirname "$0")/.." && pwd -P) || exit 1
LOGDIR="$HOME/Library/Logs/领翼Golf"
if ! mkdir -p "$LOGDIR" 2>/dev/null || [ ! -w "$LOGDIR" ]; then
  LOGDIR=$(mktemp -d /tmp/golf-log.XXXXXXXX) || exit 1
fi
LOG="$LOGDIR/挥杆验收-$(date +%Y%m%d-%H%M%S)-$$.log"
: >"$LOG" || exit 1
exec > >(tee -a "$LOG") 2>&1
WORK=$(mktemp -d /tmp/golf-verify.XXXXXXXX) || exit 1
export DOCKER_HOST="unix://$HOME/.docker/run/docker.sock"
if ! mkdir -p "$HOME/.cache/uv" 2>/dev/null || [ ! -w "$HOME/.cache/uv" ]; then
  export UV_CACHE_DIR="$WORK/uv-cache"
fi
export UV_CONCURRENT_DOWNLOADS=4 UV_HTTP_TIMEOUT=60 UV_HTTP_RETRIES=1
export UV_NO_CONFIG=1 UV_NO_PROGRESS=1 PYTHONNOUSERSITE=1 MPLCONFIGDIR="$WORK/mpl"
export APP_ENV=local AI_ENGINE_DERIVED_ASSETS_ENABLED=false MINIO_ENDPOINT=http://127.0.0.1:1
export WECHAT_MOCK_LOGIN=true WECHAT_PAY_MOCK_MODE=true LLM_MOCK_MODE=true

cleanup() {
  local file id
  for file in "$WORK/postgres.cid" "$WORK/redis.cid"; do
    [ -s "$file" ] || continue
    id=$(cat "$file")
    if [[ $id =~ ^[0-9a-f]{64}$ ]]; then
      docker rm -fv "$id" >/dev/null || echo "请检查本次临时容器是否已清理：$id"
    fi
  done
  if [ -s "$WORK/network.id" ]; then
    id=$(cat "$WORK/network.id")
    if [[ $id =~ ^[0-9a-f]{64}$ ]]; then
      docker network rm "$id" >/dev/null || echo "请检查本次临时网络：$id"
    fi
  fi
  rm -rf -- "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP

fail() { echo "未完成：$*" >&2; exit 1; }
# 优先复用本机项目镜像里的 Linux 依赖。只挂临时副本，不进入现有容器。
runner() {
  if [ -z "$IMAGE" ]; then
    uv run --no-sync "$@"
    return
  fi
  local -a args
  args=(--rm --pull never --network "$TEST_NET" --workdir /check -v "$PWD:/check"
        --entrypoint uv -e PYTHONDONTWRITEBYTECODE=1 -e MPLCONFIGDIR=/tmp/mpl
        -e APP_ENV -e WECHAT_MOCK_LOGIN -e WECHAT_PAY_MOCK_MODE -e LLM_MOCK_MODE -e SWING_REPORT_DIR
        -e SENTRY_DSN= -e DATABASE_URL= -e REDIS_URL= -e REDIS_PASSWORD=
        -e AI_ENGINE_MOCK_MODE=false -e AI_ENGINE_DERIVED_ASSETS_ENABLED=false -e MINIO_ENDPOINT)
  if [ "$PROJECT" = ai_engine ]; then
    args+=(--platform linux/amd64)
  else
    args+=(-e POSTGRES_HOST -e POSTGRES_PORT -e POSTGRES_USER -e POSTGRES_PASSWORD
           -e POSTGRES_DB -e REDIS_HOST -e REDIS_PORT)
  fi
  if [ "$VENV" = /locked ]; then
    args+=(-v "$ROOT/$PROJECT/.venv:/locked:ro")
  fi
  docker run "${args[@]}" -e UV_PROJECT_ENVIRONMENT="$VENV" "$IMAGE" run --offline --no-sync "$@"
}

local_image() {
  local container="$1" candidate id
  shift
  id=$(docker container inspect --format '{{.Image}}' "$container" 2>/dev/null) || id=
  for candidate in "$id" "$@"; do
    [ -n "$candidate" ] || continue
    docker image inspect --format '{{.Id}}' "$candidate" 2>/dev/null && return 0
  done
  return 1
}

# 锁文件为临时副本，保持版本、下载路径和 SHA-256，失败时更换文件源。
sync_native() {
  local origin
  cp uv.lock uv.lock.original
  for origin in files.pythonhosted.org mirrors.aliyun.com/pypi pypi.tuna.tsinghua.edu.cn; do
    echo "准备 $PROJECT 的独立 Mac 环境，下载源 $origin"
    sed -e "s|https://pypi.tuna.tsinghua.edu.cn/packages/|https://$origin/packages/|g" \
        -e "s|https://files.pythonhosted.org/packages/|https://$origin/packages/|g" \
        uv.lock.original >uv.lock
    # 测试不需要静态分析器以及 mypy 专用的依赖。
    if uv sync --frozen --group dev --no-install-project --python 3.12 \
        --no-install-package ruff --no-install-package mypy --no-install-package librt; then
      return 0
    fi
  done
  fail "$PROJECT 依赖安装失败，详情见上方下载日志。"
}

prepare() {
  PROJECT="$1"
  shift
  mkdir "$WORK/$PROJECT"
  cd "$ROOT/$PROJECT"
  rsync -rt --exclude '__pycache__' --exclude '.env*' --exclude '.venv' \
    app tests README.md uv.lock pyproject.toml "$@" "$WORK/$PROJECT/"
  cd "$WORK/$PROJECT"
  TEST_NET=none
  IMAGE=
  local probe
  if [ "$PROJECT" = ai_engine ]; then
    IMAGE=$(local_image xiaoniao-ai-engine xiaoniao-ai_engine xiaoniao-ai-engine) || IMAGE=
    probe='import cv2, mediapipe as mp, pyarrow.parquet, shutil; assert mp.__version__ == "0.10.14"; print(mp.solutions.pose.Pose, cv2.__version__); assert shutil.which("ffmpeg") and shutil.which("ffprobe")'
  else
    IMAGE=$(local_image xiaoniao-backend xiaoniao-backend xiaoniao-celery-worker) || IMAGE=
    probe='import asyncpg, psycopg2, alembic, greenlet, sqlalchemy, redis, celery, reportlab'
  fi
  probe="import app, pathlib, pytest, pytest_asyncio; assert pathlib.Path(app.__file__).resolve().parent == pathlib.Path.cwd() / 'app'; $probe"
  if [ -n "$IMAGE" ]; then
    echo "检查本机 $PROJECT 镜像和依赖…"
    for VENV in /app/.venv /locked; do
      if [ "$VENV" = /locked ] && [ ! -f "$ROOT/$PROJECT/.venv/pyvenv.cfg" ]; then continue; fi
      if runner python -c "$probe"; then
        echo "使用已有 $PROJECT 镜像与当前代码的独立副本，依赖位于 ${VENV}。"
        return 0
      fi
    done
    echo "镜像依赖不匹配，改用独立 Mac 环境。"
    IMAGE=
  fi
  export UV_PROJECT_ENVIRONMENT="$PWD/.venv"
  sync_native
  runner python -c "$probe" || fail "$PROJECT 原生依赖无法加载。"
}

# pytest 对全部跳过也可能返回 0。核实必测文件确实运行，只豁免两种明确的非必需场景。
check_results() {
  python3.12 - "$@" <<'PY'
from pathlib import Path
import os
import sys
import xml.etree.ElementTree as ET

xml, *required = sys.argv[1:]
cases = ET.parse(xml).findall(".//testcase")
passed = set()
timing_cases = set()
report_cases = set()
for case in cases:
    name = case.get("name", "")
    module = case.get("classname", "").split(".")
    skip = case.find("skipped")
    if case.find("failure") is not None or case.find("error") is not None:
        sys.exit(f"用例未通过：{name}")
    if skip is not None:
        reason = skip.get("message", "")
        if name == "test_produce_derived_assets_uploads_to_minio" and (
            "MinIO" in reason or "storage disabled" in reason
        ):
            print("未验证对象存储上传，本次不发送视频。")
            continue
        if name.startswith("test_ac_b1_face_on_repeatability_cv[") and "缺 fixture" in reason:
            print("未验证三次连拍重复性，额外样片不齐。")
            continue
        sys.exit(f"必测项被跳过：{name}，{reason}")
    passed.update(module)
    if "test_swing_video_timing" in module:
        timing_cases.add(name)
    if "test_swing_evidence_db" in module and name.startswith("test_real_video_round_trip["):
        report_cases.add(name)
for path in required:
    if Path(path).stem not in passed:
        sys.exit(f"没有执行必测文件：{path}")
if "test_swing_video_timing" in passed and len(timing_cases) < 2:
    sys.exit("正面与侧面实拍时序必须全部通过。")
if "test_swing_evidence_db" in passed and os.getenv("SWING_REPORT_DIR"):
    if len(report_cases) != 2:
        sys.exit("缺少正面或侧面实拍结果的数据库读写验收。")
    print("两段实拍的 V2 响应已通过入库与报告读回核对。")
PY
}

engine() (
  set -e
  echo "【1/2】挥杆引擎及正面、侧面实拍视频"
  for tool in ffmpeg ffprobe; do command -v "$tool" >/dev/null || fail "找不到 ${tool}，请检查 ffmpeg 安装。"; done
  prepare ai_engine scripts
  export AI_ENGINE_MOCK_MODE=false
  for video in face_on_iron_01.mp4 dtl_iron_01.mp4; do
    [ -s "tests/fixtures/real/$video" ] || fail "缺少真实样片 ai_engine/tests/fixtures/real/$video"
    ffprobe -v error -select_streams v:0 -show_entries stream=codec_name "tests/fixtures/real/$video" ||
      fail "无法读取样片 $video"
  done
  for clip in blackscreen noise no_person too_short bouncing_box; do
    if [ ! -s "tests/fixtures/synthetic/$clip.mp4" ]; then
      /bin/bash tests/fixtures/generate_synthetic.sh || fail "合成视频生成失败，请检查 ffmpeg。"
      break
    fi
  done
  timing=tests/test_swing_video_timing.py
  [ -s "$timing" ] || fail "缺少 $timing"
  export SWING_REPORT_DIR=swing-reports
  mkdir "$SWING_REPORT_DIR"
  echo "运行全部引擎测试，包含真实挥杆时序验证…"
  runner python -m pytest -q -rs --tb=short --capture=tee-sys --junitxml=engine.xml tests ||
    fail "引擎回归未通过，请查看失败用例。"
  check_results engine.xml "$timing" tests/test_rotation_regression_real.py
  for view in face_on down_the_line; do
    [ -s "$SWING_REPORT_DIR/$view.json" ] || fail "缺少本次实拍报告 $view"
  done
)

local_port() {
  local addr
  addr=$(docker port "$1" "$2/tcp") || return 1
  [[ $addr =~ ^127\.0\.0\.1:[0-9]+$ ]] || return 1
  echo "${addr##*:}"
}

backend() (
  set -e
  echo "【2/2】临时 PostgreSQL 16、Redis 7 与报告读写"
  command -v docker >/dev/null || fail "找不到 Docker Desktop，请先安装并启动。"
  if ! docker_status=$(docker info 2>&1); then
    case "$docker_status" in
      *"permission denied"*|*"operation not permitted"*) fail "当前会话无法访问 Docker，请在本机访达中运行验收脚本。" ;;
    esac
    echo "正在等待本机 Docker Desktop 启动…"
    open -g -a Docker || fail "请先打开 Docker Desktop。"
    for ((i=0; i<45; i++)); do docker info >/dev/null 2>&1 && break; sleep 2; done
    docker info >/dev/null 2>&1 || fail "无法连接本机 Docker Desktop，请确认启动完成后重试。"
  fi
  prepare backend alembic alembic.ini
  export POSTGRES_HOST=127.0.0.1 REDIS_HOST=127.0.0.1 POSTGRES_USER=golf_test POSTGRES_DB=golf_test
  POSTGRES_PASSWORD=$(uuidgen)
  export POSTGRES_PASSWORD
  pg_image=postgres:16-alpine
  rd_image=redis:7-alpine
  if ! docker image inspect "$pg_image" >/dev/null 2>&1 && docker image inspect postgres:16 >/dev/null 2>&1; then
    pg_image=postgres:16
  fi
  if ! docker image inspect "$rd_image" >/dev/null 2>&1 && docker image inspect redis:7 >/dev/null 2>&1; then
    rd_image=redis:7
  fi
  pg_args=(-p 127.0.0.1::5432)
  rd_args=(-p 127.0.0.1::6379)
  if [ -n "$IMAGE" ]; then
    # 仅本次验证的三个临时容器互通，无对外端口。
    docker network create --internal "golf-verify-$(uuidgen)" > "$WORK/network.id" || fail "无法创建隔离网络。"
    TEST_NET=$(cat "$WORK/network.id")
    [[ $TEST_NET =~ ^[0-9a-f]{64}$ ]] || fail "网络标识无效。"
    pg_args=(--network "$TEST_NET" --network-alias verify-postgres)
    rd_args=(--network "$TEST_NET" --network-alias verify-redis)
  fi
  pg=$(docker run -d --rm --cidfile "$WORK/postgres.cid" "${pg_args[@]}" \
    -e POSTGRES_USER -e POSTGRES_DB -e POSTGRES_PASSWORD "$pg_image") ||
    fail "无法启动临时 PostgreSQL 16，请检查 Docker 及镜像下载。"
  rd=$(docker run -d --rm --cidfile "$WORK/redis.cid" "${rd_args[@]}" "$rd_image") ||
    fail "无法启动临时 Redis 7，请检查 Docker 及镜像下载。"
  if [ -n "$IMAGE" ]; then
    export POSTGRES_HOST=verify-postgres REDIS_HOST=verify-redis
    POSTGRES_PORT=5432
    REDIS_PORT=6379
  else
    POSTGRES_PORT=$(local_port "$pg" 5432) || fail "未获得本机临时 PostgreSQL 端口。"
    REDIS_PORT=$(local_port "$rd" 6379) || fail "未获得本机临时 Redis 端口。"
  fi
  export POSTGRES_PORT REDIS_PORT
  for ((i=0; i<60; i++)); do
    if docker exec "$pg" pg_isready -q -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" &&
       docker exec "$rd" redis-cli ping | grep -qx PONG; then break; fi
    sleep 1
  done
  [ "$i" -lt 60 ] || fail "临时数据库或缓存未就绪。"
  runner python -m alembic upgrade head || fail "临时数据库迁移失败。"
  files=(tests/test_{swing_evidence_db,report_measurements,issue_visibility,pro_match_service,pro_pgc_service,course_assessment_service}.py)
  selection="not test_real_video_round_trip"
  if [ "$engine_rc" -eq 0 ]; then
    # 两个容器只交换本次生成的响应，不把视频和引擎依赖挂入后端。
    export SWING_REPORT_DIR=swing-reports
    mkdir "$SWING_REPORT_DIR"
    cp "$WORK/ai_engine/$SWING_REPORT_DIR/"{face_on,down_the_line}.json "$SWING_REPORT_DIR/"
    selection=""
  else
    echo "本次引擎验收失败，后端仅复核固定响应，实拍入库未通过。"
  fi
  runner python -m pytest -q -rs --tb=short --junitxml=backend.xml -k "$selection" "${files[@]}" ||
    fail "后端读写或报告回归未通过，请查看失败用例。"
  check_results backend.xml "${files[@]}"
)

echo "领翼 Golf 本机验收 v2。优先使用本机镜像，样片仅在本机处理。"
echo "日志：$LOG"
for tool in uv python3.12 rsync; do command -v "$tool" >/dev/null || fail "未找到 ${tool}，请确认本机已安装。"; done
# 两项独立执行，第一项失败时继续第二项。
engine
engine_rc=$?
backend
backend_rc=$?
echo
if [ "$engine_rc" -eq 0 ]; then echo "挥杆引擎必测项通过"; else echo "挥杆引擎未通过"; fi
if [ "$backend_rc" -eq 0 ]; then echo "后端必测项通过"; else echo "后端未通过"; fi
echo "详细日志：$LOG"
exit $((engine_rc != 0 || backend_rc != 0))
