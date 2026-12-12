"""缓存 miss 归因: 从 cache.log + metrics.db 出"为什么 miss、代价多大"的报表。

与 analyze_cache.py 的分工:
  analyze_cache.py   只读库, 回答"有多糟" —— 缓存破坏 / 持续 miss / 首轮
  audit_cache_miss   读日志+库, 回答"为什么" —— 谁改写了前缀, 以及代价排名

日志里那条结论行本来就写了分叉位置和该条消息的开头几十个字符, 那才是定位
"客户端又往历史中间塞了什么"的唯一线索; 库里只有数字, 看不出原因。

用法:
  python scripts/audit_cache_miss.py                     # 全量
  python scripts/audit_cache_miss.py --days 2 --top 10
  python scripts/audit_cache_miss.py --log cache.log --db metrics.db

口径:
  浪费 token = prompt - cached, 即本轮按原价重读的部分。
  占比 = 当天所有 MISS 的浪费 / 当天所有 prompt。1-2% 属正常噪声范围,
  真正要看的是"平均浪费"和"最贵几次"——它们集中在大上下文上。
"""
# PEP 585 注解在 3.8 上会直接报错, 靠这行推迟求值。
from __future__ import annotations

import argparse
import collections
import datetime
import pathlib
import re
import sqlite3
import time
import unicodedata

ROOT = pathlib.Path(__file__).resolve().parent.parent

# 例: 12-12 17:12:19 [CACHE] MISS! sid=ses_9691fc776f74 hit=  1.1% prompt=147871 ...
LINE = re.compile(
    r"^(\d\d-\d\d) (\d\d:\d\d:\d\d) \[CACHE\] (\S+)\s+sid=(\S+) "
    r"hit=\s*([\d.]+)% prompt=(\d+)\s+cached=(\d+)\s+msgs=(\d+)\(([^)]*)\)\s*(.*)$")
FORK = re.compile(r"分叉@(\d+)")
PREVIEW = re.compile(r"role=\w+ '(.*?)'")


def width(s: str) -> int:
    """显示宽度: 中日韩字符占两列, 否则表格会歪。"""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def pad(s: str, n: int, right: bool = False) -> str:
    gap = " " * max(0, n - width(s))
    return gap + s if right else s + gap


def classify(rest: str):
    """把结论行归到可解释的类别。返回 (原因, 分叉位置, sid 是否变了)。"""
    changed = "[sid已变]" in rest
    m = FORK.search(rest)
    if m:
        at = int(m.group(1))
        pv = PREVIEW.search(rest)
        text = (pv.group(1) if pv else "").lower()
        if "image" in text or "图片" in text:
            cause = "历史里的图片(缩略图/转文字)"
        elif "team-runtime" in text:
            cause = "客户端注入 team-runtime"
        elif "teammate-message" in text:
            cause = "队友消息插进历史"
        elif "recap" in text:
            cause = "客户端插入 recap"
        elif "system-reminder" in text:
            cause = "客户端注入 system-reminder"
        elif "current_time" in text or "当前时间" in text or "today" in text:
            cause = "时间类文本进前缀"
        elif at == 0:
            cause = "首条即分叉(整条作废)"
        else:
            cause = "其他分叉"
        return cause, at, changed
    if "从有到无" in rest:
        return "上游缓存消失(前缀未变)", None, changed
    if "下降" in rest:
        return "cached 下降(前缀未变)", None, changed
    if "消息变少" in rest:
        return "历史被截断", None, changed
    return None, None, changed


def parse_log(path: pathlib.Path, year: int):
    rows = []
    with path.open(encoding="utf-8", errors="replace") as f:
        for ln in f:
            m = LINE.match(ln.strip())
            if not m:
                continue
            day, hms, tag, sid, hit, prompt, cached, msgs, prev, rest = m.groups()
            if tag not in ("ok", "init", "MISS!", "back", "compact", "idle"):
                continue
            cause, at, changed = classify(rest)
            rows.append({
                "ts": "%d-%s %s" % (year, day, hms),
                "day": day, "tag": tag, "sid": sid,
                "prompt": int(prompt), "cached": int(cached),
                "msgs": int(msgs), "prev": prev,
                "wasted": max(0, int(prompt) - int(cached)),
                "cause": cause, "fork_at": at, "sid_changed": changed,
                "miss": tag == "MISS!",
            })
    return rows


