#!/usr/bin/env python3
"""Per-request classification tags on the dashboard: agent / first turn / rollback.

A cache miss on this proxy is not one phenomenon. It is at least four, with
prices that differ by 15x:

    main        normal append, ~99% cached
    subagent    2 messages / 25k tokens, cold once -> ~$0.0023
    team        first turn replays the whole shared transcript (340k+) -> ~$0.03
    compacting  reads the full history to summarise it (388k) -> ~$0.04

Two more states *look* like misses in the numbers but are not: a conversation's
first request has `cached=0` by physics, and a rollback (history shorter than
the previous turn) makes the absolute `cached` count drop although the prefix is
intact. Without these three columns the dashboard shows a wall of 0% rows and
every investigation starts by grepping `cache.log`.

So requests grew `agent`, `first_turn`, `truncated`. This file pins:

  1. `X-Agent-Type` is normalised defensively (it reaches HTML and CSV).
  2. `first_turn` is judged from **stored history**, not memory: a restart must
     not relabel every live conversation as new.
  3. Old databases get the columns added on startup (ALTER TABLE, not a rebuild).
  4. The dashboard renders the tags and stays internally consistent (18 columns
     vs the empty-state colspan).
  5. The clipboard text carries the same information, so a pasted report is
     self-explanatory.

Run locally:
    python scripts/ci_request_tags.py
"""
import pathlib
import re
import sqlite3
import sys
import tempfile
import time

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


def ok(what, cond, why=""):
    check(cond, "%s (%s)" % (what, why) if why else what)


class Hdrs(dict):
    """Case-insensitive-ish stand-in for the email.Message the handler passes."""

    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


# ---------------------------------------------------------------------------
# 1. agent normalisation. The value is printed into HTML and into the CSV, and
#    comes from an untrusted client, so it is filtered rather than trusted.
# ---------------------------------------------------------------------------
def test_agent_normalised():
    ok("plain value kept", proxy._agent_type(Hdrs({"X-Agent-Type": "subagent"})) == "subagent")
    ok("uppercase folded", proxy._agent_type(Hdrs({"X-Agent-Type": "MAIN"})) == "main")
    ok("padding stripped", proxy._agent_type(Hdrs({"X-Agent-Type": "  team \t"})) == "team")
    ok("compacting survives intact (10 chars, not truncated to 8)",
       proxy._agent_type(Hdrs({"X-Agent-Type": "compacting"})) == "compacting")


def test_agent_defensive():
    ok("missing header -> empty", proxy._agent_type(Hdrs()) == "")
    ok("None headers -> empty", proxy._agent_type(None) == "")
    ok("non-string -> empty", proxy._agent_type(Hdrs({"X-Agent-Type": ["a"]})) == "")
    ok("blank -> empty", proxy._agent_type(Hdrs({"X-Agent-Type": "   "})) == "")
    ok("length capped at 24",
       len(proxy._agent_type(Hdrs({"X-Agent-Type": "x" * 200}))) == 24)

    # 这个值会进 HTML 属性与 CSV 单元格。只要不出现引号/尖括号/逗号,
    # 前端 esc() + CSV 引号就足够; 归一化在这里做第一道。
    got = proxy._agent_type(Hdrs({"X-Agent-Type": '<script>"a,b"&c'}))
    ok("HTML/CSV metacharacters removed", got == "scriptabc", "got %r" % got)

    # str.isalnum() 对中文、全角字母、带重音的字母都是 True —— 用它做白名单
    # 会漏掉一整类字符, 而那些值会原样进面板列和 CSV。
    ok("non-ASCII letters are dropped, not just punctuation",
       proxy._agent_type(Hdrs({"X-Agent-Type": "中文ＡＢé"})) == "")
    ok("ASCII digits and ._- survive",
       proxy._agent_type(Hdrs({"X-Agent-Type": "a1.b-c_9"})) == "a1.b-c_9")

    class Boom:
        def get(self, key, default=None):
            raise RuntimeError("header parser exploded")

    ok("a raising header map must not bubble up", proxy._agent_type(Boom()) == "")


