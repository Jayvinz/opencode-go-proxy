# ============================================================
#  opencode-go-proxy 一键启动 (macOS / Linux)
#
#  用法:
#    ./scripts/start.sh
#
#  首次使用先设置上游 API Key:
#     export OPENCODE_API_KEYS=oc_sk_xxx   (或 OPENCODE_API_KEY=oc_sk_xxx)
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

# 上游 key 只在服务端 (客户端不能自带)。没配也能启动, 但每个 /v1 请求都会 503。
if [ -z "${OPENCODE_API_KEY:-}" ] && [ -z "${OPENCODE_API_KEYS:-}" ]; then
    echo "[info] 未设置 OPENCODE_API_KEYS / OPENCODE_API_KEY"
    echo "[info]   /v1 请求会返回 503, 请先在 .env 里配置上游 key"
fi

# 配了上游 key 又对外开放时, 提醒一句 —— 否则等于把自己的额度送给整个网段。
if { [ -n "${OPENCODE_API_KEY:-}" ] || [ -n "${OPENCODE_API_KEYS:-}" ]; } \
   && [ -z "${PROXY_ACCESS_KEYS:-}" ]; then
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
