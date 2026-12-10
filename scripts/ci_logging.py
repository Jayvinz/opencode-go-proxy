#!/usr/bin/env python3
"""Verify the log system: level split, rotation, and line atomicity.

Three things can silently rot here, and none of them are visible at runtime
until you actually need the log:

  1. prod leaks debug noise. The whole point of `--log-mode prod` is that a
     week-long run stays greppable. If a refactor drops the level filter, the
     file quietly grows by a factor of ten and nobody notices until disk full.
  2. rotation never fires, or fires wrong. A rotation bug is invisible until
     the process has been up for days — exactly when you cannot reproduce it.
  3. lines interleave under concurrency. This is a threading server; without
     a lock, two streaming requests writing at once produce half-lines that
     are unparseable after the fact.

Run locally:
    python scripts/ci_logging.py
"""
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
MOCK_PORT = 8899
PROXY_PORT = 8794

FAILURES = []


def _safe_stdout():
    for name in ("stdout", "stderr"):
        s = getattr(sys, name, None)
        if s is not None:
            try:
                s.reconfigure(errors="replace")
            except Exception:
                pass


_safe_stdout()


def check(label, ok, detail=""):
    print("  %-52s %s%s" % (label, "ok" if ok else "FAIL",
                            "" if ok else "   <-- " + detail))
    if not ok:
        FAILURES.append("%s (%s)" % (label, detail))


def load_proxy():
    """Import proxy.py as a module without running main()."""
    spec = importlib.util.spec_from_file_location("px", ROOT / "proxy.py")
    px = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(px)
    return px


# --------------------------------------------------------------- rotation

def test_rotation():
    print("\n### RotatingLog (unit)")
    px = load_proxy()
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ci_log_"))
    try:
        # Small ceiling so a handful of lines forces several rotations.
        max_bytes, backups = 400, 2
        path = tmp / "app.log"
        log = px.RotatingLog(str(path), max_bytes=max_bytes, backups=backups)

        line = "x" * 60          # 61 bytes with the newline
        for _ in range(40):
            log.write(line)

        check("rotated at least once", log.rotations > 0, "rotations=%d" % log.rotations)
        check(".1 exists", pathlib.Path(str(path) + ".1").exists())
        check(".2 exists", pathlib.Path(str(path) + ".2").exists())
        # backups=2 means .1 and .2; a .3 would mean the cap leaked.
        check(".3 absent (backups honoured)",
              not pathlib.Path(str(path) + ".3").exists())

        # No single file may exceed the ceiling by more than one line: the
        # size check happens before the write, so the file can only overshoot
        # if a single line is itself larger than max_bytes.
        files = [path] + [pathlib.Path(str(path) + "." + str(i))
                          for i in range(1, backups + 1)]
        worst = max((f.stat().st_size for f in files if f.exists()), default=0)
        check("no file larger than max_bytes + one line",
              worst <= max_bytes + len(line) + 1,
              "worst=%d, limit=%d" % (worst, max_bytes + len(line) + 1))

        # Total footprint is the real cost. Four times the ceiling is the
        # documented bound (max_bytes * (backups + 1)) plus one line each.
        total = sum(f.stat().st_size for f in files if f.exists())
        bound = (max_bytes + len(line) + 1) * (backups + 1)
        check("total footprint bounded", total <= bound,
              "total=%d, bound=%d" % (total, bound))
        log._fh.close()

        # backups=0 must truncate rather than archive, otherwise the cap does
        # not hold at all.
        path2 = tmp / "none.log"
        log2 = px.RotatingLog(str(path2), max_bytes=200, backups=0)
        for _ in range(20):
            log2.write(line)
        check("backups=0 leaves no archive",
              not pathlib.Path(str(path2) + ".1").exists())
        check("backups=0 still rotates", log2.rotations > 0,
              "rotations=%d" % log2.rotations)
        check("backups=0 current file small", path2.stat().st_size <= 200,
              "size=%d" % path2.stat().st_size)
        log2._fh.close()

        # max_bytes=0 means "no ceiling": must never rotate.
        path3 = tmp / "noca.log"
        log3 = px.RotatingLog(str(path3), max_bytes=0, backups=3)
        for _ in range(50):
            log3.write(line)
        check("max_bytes=0 never rotates", log3.rotations == 0,
              "rotations=%d" % log3.rotations)
        log3._fh.close()

        # Appending must not truncate: the pre-restart context is the most
        # valuable thing in the file when debugging a crash.
        path4 = tmp / "keep.log"
        path4.write_text("PREVIOUS RUN\n", encoding="utf-8")
        log4 = px.RotatingLog(str(path4), max_bytes=1 << 20, backups=3)
        log4.write("new line")
        log4._fh.close()
        kept = path4.read_text(encoding="utf-8")
        check("restart appends, does not truncate",
              kept.startswith("PREVIOUS RUN") and "new line" in kept, kept[:40])
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)


# ------------------------------------------------------------ level split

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


