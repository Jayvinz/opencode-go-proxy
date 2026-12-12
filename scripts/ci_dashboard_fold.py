"""面板可折叠模块的回归测试。

要守住的东西:
    1. 折叠按钮与它控制的容器必须对得上 (aria-controls -> id), 否则点了没反应,
       而且没有任何视觉提示说它坏了。
    2. 状态存在 aria-expanded 上, 不是只靠一个 class —— 读屏和键盘读的是它。
    3. 展开状态要能记住 (localStorage), 刷新后不该跳回展开。
    4. 整块 <script> 必须能过 node --check。面板是一大坨内嵌 JS, 一个多余字符
       就会让整个页面白屏, 而之前没有任何测试碰它。

第 4 条是顺带补的: 之前改面板只跑 ci_money_format (它只抠 money 一个函数),
语法错误在别处根本发现不了。
"""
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


def main():
    src = PROXY.read_text(encoding="utf-8", errors="replace")

    # ---- 1. 折叠按钮与容器的对应关系 ----
    # 不写死数量: 以后再加折叠模块, 这条检查自动覆盖到。
    # 属性顺序和换行都不该影响判定, 所以先整块抠标签再逐个取属性。
    buttons = []
    for tag in re.findall(r"<button\b[^>]*>", src, re.S):
        m = re.search(r'data-fold="([^"]+)"', tag)
        if not m:
            continue
        ctl = re.search(r'aria-controls="([^"]+)"', tag)
        exp = re.search(r'aria-expanded="([^"]+)"', tag)
        buttons.append((m.group(1),
                        ctl.group(1) if ctl else "",
                        exp.group(1) if exp else ""))
    ok("找到折叠按钮", len(buttons) >= 1, "buttons=%d" % len(buttons))

    ids = re.findall(r'\bid="([^"]+)"', src)
    for fold, target, expanded in buttons:
        ok("折叠 %s: aria-expanded 初值为 true" % fold,
           expanded == "true", "expanded=%r" % expanded)
        n = ids.count(target)
        ok("折叠 %s: 控制目标 #%s 存在且唯一" % (fold, target), n == 1,
           "count=%d" % n)
        ok("折叠 %s: 状态键有名字" % fold, fold.strip() != "")

    # ---- 2. 逐模型汇总那个模块具体接上了 ----
    ok("逐模型汇总改为按钮标题",
       re.search(r'<h2><button[^>]*data-fold="model"', src) is not None)
    ok("逐模型汇总的表格容器带 id=body-model",
       re.search(r'<div class="twrap" id="body-model"', src) is not None)

    # ---- 3. 交互与持久化 ----
    ok("点击切换 aria-expanded",
       "setAttribute('aria-expanded'" in src)
    ok("切换后同步 hidden (真的藏起来, 不是只改样式)",
       "body.hidden = !open" in src)
    ok("展开状态写入 localStorage", "localStorage.setItem(key" in src)
    ok("localStorage 有 try/catch (隐私模式会丢异常)",
       re.search(r"try \{ saved = localStorage\.getItem", src) is not None)
    ok("hidden 的 .twrap 确实不显示",
       ".twrap[hidden]{display:none}" in src)

    # ---- 4. 内嵌脚本语法 ----
    i = src.find("<script>")
    j = src.find("</script>", i)
    js = src[i + len("<script>"):j] if (i >= 0 and j > i) else ""
    ok("取到内嵌脚本", len(js) > 5000, "len=%d" % len(js))
    tmp = ROOT / ".workbuddy" / "_dashboard_check.js"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(js, encoding="utf-8")
    try:
        r = subprocess.run(["node", "--check", str(tmp)],
                           capture_output=True, text=True, timeout=60)
        ok("面板 JS 通过 node --check", r.returncode == 0,
           (r.stderr or "").strip()[:300])
    except FileNotFoundError:
        ok("面板 JS 通过 node --check", False, "node 未安装, 跳过不了 — 需要它")
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass

    print("\n%d checks, %d failed" % (checks, len(fails)))
    if fails:
        for f in fails:
            print("  - %s" % f)
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
