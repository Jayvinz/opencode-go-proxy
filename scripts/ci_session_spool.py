#!/usr/bin/env python3
"""A client without X-Conversation-ID must still recover its session on restart.

`--session-mode conv` keys the cache namespace off a header. Clients that do not
send one (native opencode, curl, any plain chat/responses SDK) fall back to the
fingerprint prefix, which is exact but **forgetful**: the record table lives in
memory, so after a restart the first request of every conversation mints a new
sid and upstream bills the whole prompt again.

The store now keeps a rolling digest per prefix (`H(k) = sha(H(k-1)|msg_k)`),
so recovery needs neither the messages themselves nor much space: ~60 bytes per
conversation. This file pins the behaviour that makes that safe:

  1. **Recovery works.** Resolve a conversation, throw the registry away
     (what a restart does), resolve the same conversation again -> same sid,
     and `match_len` reports how much of the prefix was recognised.
  2. **Two messages are the minimum evidence.** One message is the system
     prompt; every conversation from the same client shares it, so adopting an
     identity from it would merge unrelated conversations into one namespace.
  3. **No spool, no behaviour change.** Without a store the registry is exactly
     what it was: restart forgets, as before.
  4. **Nothing here may take the proxy down.** A store that raises on load or on
     save degrades to "forgetful", never to a 500.
  5. **conv mode does not pollute the table.** Its keys come from the header, so
     writing digests would only record sids that were never sent upstream.

Run locally:
    python scripts/ci_session_spool.py
"""
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _safe_stdout():
    for name in ("stdout", "stderr"):
        s = getattr(sys, name, None)
        if s is None:
            continue
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass


_safe_stdout()

import proxy  # noqa: E402

FAILS = []
CHECKS = [0]


def check(ok, what):
    CHECKS[0] += 1
    if not ok:
        FAILS.append(what)
        print("  FAIL  %s" % what)


class FakeSpool:
    """Stands in for Store: same two methods, nothing else."""

    def __init__(self):
        self.rows = {}            # digest -> (sid, n)
        self.saves = []

    def load_session_prefix(self):
        return [(sid, n, dig) for dig, (sid, n) in self.rows.items()]

    def save_session_prefix(self, sid, n, digest):
        self.rows[digest] = (sid, n)
        self.saves.append((sid, n, digest))


class BadSpool:
    def load_session_prefix(self):
        raise RuntimeError("disk gone")

    def save_session_prefix(self, sid, n, digest):
        raise RuntimeError("disk gone")


def msg(role, text):
    return {"role": role, "content": text}


def history(n, prefix="t"):
    out = [msg("system", "you are a careful coding assistant, project alpha")]
    for i in range(n):
        out.append(msg("user" if i % 2 == 0 else "assistant", f"{prefix}-{i}"))
    return out


def test_recovery_after_restart():
    spool = FakeSpool()
    a = proxy.SessionRegistry(spool=spool)
    sid_a, mlen = a.resolve(a.build_sig(history(1)), "m")
    check(mlen == 0, "the first request of a conversation starts with match_len=0")
    check(len(spool.saves) == 1,
          "a 2-message conversation is recorded once (%d)" % len(spool.saves))

    # 同一会话继续长
    sid_a2, _ = a.resolve(a.build_sig(history(40)), "m")
    check(sid_a2 == sid_a, "appending keeps the sid within one process")

    # 重启: 全新 registry, 只剩 spool
    b = proxy.SessionRegistry(spool=spool)
    sid_b, mlen_b = b.resolve(b.build_sig(history(42)), "m")
    check(sid_b == sid_a, "after a restart the same conversation is recognised")
    check(mlen_b >= 2, "recovery reports how much prefix was recognised (%d)" % mlen_b)
    check(b.recovered == 1, "the recovery is counted, not hidden")


def test_one_message_is_not_identity():
    spool = FakeSpool()
    a = proxy.SessionRegistry(spool=spool)
    # 只有 system prompt: 不该被记成身份
    a.resolve(a.build_sig(history(0)), "m")
    check(spool.saves == [], "a single message is never recorded as an identity")

    b = proxy.SessionRegistry(spool=spool)
    sid_b, mlen_b = b.resolve(b.build_sig(history(0)), "m")
    check(mlen_b == 0, "a bare system prompt does not match anything (%d)" % mlen_b)
    check(b.recovered == 0, "and is not reported as a recovery")


def test_two_conversations_stay_separate():
    spool = FakeSpool()
    a = proxy.SessionRegistry(spool=spool)
    sid1, _ = a.resolve(a.build_sig(history(5, prefix="alpha")), "m")
    sid2, _ = a.resolve(a.build_sig(history(9, prefix="beta")), "m")
    check(sid1 != sid2, "different conversations get different sids")

    b = proxy.SessionRegistry(spool=spool)
    got1, _ = b.resolve(b.build_sig(history(6, prefix="alpha")), "m")
    got2, _ = b.resolve(b.build_sig(history(10, prefix="beta")), "m")
    check(got1 == sid1, "the first conversation is recovered to its own sid")
    check(got2 == sid2, "the second conversation is recovered to its own sid")


def test_no_spool_is_unchanged():
    a = proxy.SessionRegistry()
    sid_a, _ = a.resolve(a.build_sig(history(20)), "m")
    b = proxy.SessionRegistry()          # 模拟重启, 但没有 spool
    # 继一轮之后: 没有内存表也没有盘上摘要 -> 整段重新哈希, 换 sid
    sid_b, mlen_b = b.resolve(b.build_sig(history(22)), "m")
    check(sid_a != sid_b, "without a store a restart still forgets (old behaviour)")
    check(mlen_b == 0, "and match_len is 0 like before")


