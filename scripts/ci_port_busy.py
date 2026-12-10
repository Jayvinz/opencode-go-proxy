"""端口占用检测的回归测试。

这个测试要守住的核心契约只有一句:
    端口被占时, 进程必须**立刻退出(码 1)**, 并在控制台和日志里
    明确说出"谁占着端口", 而不是抛一个 OSError 让用户去猜。

为什么值得单独写一个测试文件:
    这条路径只在启动的一瞬间走到, 平时所有测试都跑不到它。而它一旦退化,
    症状是"服务看起来起来了、面板时好时坏" —— 那个 bug 我们排查了整整
    一轮, 代价远高于写这个文件。几个容易退化的点:

      1. `allow_reuse_address` 被谁改回 True。Windows 上这会让第二个实例
         **静默绑定成功**, 冲突不再暴露, 于是所有断言都还是要过。
      2. 报错只打 PID 不打进程名/路径。用户拿到 PID 仍然不知道该杀谁。
      3. 失败信息只打控制台不写日志。自启场景没有控制台, 事后无法归因。
      4. 探测顺序反了: 先 create_server 再探测, 那 OSError 会先抛出,
         我们的报告根本没机会打印。

用法: python scripts/ci_port_busy.py
"""

import os
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROXY = ROOT / "proxy.py"

checks = 0
fails = []


def _safe_stdout():
    """把控制台编码设为"解不出的字符不崩"。

    为什么必须有: Windows 的默认控制台是 GBK/cp936, 而本脚本的进度标签
    和被测程序输出都是中文。CI 上就撞过一次 —— 打印中文标签时抛
    UnicodeEncodeError: 'charmap' codec can't encode, 整个测试以
    traceback 结束, 看起来像"端口检测坏了", 实际只是输出编码。
    errors="replace" 让打不出的字符变成 '?', 测试结论仍然可信。
    """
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


def free_port():
    """让内核分配一个空闲端口, 再立刻释放。

    不能硬编码端口: CI 上并行跑的作业可能撞车, 撞车会导致"测试莫名失败",
    比不测更糟。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def reserve(port):
    """占住端口, 返回 socket。

    用 SO_EXCLUSIVEADDRUSE 而不是默认行为: Windows 上不独占的话, 被测进程
    可能也绑得上, 测试就假通过了。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name == "nt":
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        except (AttributeError, OSError):
            pass
    s.bind(("127.0.0.1", port))
    s.listen(5)
    return s


# 用一个**独立子进程**去占端口, 而不是在本进程里 bind。
# 理由: 真实场景里占用者是别的进程, 而"本进程内 bind"会让占用者的 PID
# 恰好等于测试自己的 PID —— 那样断言"找到了正确的 PID"其实什么都没验证。
# 子进程的方式可以硬断言"报告里的 PID 精确等于占位进程的 PID"。
OCCUPIER = r"""
import socket, sys, time
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    s.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", 4), 1)
except OSError:
    pass
s.bind(("127.0.0.1", int(sys.argv[1])))
s.listen(5)
sys.stdout.write("ready\n")
sys.stdout.flush()
time.sleep(120)
"""


