#!/usr/bin/env python3
"""The [REQ] debug line must show the client's session lineage, safely.

WorkBuddy tags every model request with `X-Conversation-ID` (its own
conversation) and, on subagent requests, `X-Parent-Conversation-ID` (the
parent's). That is a deterministic lineage signal, unlike the content
fingerprint we currently hash into `ses_...`, so it is worth recording --
but only as a hint, never as something a request can fail on.

Two things this file guards:

  1. **Missing headers are the norm.** A plain opencode client sends none of
     these. `_lineage_hint` must return an empty string, not "conv=None", so
     the debug line stays byte-identical to the old one for those clients.
  2. **Nothing here may raise.** The hint is built inside the request path
     while `self.debug` is on. A `headers` object that raises, a non-string
     value, a missing key -- all of them must degrade to "no hint". A
     diagnostic that can 500 a request is worse than no diagnostic.

Also asserts the hint is actually wired into the `[REQ ]` line, and that it
is length-capped: session ids are UUIDs, but nothing stops a client from
sending something huge.

Run locally:
    python scripts/ci_lineage_hint.py
"""
import pathlib
import sys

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

from email.message import Message  # noqa: E402  (after stdout guard)

import proxy  # noqa: E402

FAILS = []
CHECKS = [0]


def check(ok, what):
    CHECKS[0] += 1
    if not ok:
        FAILS.append(what)
        print("  FAIL  %s" % what)


def hdrs(**pairs):
    m = Message()
    for k, v in pairs.items():
        m[k.replace("__", "-")] = v
    return m


class Exploding:
    """Every lookup raises -- the hint must still not propagate."""

    def get(self, _name, _default=None):
        raise RuntimeError("boom")


def test_absent_is_empty():
    check(proxy._lineage_hint(None) == "", "None headers -> empty hint")
    check(proxy._lineage_hint(Message()) == "", "no headers -> empty hint")
    check(proxy._lineage_hint(hdrs()) == "", "empty Message -> empty hint")
    # 一个不相关的头不该产生任何输出
    check(proxy._lineage_hint(hdrs(**{"X-Request-ID": "abc"})) == "",
          "unrelated header -> empty hint")


def test_conversation_only():
    got = proxy._lineage_hint(hdrs(**{"X-Conversation-ID": "8be26b2a-40be-4319"}))
    check(got == "conv=8be26b2a", "conversation id is truncated to 8 chars")
    # 大小写不敏感: 客户端可能发小写
    got = proxy._lineage_hint(hdrs(**{"x-conversation-id": "8be26b2a-40be-4319"}))
    check(got == "conv=8be26b2a", "header lookup is case-insensitive")


def test_subagent_lineage():
    got = proxy._lineage_hint(hdrs(**{
        "X-Conversation-ID": "aaaaaaaa-1111",
        "X-Parent-Conversation-ID": "bbbbbbbb-2222",
        "X-Agent-Type": "sub",
    }))
    check(got == "conv=aaaaaaaa par=bbbbbbbb agent=sub",
          "subagent request shows both ids plus agent type")
    # 父 id 等于自身时不该被当成父子关系记录 (客户端自己也会这么判)
    got = proxy._lineage_hint(hdrs(**{
        "X-Conversation-ID": "cccccccc-3333",
        "X-Parent-Conversation-ID": "cccccccc-3333",
    }))
    check(got == "conv=cccccccc par=cccccccc",
          "self-referencing parent is still printed verbatim, not invented")


def test_compaction_flag():
    got = proxy._lineage_hint(hdrs(**{
        "X-Conversation-ID": "dddddddd-4444",
        "X-Compaction": "1",
    }))
    check(got.endswith("cmp=1"), "compaction header raises cmp=1")
    got = proxy._lineage_hint(hdrs(**{
        "X-Conversation-ID": "eeeeeeee-5555",
        "X-Context-Compacted": "true",
    }))
    check(got.endswith("cmp=1"), "X-Context-Compacted also raises cmp=1")
    # 两个都在也只记一次
    got = proxy._lineage_hint(hdrs(**{
        "X-Compaction": "1",
        "X-Context-Compacted": "1",
    }))
    check(got == "cmp=1", "both compaction headers collapse to one flag")


def test_never_raises():
    try:
        got = proxy._lineage_hint(Exploding())
    except Exception as e:  # noqa: BLE001 - that is exactly what we forbid
        check(False, "exploding headers must not propagate (%r)" % (e,))
        return
    check(got == "", "exploding headers degrade to empty hint")


def test_length_capped():
    long_id = "z" * 500
    got = proxy._lineage_hint(hdrs(**{
        "X-Conversation-ID": long_id,
        "X-Parent-Conversation-ID": long_id,
        "X-Agent-Type": long_id,
    }))
    check(len(got) <= 64, "hint stays short even with a hostile client (%d chars)" % len(got))


def test_wired_into_req_line():
    src = (ROOT / "proxy.py").read_text(encoding="utf-8")
    i = src.find('f"[REQ ] {rid}')
    check(i >= 0, "the [REQ ] debug line still exists")
    # 提示在 f-string 之前算好再拼上去, 所以窗口要往前带一点。
    block = src[max(0, i - 400):i + 900]
    check("_lineage_hint" in block, "the [REQ ] line includes the lineage hint")
    check('level="debug"' in src[i:i + 900], "the [REQ ] line is still debug level")
    # 提示必须挂在 debug 分支里: 默认(prod)日志一个字节都不该多
    head = src[max(0, i - 400):i]
    check("if self.debug" in head, "the hint is built only when debug is on")


def main():
    for fn in (test_absent_is_empty,
               test_conversation_only,
               test_subagent_lineage,
               test_compaction_flag,
               test_never_raises,
               test_length_capped,
               test_wired_into_req_line):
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