def _call(url, msgs, stream):
    body = json.dumps({"model": "mock-m", "messages": msgs,
                       "stream": stream}).encode()
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def _run_mode(mode, body_msgs, workdir):
    """Start mock + proxy in the given log mode, drive traffic, return text."""
    env = dict(os.environ)
    env.update({
        "OPENCODE_API_KEY": "dummy",
        "OPENCODE_UPSTREAM":
            "http://127.0.0.1:%d/v1/chat/completions" % MOCK_PORT,
        "OPENCODE_UPSTREAM_MODELS":
            "http://127.0.0.1:%d/v1/models" % MOCK_PORT,
        "PYTHONUNBUFFERED": "1",
    })
    env.pop("PROXY_ACCESS_KEYS", None)
    # 不读部署目录的 .env, 否则生产口令会让驱动流量的请求 401。
    env["PROXY_NO_DOTENV"] = "1"
    log_path = workdir / ("%s.log" % mode)
    db_path = workdir / ("%s.db" % mode)
    for p in (log_path, db_path):
        try:
            p.unlink()
        except OSError:
            pass

    procs = []
    try:
        procs.append(subprocess.Popen(
            [sys.executable, str(ROOT / "mock_cache_upstream.py"),
             "--port", str(MOCK_PORT)],
            cwd=str(ROOT), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT))
        procs.append(subprocess.Popen(
            [sys.executable, str(ROOT / "proxy.py"),
             "--port", str(PROXY_PORT), "--db", str(db_path), "--no-sync",
             "--log-mode", mode, "--log-file", str(log_path)],
            cwd=str(ROOT), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT))

        if not wait_http("http://127.0.0.1:%d/health" % PROXY_PORT):
            check("proxy started (%s)" % mode, False, "health never answered")
            return ""

        url = "http://127.0.0.1:%d/v1/chat/completions" % PROXY_PORT
        # Non-stream first: that path cannot split ttft from generation, so
        # `decode` must be flagged with `~`.
        _call(url, body_msgs, stream=False)
        # Streaming call: here gen_ms is real, so no tilde.
        _call(url, body_msgs, stream=True)
        # Warm the pool so at least one `conn=reuse` shows up.
        _call(url, body_msgs, stream=True)

        # Concurrency: 8 simultaneous streaming requests. Without the lock,
        # partial lines would interleave and the assertions below would find
        # a line that does not start with a timestamp.
        errs = []

        def worker():
            try:
                _call(url, body_msgs, stream=True)
            except Exception as e:      # noqa: BLE001
                errs.append(e)

        ts = [threading.Thread(target=worker) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=40)
        check("concurrent requests all succeeded (%s)" % mode, not errs,
              repr(errs[:2]))

        # The diagnosis line is emitted around response flush; give the
        # writer a beat so the file is complete.
        time.sleep(1.2)
        return log_path.read_text(encoding="utf-8", errors="replace") \
            if log_path.exists() else ""
    finally:
        for p in procs:
            try:
                p.terminate()
                p.wait(timeout=5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        for suffix in ("", "-wal", "-shm"):
            try:
                pathlib.Path(str(db_path) + suffix).unlink()
            except OSError:
                pass


TS_RE = re.compile(r"^\d\d-\d\d \d\d:\d\d:\d\d ")


def test_modes(tmp):
    body = "prefix cache verification text. " * 300
    msgs = [{"role": "system", "content": "You are helpful."},
            {"role": "user", "content": body}]

    print("\n### prod mode")
    prod = _run_mode("prod", msgs, tmp)
    check("[CACHE] verdict present", "[CACHE]" in prod)
    # These three are the debug-only surface. Any of them leaking means the
    # level filter regressed and long-running logs stop being greppable.
    check("[TIME] suppressed", "[TIME]" not in prod)
    check("[REQ ] suppressed", "[REQ ]" not in prod)
    check("[UP  ] suppressed", "[UP  ]" not in prod)
    check("startup banner present", "启动" in prod or "=====" in prod)

    print("\n### debug mode")
    dbg = _run_mode("debug", msgs, tmp)
    check("[CACHE] verdict present", "[CACHE]" in dbg)
    check("[TIME] emitted", "[TIME]" in dbg)
    check("[REQ ] emitted", "[REQ ]" in dbg)
    check("[UP  ] emitted", "[UP  ]" in dbg)
    check("connection reuse visible", "conn=reuse" in dbg)
    # Non-stream approximations carry the tilde; streaming ones must not, or
    # the marker stops meaning anything.
    check("non-stream decode flagged with ~", "decode=~" in dbg)
    check("streaming decode not flagged",
          any("decode=" in ln and "decode=~" not in ln
              for ln in dbg.splitlines()))
    check("token counts populated", re.search(r"\bout=[1-9]", dbg) is not None)

    print("\n### line atomicity under concurrency")
    for mode, text in (("prod", prod), ("debug", dbg)):
        bad = [ln for ln in text.splitlines()
               if ln.strip() and not TS_RE.match(ln)
               and not ln.startswith("=====")]
        check("%s: every line starts with a timestamp" % mode, not bad,
              "first offender: %r" % (bad[0][:70] if bad else ""))


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ci_logging_"))
    try:
        test_rotation()
        test_modes(tmp)
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)

    print()
    if FAILURES:
        print("FAILED (%d):" % len(FAILURES))
        for f in FAILURES:
            print("  " + f)
        return 1
    print("OK: log levels, rotation and line atomicity behave as documented")
    return 0


if __name__ == "__main__":
    sys.exit(main())
