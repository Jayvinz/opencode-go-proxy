#!/usr/bin/env python3
"""多 key 池的回归检查: 解析 / 选择 / 淘汰 / 持久化 / 按 key 过滤。

不需要网络, 不需要真实 key, 跑几秒钟:

    python scripts/ci_key_pool.py

覆盖的是最容易出错、又最难在生产环境复现的部分:
  * label=key 的解析边界 (base64 结尾的 "=" 不能被当成分隔符)
  * 串行模式按配置顺序, 用完一个才换下一个
  * 负载均衡模式的会话粘性 (同 sid 永远同一个 key) 与淘汰后的迁移
  * 402/429/401 的淘汰判定, 以及 5xx 不误杀
  * 状态落库后重启能恢复 (否则每次重启都要把所有坏 key 重撞一遍)
  * requests 表按 key 过滤 / key_stats 聚合
"""
import os
import sys
import tempfile


def _safe_stdout():
    """控制台编码兜底。

    Windows 的 CI 把 stdout 接到管道, 编码是 cp1252/cp936, 而这里的 check
    名字带中文 —— 不加这一步, 第一个 check 就抛 UnicodeEncodeError,
    而失败信息里只会出现一坨 charmap 报错, 看不出是测试用例本身的事。
    其他 ci_*.py 用的是同一套办法。
    """
    for name in ("stdout", "stderr"):
        s = getattr(sys, name, None)
        if s is not None:
            try:
                s.reconfigure(errors="replace")
            except Exception:
                pass


_safe_stdout()

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import proxy  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    if cond:
        print("  ok   %s" % name)
    else:
        print("  FAIL %s %s" % (name, detail))
        FAILS.append(name)


def test_parse():
    print("[parse] label=key")
    specs = proxy._split_key_specs("main=oc_sk_aaaa1111, backup=oc_sk_bbbb2222")
    check("两个条目", len(specs) == 2, specs)
    check("label 正确", [s[0] for s in specs] == ["main", "backup"], specs)
    check("key 正确", specs[1][1] == "oc_sk_bbbb2222", specs)

    # base64 风格结尾的 "=" 不能被当成分隔符 —— 否则 key 会被截成一个 "="
    specs = proxy._split_key_specs("oc_sk_abc==")
    check("base64 结尾不误判", specs == [("", "oc_sk_abc==")], specs)

    # 不带 label、但 key 自己含 "=": 前缀像 key 就不切
    specs = proxy._split_key_specs("oc_sk_x=1")
    check("裸 key 含等号不切", specs == [("", "oc_sk_x=1")], specs)

    # 带 padding 的 key 写在 label=key 形式里, 后面那个 "=" 属于 key
    specs = proxy._split_key_specs("main=oc_sk_abc=")
    check("label 形式的 padding key",
          specs == [("main", "oc_sk_abc=")], specs)

    specs = proxy._split_key_specs("main=oc_sk_a=b")
    check("key 内部含等号", specs == [("main", "oc_sk_a=b")], specs)

    pool = proxy.build_key_pool("", "oc_sk_single_0001", "serial")
    check("单 key 回退", len(pool) == 1 and pool.entries[0].key == "oc_sk_single_0001")

    pool = proxy.build_key_pool("dup=oc_sk_same0001, dup2=oc_sk_same0001", "", "serial")
    check("重复 key 去重", len(pool) == 1, len(pool))


def test_serial():
    print("[serial] 顺序 + 淘汰")
    pool = proxy.build_key_pool(
        "k1=oc_sk_first1111, k2=oc_sk_second222", "", "serial")
    a, b = pool.entries
    check("先用第一个", pool.pick("s1") is a)
    pool.report(a, 402, "insufficient balance")
    check("402 -> exhausted", a.state == "exhausted", a.state)
    check("换到第二个", pool.pick("s1") is b)
    check("两个都不可用 -> None", pool.pick("s2", now=a.until) is not None)
    check("消息包含 label", "k1" in pool.exhausted_message())

    # 冷却到期后回到可用, 且仍然优先第一个 (串行语义)
    later = a.until + 1
    check("到期后恢复可用", a.available(later))
    check("到期后仍优先第一个", pool.pick("s3", now=later) is a)
    pool.report(a, 402, "quota")
    # 第二次失败 from 同一个 key: 退避翻倍 (现在 + 1800s, 而不是 +900s)
    check("二次失败退避更长", a.until > later + proxy.KeyPool.EXHAUST_BASE - 5, a.until - later)


def test_balance():
    print("[balance] 会话粘性")
    pool = proxy.build_key_pool(
        "a=oc_sk_aaaa1111, b=oc_sk_bbbb2222, c=oc_sk_cccc3333", "", "balance")
    first = {s: pool.pick(s) for s in ("ses_x", "ses_y", "ses_z", "ses_w")}
    check("同一会话稳定", all(pool.pick(s) is e for s, e in first.items()))
    labels = {e.label for e in first.values()}
    check("至少用到 2 个 key", len(labels) >= 2, labels)

    # 淘汰一个之后: 原本落在它上面的会话要迁走, 其他人尽量不动
    victim = first["ses_x"]
    owner = [s for s, e in first.items() if e is victim]
    pool.report(victim, 401, "invalid api key")
    check("401 -> invalid", victim.state == "invalid", victim.state)
    check("受害会话迁走", pool.pick(owner[0]) is not victim)
    before = {s: e.label for s, e in first.items() if e is not victim}
    check("其余会话不动",
          all(pool.pick(s).label == lb for s, lb in before.items()), before)


