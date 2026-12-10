"""缓存命中评估: 从 SQLite 指标库直接出报告, 不依赖日志。

用法:
  python analyze_cache.py                # 最近 24 小时
  python analyze_cache.py --hours 2
  python analyze_cache.py --hours 24 --csv cache.csv

判定口径 (按重要性排序):
  1. 缓存破坏  —— 同会话上一轮 cached>0, 这一轮变 0。这是**真问题**,
                 说明前缀被改动了, 整段上下文要重新计费。
  2. 持续 miss —— 连续多轮大 prompt 全零命中, 但从没命中过。
                 可能是前缀一直在变, 也可能是总量始终没跨过缓存块。
  3. 首轮/短 prompt 的 miss —— 物理规律, 不算问题。
"""
# PEP 585 注解 (dict[...]) 在 3.8 上会直接报错, 靠这行推迟求值。
from __future__ import annotations

import argparse
import os
import sqlite3
import time


def bounds(hours: float):
    return time.time() - hours * 3600, time.time()


def q(conn, sql, p=()):
    return conn.execute(sql, p).fetchall()


def bar(v, n=24):
    k = int(round(v * n))
    return "#" * k + "." * (n - k)


def row(*cells):
    """按显示宽度对齐一行。中文按 2 列宽计算。"""
    out = []
    for i, (c, w) in enumerate(cells):
        s = str(c)
        dw = sum(2 if ord(ch) > 0x2E80 else 1 for ch in s)
        out.append(s + " " * max(0, w - dw))
    return "  " + "".join(out).rstrip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "metrics.db"))
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--csv", default="")
    a = ap.parse_args()
    s, e = bounds(a.hours)
    c = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row

    ok = "status BETWEEN 200 AND 299"
    rows = q(c, f"SELECT * FROM requests WHERE ts>=? AND ts<? AND {ok} "
                "AND prompt_tokens>0 ORDER BY ts", (s, e))
    if not rows:
        print(f"最近 {a.hours:g}h 没有成功且有 token 的请求。")
        return

    tp = sum(r["prompt_tokens"] for r in rows)
    tc = sum(r["cached_tokens"] or 0 for r in rows)
    print(f"窗口: 最近 {a.hours:g}h    样本: {len(rows)} 次请求")
    print(f"prompt 总量 {tp:,}   cached 总量 {tc:,}   "
          f"按 token 命中率 {tc/tp*100 if tp else 0:.1f}%")
    print(f"加权命中 {bar(tc/tp if tp else 0)}")

    # 费用: allowance 是 Go 渠道实扣
    cost = sum((r["allowance_usd"] or 0) for r in rows)
    miss_cost = sum(
        (r["allowance_usd"] or 0) /
        max(0.08, 1 - 0.92 * (r["cached_tokens"] or 0) / r["prompt_tokens"])
        for r in rows if r["allowance_usd"])
    hit_rows = [r for r in rows if (r["cached_tokens"] or 0) > 0]
    print(f"\nGo 实耗合计 ${cost:.6f}")
    if miss_cost > cost:
        print(f"若无缓存需 ${miss_cost:.6f}  已省 ${miss_cost-cost:.6f} "
              f"({(1-cost/miss_cost)*100:.0f}%)")
    print(f"有命中的请求 {len(hit_rows)}/{len(rows)} "
          f"({len(hit_rows)/len(rows)*100:.0f}%)")

    # 按会话归类
    sess: dict[str, list] = {}
    for r in rows:
        sess.setdefault(r["sid"] or "?", []).append(r)
    print(f"\n会话数 {len(sess)}")

    broke, streakly = [], []
    for sid, rs in sess.items():
        prev_c = None
        breaks, streak, mx = 0, 0, 0
        for r in rs:
            cv = r["cached_tokens"] or 0
            big = r["prompt_tokens"] > 1024
            if prev_c and cv == 0 and big:
                breaks += 1                      # 缓存从有到无 -> 真破坏
            if cv == 0 and big:
                streak += 1
                mx = max(mx, streak)
            else:
                streak = 0
            prev_c = cv
        sp = sum(r["prompt_tokens"] for r in rs)
        sc = sum(r["cached_tokens"] or 0 for r in rs)
        if breaks:
            broke.append((breaks, sid, len(rs), sp, sc))
        elif mx >= 2:
            streakly.append((mx, sid, len(rs), sp, sc))

    if broke:
        print("\n【真问题】缓存被破坏 (上一轮有命中, 这一轮归零 -> 前缀被改):")
        print(row(("次数", 6), ("轮次", 6), ("命中率", 9),
                  ("prompt总量", 12), ("sid", 26)))
        for n, sid, t, sp, sc in sorted(broke, reverse=True)[:12]:
            print(row((n, 6), (t, 6), (f"{(sc/sp*100 if sp else 0):.0f}%", 9),
                      (f"{sp:,}", 12), (sid[:24], 26)))
        print("  排查方向: system prompt 里是否带了时间/随机 ID/用户昵称等易变文本;")
        print("            历史是否被中间件改写或裁剪。")

    if streakly:
        print("\n【待观察】连续零命中 (从未命中过, 也可能只是没跨过缓存块):")
        print(row(("连击", 6), ("轮次", 6), ("命中率", 9),
                  ("prompt总量", 12), ("sid", 26)))
        for n, sid, t, sp, sc in sorted(streakly, reverse=True)[:12]:
            print(row((n, 6), (t, 6), (f"{(sc/sp*100 if sp else 0):.0f}%", 9),
                      (f"{sp:,}", 12), (sid[:24], 26)))

    if not broke and not streakly:
        print("\n没有发现缓存破坏或连续零命中的会话。")

    # 按 prompt 规模看命中率 (验证"短 prompt 不缓存"的判断)
    print("\n按 prompt 规模分档:")
    buckets = [(0, 1024, "<1k"), (1024, 2048, "1-2k"),
               (2048, 4096, "2-4k"), (4096, 10000, "4-10k"),
               (10000, 10**9, ">10k")]
    print(row(("档位", 8), ("次数", 6), ("命中率", 9), ("说明", 30)))
    for lo, hi, name in buckets:
        sub = [r for r in rows if lo <= r["prompt_tokens"] < hi]
        if not sub:
            continue
        sp = sum(r["prompt_tokens"] for r in sub)
        sc = sum(r["cached_tokens"] or 0 for r in sub)
        note = "低于缓存粒度, miss 属预期" if hi <= 1024 else ""
        print(row((name, 8), (len(sub), 6),
                  (f"{(sc/sp*100 if sp else 0):.0f}%", 9), (note, 30)))

    # 首轮 vs 后续
    firsts = sum(1 for rs in sess.values() if len(rs) == 1)
    print(f"\n单轮会话 {firsts} 个 (这些必然 0 命中, 属正常)")
    multi = [rs for rs in sess.values() if len(rs) > 1]
    if multi:
        fr, lr = [], []
        for rs in multi:
            fr.append((rs[0]["cached_tokens"] or 0) / rs[0]["prompt_tokens"]
                      if rs[0]["prompt_tokens"] else 0)
            lr.append((rs[-1]["cached_tokens"] or 0) / rs[-1]["prompt_tokens"]
                      if rs[-1]["prompt_tokens"] else 0)
        print(f"多轮会话 {len(multi)} 个: 首轮命中 "
              f"{sum(fr)/len(fr)*100:.0f}%, 末轮命中 {sum(lr)/len(lr)*100:.0f}%")
        print("  末轮命中明显高于首轮 = 缓存机制在工作; 若两者都接近 0 则前缀有问题。")

    if a.csv:
        import csv as _csv
        with open(a.csv, "w", encoding="utf-8-sig", newline="") as f:
            w = _csv.writer(f)
            w.writerow(["时间", "模型", "流式", "prompt", "cached", "命中率",
                        "allowance", "ttft_ms", "sid", "match_len"])
            for r in rows:
                p = r["prompt_tokens"]
                w.writerow([time.strftime("%m-%d %H:%M:%S", time.localtime(r["ts"])),
                            r["model"], r["stream"], p, r["cached_tokens"] or 0,
                            f"{(r['cached_tokens'] or 0)/p*100:.1f}%" if p else "",
                            r["allowance_usd"], r["ttft_ms"], r["sid"],
                            r["match_len"]])
        print(f"\n明细已导出: {a.csv}")


if __name__ == "__main__":
    main()