def start_occupier(port):
    """起一个子进程占住端口, 返回 (Popen, pid)。等它真的 bind 完再返回。"""
    p = subprocess.Popen([sys.executable, "-c", OCCUPIER, str(port)],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    # 等到它报告 ready, 否则被测进程可能比它先跑, 变成"端口还空着"。
    line = p.stdout.readline().decode("utf-8", "replace").strip()
    if line != "ready":
        p.kill()
        raise RuntimeError("occupier failed to bind port %d" % port)
    return p


def _child_env():
    """给子进程的环境: 强制 UTF-8 输出。

    为什么不能沿用父进程的编码:
        Windows 中文控制台默认 cp936, 子进程会按 GBK 输出。而这里是
        `capture_output` 拿到的 bytes, 父进程一律按 UTF-8 解码 —— 于是
        中文全变成替换符, 断言 "输出里有 '启动失败'" 就假失败。
        显式约定 UTF-8 之后, 父子的解码方式一致, 与平台控制台编码无关。
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTHONLEGACYWINDOWSSTDIO", None)
    # 不读部署目录的 .env: 里面的 HOST/PORT 会盖掉用例显式传的端口,
    # 于是"端口被占"测到的是 .env 里那个端口, 结论就不成立了。
    env["PROXY_NO_DOTENV"] = "1"
    return env


def run_proxy(port, logfile):
    """在给定端口上启动代理, 返回 (退出码, stdout+stderr)。"""
    cmd = [sys.executable, str(PROXY), "--port", str(port),
           "--host", "127.0.0.1", "--no-sync", "--log-file", logfile]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=60,
                           env=_child_env())
        out = (p.stdout or b"").decode("utf-8", "replace") + \
              (p.stderr or b"").decode("utf-8", "replace")
        return p.returncode, out
    except subprocess.TimeoutExpired:
        # 超时说明它没有退出 —— 对"端口被占"这个场景, 这就是失败。
        return None, "<timeout>"


def test_busy_port():
    print("\n[1] 端口被其他进程占用时必须退出")
    port = free_port()
    occupier = start_occupier(port)
    tmp = tempfile.mkdtemp(prefix="pgw_")
    logfile = os.path.join(tmp, "busy.log")
    try:
        code, out = run_proxy(port, logfile)

        ok("退出码为 1", code == 1, "(got %r)" % (code,))
        ok("提示端口无法绑定", "启动失败" in out and "无法绑定" in out)
        ok("说明端口号", str(port) in out)

        # --- 最关键: 必须能定位到人 ---
        ok("给出占用者的 PID", re.search(r"PID\s+\d+", out) is not None,
           "(no 'PID <n>' in output)")
        ok("给出进程名", "进程" in out)
        ok("给出可执行文件路径", "路径" in out)
        ok("给出启动时间", "启动于" in out)
        # 这三项来自同一次 CIM 查询, 应该同进同退。分开断言是为了让失败
        # 信息能指出缺的是哪一项 —— 实测过一次 PowerShell 超时导致后两项
        # 静默消失, 而那时只报"路径"一项缺失, 看不出是同一个根因。
        ok("身份信息完整 (路径与启动时间同时存在)",
           ("路径" in out) == ("启动于" in out),
           "(path=%s started=%s)" % ("路径" in out, "启动于" in out))
        ok("给出可直接执行的结束命令",
           ("taskkill /PID" in out) or ("kill -9" in out))

        # 报告里的 PID 必须**精确等于**占位进程 —— 这是整个功能的意义所在。
        # 只断言"有个数字"是不够的: 报错指向错误的进程比不报还糟。
        found = [int(x) for x in re.findall(r"PID\s+(\d+)", out)]
        ok("PID 精确命中占用者", occupier.pid in found,
           "(found=%r want=%d)" % (found, occupier.pid))
        ok("退出命令用的是占用者的 PID",
           ("taskkill /PID %d" % occupier.pid) in out
           or ("kill -9 %d" % occupier.pid) in out)

        # --- 落盘 ---
        ok("日志文件已创建", os.path.isfile(logfile))
        if os.path.isfile(logfile):
            with open(logfile, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            ok("日志含失败标记", "启动失败" in text)
            ok("日志含占用者 PID", ("PID      %d" % occupier.pid) in text
               or ("PID %d" % occupier.pid) in text)
            ok("日志含退出建议", "处理:" in text)
    finally:
        if occupier.poll() is None:
            occupier.kill()
        try:
            occupier.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def test_free_port():
    print("\n[2] 端口空闲时必须正常启动 (不误判)")
    port = free_port()
    tmp = tempfile.mkdtemp(prefix="pgw_")
    logfile = os.path.join(tmp, "ok.log")
    cmd = [sys.executable, str(PROXY), "--port", str(port),
           "--host", "127.0.0.1", "--no-sync", "--log-file", logfile]
    # 正常启动的进程会一直 serve_forever, 所以要让它自己被打断:
    # 等 /health 通了就说明绑定成功, 立刻杀掉。
    import urllib.request
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, env=_child_env())
    alive = False
    try:
        deadline = time.time() + 25
        while time.time() < deadline:
            if p.poll() is not None:
                break
            try:
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/health" % port, timeout=0.5) as r:
                    if r.status == 200:
                        alive = True
                        break
            except Exception:
                time.sleep(0.25)
        ok("空闲端口上能起来", alive)
    finally:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


def test_source_guards():
    """静态检查: 几个"改一行就静默失效"的点。"""
    print("\n[3] 源码层面的防线")
    src = PROXY.read_text(encoding="utf-8", errors="replace")

    # 这条是那个"双实例静默共存"bug 的直接开关。语义在两个平台上相反:
    #   Windows 上必须关 (否则两个进程能绑同一端口, 冲突不再暴露)
    #   POSIX 上必须开 (否则 TIME_WAIT 期间重绑失败, 重启服务会失败)
    # 所以断言的是"按平台分流", 不是某个固定值。
    ok("allow_reuse_address 未被无条件设为 True",
       "allow_reuse_address = True" not in src)
    ok("按平台设置 allow_reuse_address",
       'allow_reuse_address = (os.name != "nt")' in src)

    # POSIX 侧的 PID 查找不能只依赖 lsof: python:slim / alpine / distroless
    # 里没有它, 而那时恰恰最需要报出占用者。实测过这个失败 —— 报错退化成
    # "无法定位占用进程"。
    ok("POSIX 走 /proc 找 PID", "_proc_listener_pids" in src)
    ok("/proc 优先于 lsof",
       src.find("_proc_listener_pids(port)") < src.find('"lsof"'))

    # 探测必须在创建 server 之前, 否则 OSError 先抛出, 报告没机会跑。
    i_probe = src.find("port_is_free(args.host, args.port)")
    i_serve = src.find("srv = ThreadingHTTPServer(")
    ok("探测在创建 server 之前", 0 <= i_probe < i_serve,
       "(probe=%d serve=%d)" % (i_probe, i_serve))

    # 失败要退出, 不能只是打印然后继续 —— 继续的话后面 create_server
    # 会再抛一次 OSError, 用户看到两条互相矛盾的错。
    tail = src[i_probe:i_serve] if i_probe >= 0 and i_serve > i_probe else ""
    ok("探测失败后 sys.exit(1)", "sys.exit(1)" in tail)
    ok("探测失败后写日志", "log_file.write" in tail)

    # RotatingLog 只有 write(), 没有 flush()。在失败路径上调不存在的接口
    # 会把真正的错误盖成 AttributeError —— 而那正是用户最需要看到信息的一刻。
    cls_at = src.find("class RotatingLog")
    cls_end = src.find("\nclass ", cls_at + 1) if cls_at >= 0 else -1
    rotating = src[cls_at:cls_end] if cls_at >= 0 and cls_end > cls_at else ""
    ok("RotatingLog 确实没有 flush()", "def flush" not in rotating)
    ok("失败路径没有调用 flush()", "log_file.flush" not in tail)


def main():
    print("=" * 62)
    print("端口占用检测回归")
    print("=" * 62)

    test_source_guards()
    test_busy_port()
    test_free_port()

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
