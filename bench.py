"""并发瓶颈隔离基准。不访问上游, 只压本地组件。

用法: python -u bench.py [--threads 16] [--ops 1600]
"""
import argparse
import importlib.util
import os
import shutil
import sqlite3
import statistics
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def load_proxy():
    spec = importlib.util.spec_from_file_location("proxy_mod",
                                                 os.path.join(HERE, "proxy.py"))
    m = importlib.util.module_from_spec(spec)
    sys.modules["proxy_mod"] = m
    spec.loader.exec_module(m)
    return m


def run_threads(fn, threads: int, per: int):
    """threads 个线程各执行 per 次 fn(tid, i)。返回 (总耗时, [每次延迟ms])。"""
    lat = [[] for _ in range(threads)]
    barrier = threading.Barrier(threads)

    def worker(tid):
        barrier.wait()
        f = lat[tid]
        for i in range(per):
            t = time.perf_counter()
            fn(tid, i)
            f.append((time.perf_counter() - t) * 1000)

    ths = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(threads)]
    t0 = time.perf_counter()
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    el = time.perf_counter() - t0
    return el, [x for f in lat for x in f]


def report(name, el, lat):
    n = len(lat)
    s = sorted(lat)
    p50 = statistics.median(s)
    p95 = s[min(len(s) - 1, int(len(s) * 0.95))]
    p99 = s[min(len(s) - 1, int(len(s) * 0.99))]
    print(f"  {name:<28} n={n:<5} {el:6.2f}s  {n/el:9.1f} op/s  "
          f"p50={p50:7.2f}  p95={p95:7.2f}  p99={p99:7.2f} ms")
    return n / el


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--threads", type=int, default=16)
    ap.add_argument("--ops", type=int, default=1600, help="总操作数")
    args = ap.parse_args()
    T = args.threads
    per = max(1, args.ops // T)

    m = load_proxy()
    tmp = tempfile.mkdtemp(prefix="bench-")
    print(f"threads={T}  per_thread={per}  total={per*T}\n")

    # ============ 1. 写入: 每次 commit vs 批量 commit ============
    print("[1] 写入路径对比 (同一 SQLite, WAL + synchronous=NORMAL)")

    st = m.Store(os.path.join(tmp, "a.db"))
    st.mark_stale()

    def w_two_commit(tid, i):
        rid = st.begin(rid=f"t{tid}-{i}", model="m", stream=1, sid="s", match_len=1)
        st.finish(rid, status=200, duration_ms=1000, gen_ms=900, ttft_ms=100,
                  prompt_tokens=1000, cached_tokens=500, output_tokens=200)

    el, lat = run_threads(w_two_commit, T, per)
    base = report("现状 begin+finish(2 commit)", el, lat)

    # 模拟: 攒批后统一 commit (仅验证收益, 尚未接入 proxy)
    raw = sqlite3.connect(os.path.join(tmp, "b.db"), check_same_thread=False, timeout=30)
    raw.execute("PRAGMA journal_mode=WAL")
    raw.execute("PRAGMA synchronous=NORMAL")
    raw.executescript(m.SCHEMA)
    raw.commit()
    blk = threading.Lock()

    def w_batch(tid, i):
        with blk:                       # 模拟"单写者"串行入队
            cur = raw.execute(
                "INSERT INTO requests (rid,ts,model,stream,sid,match_len,in_flight)"
                " VALUES (?,?,?,?,?,?,1)",
                (f"t{tid}-{i}", time.time(), "m", 1, "s", 1))
            raw.execute(
                "UPDATE requests SET in_flight=0,status=200,duration_ms=1000,"
                "gen_ms=900,ttft_ms=100,prompt_tokens=1000,cached_tokens=500,"
                "output_tokens=200,speed_tps=222.2 WHERE id=?", (cur.lastrowid,))
            if i % 50 == 49:            # 每 50 次落一次盘
                raw.commit()

    el, lat = run_threads(w_batch, T, per)
    with blk:
        raw.commit()
    batch = report("批量 commit(每50次)", el, lat)
    print(f"  -> 批量化收益 {batch/base:.1f}x\n")

    # ============ 2. 会话指纹解析 ============
    print("[2] 会话指纹解析 (注册表已灌 1000 条, 模拟长跑)")

    def prep(cls):
        r = cls()
        for i in range(1000):
            r.resolve(tuple(m._msg_signature({"role": "user", "content": f"q{i}"}, True)
                            for _ in range(1))
                      + (m._msg_signature({"role": "assistant", "content": f"a{i}"}, True),
                         m._msg_signature({"role": "user", "content": f"f{i}"}, True)))
        return r

    new_sig = tuple(m._msg_signature({"role": "user", "content": "fresh topic %d" % i}, True)
                    for i in range(40))     # 40 条消息, 接近真实长对话

    for label, cls in (("prefix-chain (当前)", m.SessionRegistry),
                       ("first-user (旧)", m.FirstUserRegistry)):
        reg = prep(cls)

        def w_resolve(tid, i, _r=reg):
            _r.resolve(new_sig)

        el, lat = run_threads(w_resolve, T, per)
        report(label, el, lat)

    # 注册表规模对线性扫描的影响
    print("\n  注册表规模 -> 单次 resolve 耗时 (prefix-chain, 线性扫描):")
    for size in (100, 500, 1024):
        r = m.SessionRegistry(max_entries=2048)
        for i in range(size):
            r.resolve((m._msg_signature({"role": "user", "content": f"z{i}"}, True),))
        t = time.perf_counter()
        for _ in range(200):
            r.resolve(new_sig)
        print(f"    size={size:<5} {(time.perf_counter()-t)/200*1000:6.3f} ms")

    # ============ 3. 面板轮询 vs 写入 ============
    print("\n[3] 面板轮询 (summary) 成本与写入争用")
    st3 = m.Store(os.path.join(tmp, "c.db"))
    st3._conn.executemany(
        "INSERT INTO requests (rid,ts,model,stream,status,prompt_tokens,cached_tokens,"
        "output_tokens,gen_ms,ttft_ms,duration_ms,in_flight) VALUES (?,?,?,?,?,?,?,?,?,?,?,0)",
        [(f"h{i}", time.time() - i * 60, "m", 1, 200, 1000, 400, 200, 900, 100, 1000)
         for i in range(5000)])
    st3._conn.commit()

    t = time.perf_counter()
    for _ in range(20):
        st3.summary(24)
    print(f"  单次 /api/summary          {(time.perf_counter()-t)/20*1000:6.2f} ms")

    t = time.perf_counter()
    for _ in range(20):
        st3.period_stats(time.time() - 86400)
    print(f"  单次 period_stats          {(time.perf_counter()-t)/20*1000:6.2f} ms  (summary 内调 4 次)")

    t = time.perf_counter()
    for _ in range(20):
        st3.breakdown(24)
    print(f"  单次 breakdown             {(time.perf_counter()-t)/20*1000:6.2f} ms")

    def w_mixed(tid, i):
        if tid % 4 == 0:
            st3.summary(24)
        else:
            rid = st3.begin(rid=f"x{tid}-{i}", model="m")
            st3.finish(rid, status=200, duration_ms=100, output_tokens=10)

    el, lat = run_threads(w_mixed, T, per)
    report("写75% + summary25%", el, lat)

    def w_only(tid, i):
        rid = st3.begin(rid=f"y{tid}-{i}", model="m")
        st3.finish(rid, status=200, duration_ms=100, output_tokens=10)

    el, lat = run_threads(w_only, T, per)
    report("纯写(无轮询干扰)", el, lat)

    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