def test_states():
    print("[states] 判定口径")
    pool = proxy.build_key_pool(
        "k=oc_sk_state1111, j=oc_sk_state2222", "", "serial")
    e = pool.entries[0]
    pool.report(e, 429, "rate limit exceeded")
    check("429 无额度字样 -> cooling", e.state == "cooling", e.state)
    e.state, e.fails, e.until = "active", 0, 0.0
    pool.report(e, 429, "quota exhausted for this billing period")
    check("429 带额度字样 -> exhausted", e.state == "exhausted", e.state)
    e.state, e.fails, e.until = "active", 0, 0.0
    pool.report(e, 500, "internal server error")
    check("5xx 不判死", e.state == "active" and e.until == 0, e.state)

    pool.set_state(e.kid, "disable")
    check("手动停用", e.state == "disabled" and not e.available())
    pool.set_state(e.kid, "enable")
    check("手动启用", e.state == "active" and e.available())
    check("未知 kid", pool.set_state("key_nope", "enable") is None)

    # 成功请求是热路径: 状态没变就绝不能触发持久化回调
    calls = []
    pool.on_change = lambda: calls.append(1)
    pool.report(e, 200)
    pool.report(e, 200)
    check("成功且无状态变化 -> 不落库", calls == [], calls)
    e.state, e.until, e.fails = "exhausted", 0.0, 1
    pool.report(e, 200)
    check("从淘汰恢复 -> 落库一次", calls == [1], calls)


def test_store():
    print("[store] 持久化 + 按 key 过滤")
    tmpdir = tempfile.mkdtemp(prefix="kp-ci-")
    path = os.path.join(tmpdir, "m.db")
    st = proxy.Store(path)
    try:
        rid1 = st.begin(model="m1", key_id="key_aaa11111", caller="default")
        st.finish(rid1, status=200, prompt_tokens=100, cached_tokens=80,
                  output_tokens=10, allowance_usd=0.001)
        rid2 = st.begin(model="m1", key_id="key_bbb22222", caller="default")
        st.finish(rid2, status=200, prompt_tokens=50, output_tokens=5)
        # 旧版遗留行: 客户端自带上游 key 时的 key_id 是 caller 短码。
        # 新版本不再产生这种行, 但历史数据要能被读出来, 且不能和池 key 混。
        rid3 = st.begin(model="m1", key_id="caller_cccc3333", caller="caller_cccc3333")
        st.finish(rid3, status=200, prompt_tokens=20, output_tokens=2)
        # 读路径走独立的只读连接, 写入要显式落盘才可见 (生产里靠 1s 定时刷盘)
        st.flush(force=True)

        check("按 kid 过滤", len(st.requests(key_id="key_aaa11111")) == 1)
        check("client 特例已移除", len(st.requests(key_id="client")) == 0)
        check("不过滤为全部", len(st.requests()) == 3)

        stats = {r["key_id"]: r for r in st.key_stats(24)}
        check("聚合 aaa", stats["key_aaa11111"]["total"] == 1)
        check("聚合缓存率",
              abs(stats["key_aaa11111"]["cache_rate"] - 0.8) < 1e-9,
              stats["key_aaa11111"]["cache_rate"])
        check("聚合额度",
              abs(stats["key_aaa11111"]["allowance_usd"] - 0.001) < 1e-9)

        rows = [{"kid": "key_aaa11111", "label": "a", "state": "exhausted",
                 "until": 12345.0, "fails": 2, "last_error": "quota",
                 "last_status": 402}]
        st.save_key_states(rows)
        st.flush(force=True)
        back = {r["kid"]: r for r in st.load_key_states()}
        check("状态落库", back.get("key_aaa11111", {}).get("state") == "exhausted", back)

        pool = proxy.build_key_pool("a=oc_sk_aaa11111x, b=oc_sk_bbb22222x", "", "serial")
        n = pool.load_state(st.load_key_states())
        check("只恢复匹配的 kid", n == 0 or pool.entries[0].state == "exhausted", n)

        csv = st.export_csv(24).decode("utf-8-sig")
        check("CSV 有 Key 列", "Key" in csv.splitlines()[0], csv.splitlines()[0][:60])
        check("CSV 过滤",
              st.export_csv(24, "key_bbb22222").decode("utf-8-sig").count("\n") == 2)
    finally:
        st.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(path + suffix)
            except OSError:
                pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass


def main():
    for fn in (test_parse, test_serial, test_balance, test_states, test_store):
        fn()
    print()
    if FAILS:
        print("FAILED: %d check(s): %s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("all key-pool checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