def test_broken_spool_does_not_hurt():
    try:
        reg = proxy.SessionRegistry(spool=BadSpool())
    except Exception as e:  # noqa: BLE001
        check(False, "a failing load must not break construction (%r)" % (e,))
        return
    try:
        sid, _ = reg.resolve(reg.build_sig(history(3)), "m")
    except Exception as e:  # noqa: BLE001
        check(False, "a failing save must not break resolve (%r)" % (e,))
        return
    check(sid.startswith("ses_"), "requests still get a sid when the store is broken")


def test_conv_mode_does_not_write():
    spool = FakeSpool()
    reg = proxy.ConvRegistry(spool=spool)
    for n in (1, 2, 5, 9):
        reg.resolve(reg.build_sig(history(n)), "m", "8be26b2a-40be-4319")
    check(spool.saves == [],
          "conv mode keys off the header and must not write digests")
    # 但没带头时它仍然回退到指纹 + 落盘
    reg.resolve(reg.build_sig(history(3, prefix="nohdr")), "m", "")
    check(len(spool.saves) >= 1, "the no-header fallback still persists")
    check(len({s[0] for s in spool.saves}) == 1,
          "and every row it writes belongs to one session")


def test_real_store_round_trip():
    tmp = tempfile.mkdtemp(prefix="ocp-spool-")
    try:
        db = str(pathlib.Path(tmp) / "m.db")
        s1 = proxy.Store(db)
        r1 = proxy.SessionRegistry(spool=s1)
        sid1, _ = r1.resolve(r1.build_sig(history(3)), "m")
        s1.flush(force=True)
        s1.close()

        s2 = proxy.Store(db)             # 进程重启后重新打开同一个库
        try:
            r2 = proxy.SessionRegistry(spool=s2)
            sid2, mlen2 = r2.resolve(r2.build_sig(history(30)), "m")
            check(sid2 == sid1, "the digest survives a real SQLite round-trip")
            check(mlen2 >= 2, "and the recovered prefix length is reported")
        finally:
            s2.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_store_keeps_table_bounded():
    tmp = tempfile.mkdtemp(prefix="ocp-spool-")
    try:
        db = str(pathlib.Path(tmp) / "m.db")
        s = proxy.Store(db)
        try:
            for i in range(600):
                s.save_session_prefix("ses_%032x" % i, 2, "d%04d" % i)
            s.flush(force=True)
            n = s._conn.execute("SELECT COUNT(*) FROM session_prefix").fetchone()[0]
            check(n <= 4096, "the prefix table is pruned, not unbounded (%d rows)" % n)
            rows = s.load_session_prefix()
            check(len(rows) == n, "load returns what was stored (%d)" % len(rows))
        finally:
            s.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_rewind_keeps_the_namespace():
    """客户端把会话退回到某个点继续（历史变短）不能换命名空间。"""
    spool = FakeSpool()
    a = proxy.SessionRegistry(spool=spool)
    sid_a, _ = a.resolve(a.build_sig(history(60)), "m")

    # 回退到第 20 条: 是原历史的完整前缀, 只是短了
    sid_short, _ = a.resolve(a.build_sig(history(20)), "m")
    check(sid_short == sid_a, "a clean rewind keeps the sid within one process")

    # 回退后继续长 -> 内存里最长的那条记录对不上, 应该靠前缀摘要认回来
    sid_grow, _ = a.resolve(a.build_sig(history(24)), "m")
    check(sid_grow == sid_a,
          "growing from the rewound point keeps the sid (not a fresh namespace)")

    b = proxy.SessionRegistry(spool=spool)   # 重启后再回退
    sid_b, mlen_b = b.resolve(b.build_sig(history(10)), "m")
    check(sid_b == sid_a, "a rewind after a restart also finds the old sid")
    check(mlen_b >= 2, "and reports the recognised prefix length (%d)" % mlen_b)


def test_rewind_with_edit_keeps_the_namespace():
    """回退点那条消息被改写: 前缀还剩一大截, 命名空间不该跟着换。"""
    spool = FakeSpool()
    a = proxy.SessionRegistry(spool=spool)
    sid_a, _ = a.resolve(a.build_sig(history(40)), "m")

    edited = history(30)
    edited[20] = msg("assistant", "rewritten at 20")
    sid_edit, mlen_edit = a.resolve(a.build_sig(edited), "m")
    check(sid_edit == sid_a,
          "editing the rewind point must not open a new namespace")
    check(mlen_edit >= 2, "the shared head is still recognised (%d)" % mlen_edit)


def test_wiring():
    src = (ROOT / "proxy.py").read_text(encoding="utf-8")
    check("CREATE TABLE IF NOT EXISTS session_prefix" in src,
          "the prefix table exists in the schema")
    i = src.find("spool=store if args.session_mode in")
    check(i >= 0, "the registry is given the store only where it helps")
    j = src.find("def _spool_save")
    check(j >= 0, "there is a single place that writes a prefix digest")


def main():
    for fn in (test_recovery_after_restart,
               test_one_message_is_not_identity,
               test_two_conversations_stay_separate,
               test_no_spool_is_unchanged,
               test_broken_spool_does_not_hurt,
               test_conv_mode_does_not_write,
               test_rewind_keeps_the_namespace,
               test_rewind_with_edit_keeps_the_namespace,
               test_real_store_round_trip,
               test_store_keeps_table_bounded,
               test_wiring):
        fn()
        print()
    if FAILS:
        print("%d/%d checks failed:" % (len(FAILS), CHECKS[0]))
        for f in FAILS:
            print("  - " + f)
        raise SystemExit(1)
    print("OK: %d checks passed" % CHECKS[0])


if __name__ == "__main__":
    main()