# ---------------------------------------------------------------------------
# 2. first_turn comes from stored history.
# ---------------------------------------------------------------------------
def test_first_turn_from_store():
    tmp = tempfile.mkdtemp(prefix="ocp-tags-")
    try:
        path = str(pathlib.Path(tmp) / "t.db")
        st = proxy.Store(path)
        ok("first sighting of a sid is the first turn", st.touch_sid("ses_a") is True)
        st.begin(rid="r1", sid="ses_a", first_turn=1)
        ok("second sighting is not", st.touch_sid("ses_a") is False)
        ok("a different sid is still a first turn", st.touch_sid("ses_b") is True)
        ok("empty sid is never a first turn", st.touch_sid("") is False)
        st.flush(force=True)

        # 重启: 新 Store 从库里载入见过的 sid —— 否则每次重启, 所有活跃会话
        # 的第一条请求都会被标成"首轮", 而这个标签的全部意义就是"cached=0
        # 属正常", 误标等于把它变成噪音。
        st.close()
        st2 = proxy.Store(path)
        ok("survives a restart (loaded from the database)",
           st2.touch_sid("ses_a") is False)
        ok("a brand new sid after restart is still new", st2.touch_sid("ses_c") is True)
        st2.close()
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 3. Schema: fresh databases get the columns; old ones are migrated in place.
# ---------------------------------------------------------------------------
def test_schema_columns():
    tmp = tempfile.mkdtemp(prefix="ocp-tags-")
    try:
        path = str(pathlib.Path(tmp) / "old.db")
        # 造一个"改造前"的库: 只有最老的几列, 没有任何 tag 列。
        c = sqlite3.connect(path)
        c.execute("""CREATE TABLE requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, rid TEXT NOT NULL,
            ts REAL NOT NULL, model TEXT NOT NULL DEFAULT '',
            stream INTEGER NOT NULL DEFAULT 0, status INTEGER,
            sid TEXT DEFAULT '', prompt_tokens INTEGER DEFAULT 0,
            cached_tokens INTEGER DEFAULT 0, in_flight INTEGER DEFAULT 1)""")
        c.execute("INSERT INTO requests (rid, ts, model, sid) VALUES ('x', ?, 'm', 'ses_old')",
                  (time.time() - 60,))
        c.commit()
        c.close()

        st = proxy.Store(path)
        st.flush(force=True)
        cols = {r[1] for r in st._reader().execute("PRAGMA table_info(requests)")}
        for col in ("agent", "first_turn", "truncated", "compressed"):
            ok("old database gains column %r" % col, col in cols)
        row = st._reader().execute(
            "SELECT agent, first_turn, truncated, compressed "
            "FROM requests WHERE rid='x'").fetchone()
        ok("existing rows default to empty agent", row[0] == "")
        ok("existing rows default to first_turn=0", row[1] == 0)
        ok("existing rows default to truncated=0", row[2] == 0)
        ok("existing rows default to compressed=0", row[3] == 0)
        # 老库里已经有 ses_old, 所以它不该被当成新会话。
        ok("migration also seeds the seen-sid set",
           st.touch_sid("ses_old") is False)
        st.close()
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_begin_persists_tags():
    tmp = tempfile.mkdtemp(prefix="ocp-tags-")
    try:
        path = str(pathlib.Path(tmp) / "t.db")
        st = proxy.Store(path)
        st.begin(rid="a", sid="ses_1", agent="team", first_turn=1, truncated=0,
                 compressed=0)
        st.begin(rid="b", sid="ses_1", agent="compacting", first_turn=0, truncated=1,
                 compressed=1)
        st.flush(force=True)
        rows = st._reader().execute(
            "SELECT rid, agent, first_turn, truncated, compressed "
            "FROM requests ORDER BY id").fetchall()
        ok("agent stored", rows[0][1] == "team" and rows[1][1] == "compacting",
           "%r" % (rows,))
        ok("first_turn stored as 0/1",
           (rows[0][2], rows[1][2]) == (1, 0), "%r" % (rows,))
        ok("truncated stored as 0/1",
           (rows[0][3], rows[1][3]) == (0, 1), "%r" % (rows,))
        ok("compressed stored as 0/1",
           (rows[0][4], rows[1][4]) == (0, 1), "%r" % (rows,))
        st.close()
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 4. Wiring: the handler must actually fill them, and the truncation flag must
#    come from the diagnostic (which is the only place that knows the history
#    got shorter).
# ---------------------------------------------------------------------------
def test_wiring():
    src = (ROOT / "proxy.py").read_text(encoding="utf-8")
    i = src.find("agent_type = _agent_type(")
    ok("handler reads X-Agent-Type", i >= 0)
    seg = src[i:i + 1200]
    ok("truncation comes from the cache diagnostic",
       'diag.get("truncated")' in seg)
    ok("agent, truncation and compaction reach begin()",
       "agent=agent_type" in seg and "truncated=truncated" in seg
       and "compressed=compressed" in seg)
    ok("compaction flag comes from the diagnostic",
       'diag.get("compressed")' in seg)
    # "首轮"由 begin() 在它自己的锁内判定。请求路径再单独调 touch_sid 就是
    # 白白多一次加锁 —— 而且"必须先调"这种约定一改就容易忘, 忘了就永远
    # 报首轮, 而首轮标签的全部意义就是"cached=0 属正常"。
    ok("the request path does not take a second lock for first turn",
       "touch_sid(sid)" not in seg)
    ok("first turn is judged inside begin()",
       'cols.index("first_turn")' in src and "sid0 not in self._sids" in src)