def load_extras(db: pathlib.Path):
    """从库里取两样日志里没有的: 499 中断时刻、以及每轮的额度与首字。

    按 prompt_tokens 建索引再配时间窗口 —— prompt 长度几乎不重复, 比按
    时间硬匹配可靠, 又不用给 requests 加一列 rid 到日志里。
    """
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    con.row_factory = sqlite3.Row
    aborts = [r["ts"] for r in
              con.execute("select ts from requests where status=499 order by ts")]
    by_prompt = collections.defaultdict(list)
    for r in con.execute(
            "select ts, prompt_tokens, ttft_ms, allowance_usd from requests "
            "where prompt_tokens > 0"):
        by_prompt[r["prompt_tokens"]].append(
            (r["ts"], r["ttft_ms"], r["allowance_usd"]))
    total_allw = con.execute(
        "select sum(allowance_usd) from requests").fetchone()[0] or 0.0
    con.close()
    return aborts, by_prompt, total_allw


def attach(rows, aborts, by_prompt):
    """给每行补上: 是否紧随 499、该轮首字、该轮额度。"""
    for x in rows:
        t = time.mktime(time.strptime(x["ts"], "%Y-%m-%d %H:%M:%S"))
        x["after_abort"] = any(0 <= t - a <= 180 for a in aborts)
        best = None
        for ts, ttft, allw in by_prompt.get(x["prompt"], ()):
            if abs(ts - t) <= 180 and (best is None or abs(ts - t) < abs(best[0] - t)):
                best = (ts, ttft, allw)
        x["ttft"] = (best[1] if best else None)
        x["allowance"] = (best[2] if best else None)


def report(rows, aborts, top: int, total_allw: float = 0.0):
    misses = [x for x in rows if x["miss"]]
    # 回退/截断: 历史变短导致 cached 必然变小, 但前缀是完整的。
    # 单独计数, 不混进 MISS —— 否则每次"回退重开"都会虚增 miss 账。
    rewinds = [x for x in rows if x["tag"] == "back"]
    # 客户端原地压缩: 历史被一条摘要替换, 会话 id 不变, 于是同一命名空间里
    # 的前缀被改写。压缩点之前 (通常是那一大块 system prompt) 仍然命中,
    # 之后全部重算 —— 内容真的变了, 不是缓存被破坏, 也不该算 MISS。
    compacts = [x for x in rows if x["tag"] == "compact"]
    # 空闲过期: 内容与键都没变, 是上游 prompt cache 的 TTL 到了。这类必然
    # 全价重算, 但没有任何一行代码需要改 —— 单列一类, 免得混进 MISS 账
    # 让"缓存被破坏"的真问题被稀释。
    idles = [x for x in rows if x["tag"] == "idle"]

    print("=== 总量 ===")
    print("轮次 %d   MISS %d (%.1f%%)   回退/截断 %d 次   原地压缩 %d 次   "
          "空闲过期 %d 次   499 中断 %d 次"
          % (len(rows), len(misses),
             100.0 * len(misses) / max(1, len(rows)), len(rewinds),
             len(compacts), len(idles), len(aborts)))
    if idles:
        print("空闲过期重算 %.1fM token (命中 %.1fM), 合计额度 $%.4f"
              % (sum(x["wasted"] for x in idles) / 1e6,
                 sum(x["cached"] for x in idles) / 1e6,
                 sum(x["allowance"] or 0 for x in idles)))
    if compacts:
        print("原地压缩重算 %.1fM token (命中 %.1fM), 合计额度 $%.4f"
              % (sum(x["wasted"] for x in compacts) / 1e6,
                 sum(x["cached"] for x in compacts) / 1e6,
                 sum(x["allowance"] or 0 for x in compacts)))
    print("MISS 白读 %.1fM token, 平均 %.0fk/次"
          % (sum(x["wasted"] for x in misses) / 1e6,
             sum(x["wasted"] for x in misses) / max(1, len(misses)) / 1e3))
    matched = [x for x in misses if x["allowance"]]
    if matched:
        miss_allw = sum(x["allowance"] for x in matched)
        print("MISS 合计额度 $%.4f (配上 %d/%d 次)%s"
              % (miss_allw, len(matched), len(misses),
                 ", 占库内总额度 %.1f%%" % (100.0 * miss_allw / total_allw)
                 if total_allw else ""))

    print("\n=== 按天 ===")
    print("%s %s %s %s %s %s"
          % (pad("日期", 8), pad("轮次", 6, True), pad("MISS", 6, True),
             pad("白读", 9, True), pad("占当天", 9, True), pad("499", 5, True)))
    days = collections.defaultdict(lambda: [0, 0, 0, 0])
    for x in rows:
        d = days[x["day"]]
        d[0] += 1
        d[3] += x["prompt"]
        if x["miss"]:
            d[1] += 1
            d[2] += x["wasted"]
    for day in sorted(days):
        n, miss, waste, total = days[day]
        print("%s %s %s %s %s %s"
              % (pad(day, 8), pad(str(n), 6, True), pad(str(miss), 6, True),
                 pad("%.2fM" % (waste / 1e6), 9, True),
                 pad("%.1f%%" % (100.0 * waste / max(1, total)), 9, True),
                 pad(str(sum(1 for a in aborts
                             if time.strftime("%m-%d", time.localtime(a)) == day)),
                     5, True)))

    print("\n=== MISS 按原因 ===")
    print("%s %s %s %s %s"
          % (pad("原因", 30), pad("次数", 6, True), pad("白读", 9, True),
             pad("平均", 8, True), pad("紧随499", 8, True)))
    buckets = collections.defaultdict(lambda: [0, 0, 0])
    for x in misses:
        b = buckets[x["cause"] or "(未分类)"]
        b[0] += 1
        b[1] += x["wasted"]
        b[2] += 1 if x["after_abort"] else 0
    for cause, b in sorted(buckets.items(), key=lambda kv: -kv[1][1]):
        print("%s %s %s %s %s"
              % (pad(cause, 30), pad(str(b[0]), 6, True),
                 pad("%.2fM" % (b[1] / 1e6), 9, True),
                 pad("%.0fk" % (b[1] / max(1, b[0]) / 1e3), 8, True),
                 pad(str(b[2]), 8, True)))

    forked = [x for x in misses if x["fork_at"] is not None]
    early = sum(1 for x in forked if x["fork_at"] <= 5)
    print("\n=== 分叉位置 ===")
    print("前 5 条内 %d 次 (整条前缀作废) / 第 5 条之后 %d 次 / 换 sid %d 次"
          % (early, len(forked) - early,
             sum(1 for x in misses if x["sid_changed"])))

    print("\n=== 最贵的 %d 次 ===" % top)
    print("%s %s %s %s %s %s %s"
          % (pad("时间", 20), pad("原因", 24), pad("prompt", 9, True),
             pad("白读", 8, True), pad("首字秒", 8, True),
             pad("额度$", 9, True), pad("分叉", 6, True)))
    for x in sorted(misses, key=lambda x: -x["wasted"])[:top]:
        print("%s %s %s %s %s %s %s"
              % (pad(x["ts"], 20), pad((x["cause"] or "")[:24], 24),
                 pad(str(x["prompt"]), 9, True),
                 pad(str(x["wasted"]), 8, True),
                 pad("%.1f" % (x["ttft"] / 1000.0) if x["ttft"] else "-", 8, True),
                 pad("%.5f" % x["allowance"] if x["allowance"] else "-", 9, True),
                 pad("-" if x["fork_at"] is None else str(x["fork_at"]), 6, True)))


