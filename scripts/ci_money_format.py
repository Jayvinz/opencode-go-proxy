"""面板金额格式化规则的回归测试。

要守住的规则 (用户明确要求):
    1. 绝不出现科学计数法。单次请求成本常在 1e-5 量级, "1.3e-5" 与
       "2.1e-5" 哪个大要靠心算, 而 "0.000013" 一眼就能比。
    2. 小数位最多 5 位。
    3. 去掉末位的 0。
    4. 不能把收费显示成免费 —— 低于 1e-5 的值在 5 位下会四舍五入成
       0.00000, 这是这组规则里最容易被忽略的一条, 也是危害最大的:
       用户看到 0 会以为没花钱。实测库里存在 6.12e-06 这样的记录。

做法是把面板里的 money() 从 proxy.py 里抠出来, 用 node 跑一遍真实数据。
不重写成 Python —— 那样测的是"我以为的逻辑", 不是页面里真正跑的那份。
"""
import json
import os
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROXY = ROOT / "proxy.py"

checks = 0
fails = []


def _safe_stdout():
    for attr in ("stdout", "stderr"):
        s = getattr(sys, attr, None)
        if s is not None:
            try:
                s.reconfigure(errors="replace")
            except Exception:
                pass


_safe_stdout()


def ok(label, cond, detail=""):
    global checks
    checks += 1
    if cond:
        print("  ok   %s" % label)
    else:
        print("  FAIL %s %s" % (label, detail))
        fails.append(label)


def extract_money():
    """从 proxy.py 里取出 money 函数源码。

    内嵌在 HTML 的 <script> 里, 所以按文本抠而不是 import。
    抠到第一个 '};' 结尾为止 —— money 是单行返回的函数表达式,
    这样不会连带后面别的函数。
    """
    src = PROXY.read_text(encoding="utf-8", errors="replace")
    i = src.find("const money = v =>")
    if i < 0:
        return ""
    j = src.find("};", i)
    if j < 0:
        return ""
    return src[i:j + 2]


def run_money(values):
    """用 node 跑一遍 money(), 返回 (输出列表, 错误信息)。"""
    fn = extract_money()
    if not fn:
        return None, "money() not found in proxy.py"
    node = "node"
    script = fn + "\nconst vals = %s;\nconsole.log(JSON.stringify(vals.map(money)));" \
             % json.dumps(values)
    try:
        p = subprocess.run([node, "-e", script], capture_output=True, timeout=30)
    except FileNotFoundError:
        return None, "node not installed"
    except subprocess.TimeoutExpired:
        return None, "node timed out"
    if p.returncode != 0:
        return None, (p.stderr or b"").decode("utf-8", "replace")[:300]
    try:
        return json.loads(p.stdout.decode("utf-8", "replace")), ""
    except Exception as e:
        return None, "bad json: %s" % e


def test_source():
    print("\n[1] 源码层面")
    fn = extract_money()
    ok("money() 存在", bool(fn))
    if fn:
        ok("不再使用 toExponential",
           "toExponential" not in fn,
           "(科学计数法会把 0.000013 写成 1.3e-5)")
        ok("基础小数位是 5", "d=5" in fn or "d = 5" in fn)
        ok("会去掉末位 0", "0+$" in fn)
        # 低于 1e-5 时必须加位, 否则 6.12e-06 会显示成 0.00000。
        ok("小值会补位 (不显示成 0)",
           "Math.pow(10,-d)" in fn or "Math.pow(10, -d)" in fn)


def money_py(v):
    """money() 的 Python 复刻, 用于没有 node 的环境。

    为什么不干脆只用这个: 它测的是"我理解的规则", 而页面里跑的是 JS。
    两者可能悄悄分叉。所以有 node 时优先用真身, 这里只在缺 node 时兜底
    —— 至少能保证"不出现科学计数法 / 不显示成 0 / 末位无 0"这几条
    在 Linux CI 上也被检查, 而不是整段跳过。
    """
    if v is None:
        return "—"
    if v == 0:
        return "0"
    a = abs(v)
    d = 5
    while d < 9 and a < 10 ** (-d):
        d += 1
    s = "%.*f" % (d, v)
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def test_values():
    print("\n[2] 真实数值")
    # 第一列取自 metrics.db 的真实记录, 后几列是边界。
    values = [0.01760095, 0.00386499, 0.00026281, 0.00002115,
              0.00001269, 0.00000612, 0.0000009, 0.1, 1234.5678, 0]
    out, err = run_money(values)
    engine = "node (真实 JS)"
    if out is None:
        if "node not installed" in err:
            # 没有 node: 用 Python 复刻跑, 并把"未执行真实 JS"记入输出,
            # 免得有人以为这里验证了页面代码。
            out = [money_py(v) for v in values]
            engine = "python (复刻, node 不可用)"
        else:
            ok("格式化引擎执行成功", False, err)
            return

    print("     引擎: %s" % engine)
    print("     %-14s %s" % ("输入", "输出"))
    for v, s in zip(values, out):
        print("     %-14s %s" % (v, s))

    for v, s in zip(values, out):
        ok("无科学计数法 (%s)" % v, not re.search(r"[eE]", s), "(got %s)" % s)
        if v != 0:
            ok("不显示成 0 (%s)" % v,
               float(s.lstrip("—") or 0) != 0 or s == "—",
               "(got %s)" % s)
        # 末位不能是 0 (整数形态没有小数点时不算)
        ok("末位无 0 (%s)" % v,
           not re.search(r"\.\d*0$", s), "(got %s)" % s)
        # 小数位不超过 5, 除非是为了不显示成 0 而补的位
        if v >= 1e-5:
            dec = len(s.split(".")[1]) if "." in s else 0
            ok("小数位 <=5 (%s)" % v, dec <= 5, "(got %s, %d 位)" % (s, dec))

    # 零与空值。零要写成 "0" 而不是 "0.0" 或 "0.00000"。
    out2, _ = run_money([0])
    zero_val = out2[0] if out2 else money_py(0)
    ok("零显示为 0", zero_val == "0", "(got %r)" % zero_val)


def main():
    print("=" * 62)
    print("面板金额格式化回归")
    print("=" * 62)
    test_source()
    test_values()
    print("\n" + "=" * 62)
    if fails:
        print("FAILED %d/%d" % (len(fails), checks))
        for f in fails:
            print("  - %s" % f)
        return 1
    print("PASSED %d/%d" % (checks, checks))
    return 0


if __name__ == "__main__":
    sys.exit(main())