def test_seen_sid_loading_is_bounded_and_safe():
    """载入必须①有界②失败不致命。

    标签是纯展示功能。指标库损坏 (或 requests 表被外部工具改动) 时, 最坏的
    结果应该是"首轮标记偏保守", 绝不该是代理起不来。
    """
    tmp = tempfile.mkdtemp(prefix="ocp-tags-")
    try:
        path = str(pathlib.Path(tmp) / "t.db")
        st = proxy.Store(path)
        now = time.time()
        # 窗口内一条, 窗口外一条 (老 31 天)。
        st.begin(rid="new", sid="ses_recent", ts=now - 3600)
        st.begin(rid="old", sid="ses_ancient", ts=now - 31 * 86400)
        st.flush(force=True)
        st.close()

        st2 = proxy.Store(path)
        ok("a conversation inside the window is remembered",
           st2.touch_sid("ses_recent") is False)
        ok("a conversation older than the window is not loaded "
           "(bounded memory beats a perfect label)", st2.touch_sid("ses_ancient") is True)
        st2.close()

        # 表被拿掉之后, 载入应退化成空集而不是抛异常。
        st3 = proxy.Store(path)
        st3._conn.execute("DROP TABLE requests")
        got = st3._load_seen_sids()
        ok("loading degrades to an empty set when the table is gone", got == set(),
           "%r" % (got,))
        st3.close()
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_begin_infers_first_turn():
    tmp = tempfile.mkdtemp(prefix="ocp-tags-")
    try:
        path = str(pathlib.Path(tmp) / "t.db")
        st = proxy.Store(path)
        st.begin(rid="a", sid="ses_z", agent="main")     # 不传 first_turn
        st.begin(rid="b", sid="ses_z", agent="main")
        st.begin(rid="c", sid="", agent="main")
        st.flush(force=True)
        got = dict(st._reader().execute(
            "SELECT rid, first_turn FROM requests").fetchall())
        ok("begin() infers the first turn by itself", got == {"a": 1, "b": 0, "c": 0},
           "%r" % (got,))
        st.close()
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 5. Dashboard rendering.
# ---------------------------------------------------------------------------
def test_dashboard():
    src = (ROOT / "proxy.py").read_text(encoding="utf-8")
    sec = src[src.find("<h2>请求明细"):]
    sec = sec[:sec.find("</table>")]
    thead = sec[sec.find("<thead>"):sec.find("</thead>")]
    ncol = len(re.findall(r"<th\b", thead))
    ok("request table has 18 columns", ncol == 18, "got %d" % ncol)
    ok("there is an Agent column header", ">Agent</th>" in thead)
    colspans = [int(x) for x in re.findall(r'<td colspan="(\d+)"', sec)]
    ok("empty-state colspan matches the header (adding a column silently breaks "
       "the empty table otherwise)",
       bool(colspans) and all(c == ncol for c in colspans),
       "colspan=%r header=%d" % (colspans, ncol))

    js = src[src.find("<script>"):src.find("</script>")]
    ok("row renders the agent pill", "pill ${agCls}" in js)
    ok("subagent / team / compacting get distinct colours",
       all(k in js for k in ("'sub'", "'team'", "'cmp'")))
    ok("first-turn badge rendered", 'class="pill ft"' in js)
    ok("rollback badge rendered", 'class="pill bk"' in js)
    ok("in-place compaction badge rendered", 'class="pill cp"' in js)
    ok("compaction badge explains the cut point", "压缩点" in js)
    ok("a missing agent shows a dash, not an empty pill",
       '<span class="dim">—</span>' in js)
    ok("long unknown agent values are clipped in the cell",
       "ag.length>12" in js)
    # 首轮与回退必须能解释"为什么这行是 0%", 否则标签只是装饰。
    ok("hover text explains why a first turn misses", "不算 miss" in js)
    ok("hover text explains rollback truncation", "前缀仍然完整" in js)

    # 复制文本: 粘给 agent 之后要能自证。
    ok("clipboard text carries the source line", "`来源  ${ag" in js)
    ok("clipboard text explains first turn", "会话首轮" in js)
    ok("clipboard text explains rollback", "历史回退" in js)
    ok("clipboard text explains in-place compaction", "原地压缩" in js)


def test_csv():
    src = (ROOT / "proxy.py").read_text(encoding="utf-8")
    i = src.find('w.writerow(["时间", "模型", "流式", "协议"')
    ok("CSV header includes the tags",
       i >= 0 and '"Agent", "首轮", "回退", "压缩"' in src[i:i + 220])
    j = src.find('r["agent"] or ""')
    ok("CSV rows carry the values", j > 0)


def test_api_exposes_fields():
    """`/api/requests` returns dict(row), so new columns flow through for free —
    but only if the SELECT is still `*`."""
    src = (ROOT / "proxy.py").read_text(encoding="utf-8")
    i = src.find("def requests(")
    seg = src[i:i + 1200]
    ok("request listing still selects all columns", "SELECT * FROM requests" in seg,
       "a column whitelist here would silently drop the new tags")


def main():
    for fn in (test_agent_normalised, test_agent_defensive,
               test_first_turn_from_store, test_schema_columns,
               test_begin_persists_tags, test_seen_sid_loading_is_bounded_and_safe,
               test_begin_infers_first_turn,
               test_wiring, test_dashboard, test_csv, test_api_exposes_fields):
        print("- %s" % fn.__name__)
        fn()

    print("\n%d checks, %d failed" % (CHECKS[0], len(FAILS)))
    if FAILS:
        print("FAILED:")
        for f in FAILS:
            print("  - %s" % f)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