def main():
    ap = argparse.ArgumentParser(
        description="缓存 miss 归因报表 (读 cache.log + metrics.db)")
    ap.add_argument("--log", default=str(ROOT / "cache.log"))
    ap.add_argument("--db", default=str(ROOT / "metrics.db"))
    ap.add_argument("--days", type=float, default=0,
                    help="只看最近 N 天, 0 表示全量")
    ap.add_argument("--top", type=int, default=8, help="列出最贵的 N 次")
    args = ap.parse_args()

    log, db = pathlib.Path(args.log), pathlib.Path(args.db)
    if not log.exists():
        print("找不到 %s\n" % log)
        print("状态行只打在日志里(--log-file 指定的那个), 库里没有。")
        print("服务若用 systemd 起且没配 --log-file, 日志在 journalctl 里:")
        print("  journalctl --user -u opencode-go-proxy > cache.log")
        return 2
    if not db.exists():
        print("找不到 %s (指标库路径见 --db)" % db)
        return 2

    # 日志没有年份。用日志文件自己的修改时间取年份 —— 它一定贴着最后一条。
    year = datetime.datetime.fromtimestamp(log.stat().st_mtime).year
    rows = parse_log(log, year)
    if not rows:
        print("%s 里没有可解析的 [CACHE] 结论行" % log)
        return 1
    if args.days > 0:
        last = time.mktime(time.strptime(rows[-1]["ts"], "%Y-%m-%d %H:%M:%S"))
        rows = [x for x in rows
                if last - time.mktime(time.strptime(x["ts"], "%Y-%m-%d %H:%M:%S"))
                <= args.days * 86400]
        if not rows:
            print("最近 %g 天没有记录" % args.days)
            return 1

    aborts, by_prompt, total_allw = load_extras(db)
    attach(rows, aborts, by_prompt)
    report(rows, aborts, args.top, total_allw)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
