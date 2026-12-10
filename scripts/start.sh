# ============================================================
#  opencode-go-proxy 一键启动 (macOS / Linux)
#
#  用法:
#    ./scripts/start.sh
#
#  首次使用先设置 API Key:
#    export OPENCODE_API_KEY=oc_sk_xxx
#  或写进项目根目录的 .env 文件 (已默认为 git 忽略)
# ============================================================
set -eu

cd "$(dirname "$0")/.."

# 自动读取 .env, 省得每次 export
if [ -f .env ]; then
    # 只取 KEY=VALUE 形式, 忽略注释与空行
    while IFS='=' read -r k v; do
        case "$k" in
            ''|\#*) continue ;;
        esac
        # 去掉可能存在的引号
        v=$(printf '%s' "$v" | sed -e 's/^["'\'']//' -e 's/["'\'']$//')
        export "$k=$v"
    done < .env
fi

# 选一个可用的 python
PY=""
for c in python3 python; do
    if command -v "$c" >/dev/null 2>&1; then
        PY="$c"
        break
    fi
done
if [ -z "$PY" ]; then
    echo "错误: 找不到 python3, 请先安装 Python 3.8 或更高版本" >&2
    exit 1
fi

# OPENCODE_API_KEY 是可选的: 不配也能跑, 此时完全依赖下游自带 key。
if [ -z "${OPENCODE_API_KEY:-}" ]; then
    echo "[info] 未设置 OPENCODE_API_KEY, 仅接受下游自带 Key"
    if [ -n "${PROXY_ACCESS_KEYS:-}" ]; then
        echo "[info]   上游 key 走 X-Upstream-Key 请求头"
    else
        echo "[info]   客户端需发送 Authorization: Bearer <key>"
    fi
fi

# 配了默认 key 又对外开放时, 提醒一句 —— 否则等于把自己的额度送给整个网段。
if [ -n "${OPENCODE_API_KEY:-}" ] && [ -z "${PROXY_ACCESS_KEYS:-}" ]; then
    echo "[info] 提示: 未启用下游访问鉴权 (PROXY_ACCESS_KEYS)"
    echo "[info]   仅本机使用没问题; 若要对外开放, 建议设置 PROXY_ACCESS_KEYS"
fi

# 45104 是刻意选的冷门端口 (8000/8080/8787 之类常被别的工具占着)。
# HOST 默认只绑本机; 改成 0.0.0.0 前请先配 PROXY_ACCESS_KEYS。
exec "$PY" proxy.py \
    --port "${PORT:-45104}" \
    --host "${HOST:-127.0.0.1}" \
    --log-file "${PROXY_LOG:-cache.log}" \
    "$@"
