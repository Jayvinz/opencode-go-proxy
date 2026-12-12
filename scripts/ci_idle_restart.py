#!/usr/bin/env python3
"""End-to-end: a restart plus a long idle gap must read as `idle`, not `首次`.

The scenario is the real one from 12-12 23:09 (rid=48215c8aa0): a live
conversation, 485 turns deep, left alone for 45 minutes, then resumed. The
upstream had dropped its cache, so the turn paid full price -- 41x a normal
turn. Two things made that hard to read on the dashboard:

  * the process had restarted, so the diagnostic had no in-memory baseline and
    labelled turn 485 "首轮 (无可复用前缀, miss 正常)" -- true-sounding, wrong,
    and conclusively unhelpful;
  * `前缀匹配 0 条` is ambiguous: a rewritten history and an expired cache
    both produce 0.

So this file pins down both fixes end to end, with a real process and a real
SQLite file:

  1. the rolling digest of the history is persisted per conversation, so after
     a restart `match_len` is recovered instead of reported as 0;
  2. with no in-memory baseline the diagnostic reads the previous turn out of
     the database, so the turn is classified `idle` (physics, not damage) and
     carries the idle minutes.

Run locally:
    python scripts/ci_idle_restart.py
"""
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
MOCK_PORT = 8898
PROXY_PORT = 8793
CONV = "idle-restart-0001"

FAILS = []
CHECKS = [0]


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


def check(ok, what):
    CHECKS[0] += 1
    if not ok:
        FAILS.append(what)
        print("  FAIL  %s" % what)


def wait_http(url, timeout=40.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def call(msgs):
    url = "http://127.0.0.1:%d/v1/chat/completions" % PROXY_PORT
    data = json.dumps({"model": "mock-m", "messages": msgs,
                       "stream": False}).encode()
    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/json",
        # conv 模式靠这个头定键; 没有它就走老的前缀指纹, 测不到本用例。
        "X-Conversation-ID": CONV,
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["usage"]


def cached_of(usage):
    return (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)


def start(env, db, log, mock_pid_holder):
    mock_pid_holder.append(subprocess.Popen(
        [sys.executable, str(ROOT / "mock_cache_upstream.py"),
         "--port", str(MOCK_PORT)],
        cwd=str(ROOT), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT))
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "proxy.py"),
         "--port", str(PROXY_PORT), "--db", str(db),
         "--no-sync", "--log-file", str(log)],
        cwd=str(ROOT), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    if not wait_http("http://127.0.0.1:%d/health" % PROXY_PORT):
        raise RuntimeError("proxy did not come up")
    return proc


def stop(proc):
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=10)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass


def main():
    env = dict(os.environ)
    env["OPENCODE_API_KEY"] = "dummy"
    env["OPENCODE_UPSTREAM"] = "http://127.0.0.1:%d/v1/chat/completions" % MOCK_PORT
    env["OPENCODE_UPSTREAM_MODELS"] = "http://127.0.0.1:%d/v1/models" % MOCK_PORT
    env["PYTHONUNBUFFERED"] = "1"
    env["PROXY_NO_DOTENV"] = "1"

    db = ROOT / "ci_idle.db"
    log = ROOT / "ci_idle.log"
    for p in (db, log):
        try:
            p.unlink()
        except OSError:
            pass
    for suffix in ("-wal", "-shm"):
        try:
            pathlib.Path(str(db) + suffix).unlink()
        except OSError:
            pass

    body = "prefix cache verification text. " * 300
    msgs = [{"role": "system", "content": "You are helpful."},
            {"role": "user", "content": body}]

    proxies, mocks = [], []
    try:
        proxies.append(start(env, db, log, mocks))
        first = call(msgs)
        check(cached_of(first) == 0, "the first turn of a conversation is a full miss")
        second = call(msgs)
        check(cached_of(second) > 0, "the second turn reuses the prefix (%d)" % cached_of(second))

        # 后台刷盘间隔 1s, 而 Windows 上 terminate() 是硬杀 —— 未提交的行会
        # 跟着没, 后面 UPDATE 就成了空操作。等两拍再停。
        time.sleep(2.5)

        # 模拟"搁了 60 分钟": 直接把库里这两行的 ts 往前挪, 不用真等。
        stop(proxies.pop())
        con = sqlite3.connect(str(db))
        moved = con.execute("UPDATE requests SET ts = ts - 3600").rowcount
        con.commit()
        con.close()
        check(moved == 2, "both earlier rows are on disk before the restart (%d)" % moved)
        for p in mocks[-1:]:
            stop(p)          # 上游缓存也一起没了 —— 这才是真实场景
        mocks.pop()

        proxies.append(start(env, db, log, mocks))
        third = call(msgs + [{"role": "assistant", "content": "ok"},
                             {"role": "user", "content": "next"}])
        check(cached_of(third) == 0,
              "after a mock restart nothing is cached (%d)" % cached_of(third))

        time.sleep(2)        # 等后台把脏页刷进库
        text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
        check("[CACHE] idle" in text,
              "the turn is tagged idle in the log")
        check("空闲" in text and "过期" in text,
              "and the verdict names the idle expiry")
        tail = text.rsplit("[CACHE]", 1)[-1]
        check("首轮" not in tail,
              "it is not miscalled a first turn (%r)" % tail[:120])

        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT * FROM requests WHERE sid<>'' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        con.close()
        check(row is not None, "the third request was recorded")
        if row is not None:
            check(row["first_turn"] == 0,
                  "a conversation with history is not a first turn (%r)" % row["first_turn"])
            check(50 < (row["idle_min"] or 0) < 70,
                  "idle minutes are stored (%r)" % row["idle_min"])
            check(row["match_len"] >= 2,
                  "match_len survived the restart (%r)" % row["match_len"])
            check(row["cached_tokens"] == 0, "and the miss is on record")

        # 面板侧: CSV 里要有这一列, 否则用户拿到导出的表还是看不出原因
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/api/export.csv?hours=24" % PROXY_PORT,
                timeout=15) as r:
            head = r.read(4096).decode("utf-8-sig", "replace").splitlines()[0]
        check("空闲min" in head, "the CSV export carries an idle-minutes column")
    finally:
        for p in proxies + mocks:
            stop(p)

    print()
    if FAILS:
        print("%d/%d checks failed:" % (len(FAILS), CHECKS[0]))
        for f in FAILS:
            print("  - " + f)
        return 1
    print("OK: %d checks passed" % CHECKS[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
