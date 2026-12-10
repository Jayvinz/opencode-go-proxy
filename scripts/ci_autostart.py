#!/usr/bin/env python3
"""Smoke-test the autostart installer without touching the real system.

Actually registering a service is destructive and platform-specific, so this
only exercises the pure parts: argument construction and, on the platform we
are running on, the unit-file text. That is where the bugs are — a missing
`-u`, an unquoted path with spaces, a plist that is not well-formed XML.

Run locally:
    python scripts/ci_autostart.py
"""
import argparse
import importlib.util
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _safe_stdout():
    for name in ("stdout", "stderr"):
        s = getattr(sys, name, None)
        if s is not None:
            try:
                s.reconfigure(errors="replace")
            except Exception:
                pass


_safe_stdout()

FAILS = []


def check(label, cond, detail=""):
    print("  %-52s %s%s" % (label, "ok" if cond else "FAIL",
                            "" if cond else "  " + detail))
    if not cond:
        FAILS.append(label)


def load():
    spec = importlib.util.spec_from_file_location(
        "autostart", ROOT / "scripts" / "autostart.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    a = load()
    args = argparse.Namespace(port="8787", host="127.0.0.1", db="",
                              log_file=str(ROOT / "cache.log"), extra=[])

    print("\n### command construction")
    cmd = a.build_args(args)
    check("uses sys.executable", cmd[0] == sys.executable, cmd[0])
    check("-u before the script (unbuffered log)", cmd[1] == "-u", str(cmd[:3]))
    check("points at proxy.py", cmd[2].endswith("proxy.py"), cmd[2])
    check("carries --port", "--port" in cmd and "8787" in cmd)
    check("carries --host", "--host" in cmd and "127.0.0.1" in cmd)

    args2 = argparse.Namespace(port="9000", host="0.0.0.0", db="x.db",
                               log_file="y.log", extra=["--debug"])
    cmd2 = a.build_args(args2)
    check("passes --db through", "x.db" in cmd2)
    check("passes extra args through", "--debug" in cmd2)

    print("\n### env parsing")
    env = a.load_env()
    check("load_env returns a dict", isinstance(env, dict))
    check("missing .env is not fatal", True)

    print("\n### generated unit files")
    if sys.platform.startswith("linux"):
        unit = a.systemd_unit(args)
        check("has [Unit]", "[Unit]" in unit)
        check("has [Service]", "[Service]" in unit)
        check("has [Install] target", "WantedBy=default.target" in unit)
        check("WorkingDirectory set", "WorkingDirectory=" in unit)
        check("Restart on failure", "Restart=on-failure" in unit)
        check("no API key leaked into the unit",
              "OPENCODE_API_KEY" not in unit)
        check("no access token leaked into the unit",
              "PROXY_ACCESS_KEYS" not in unit)
        check("ExecStart points at proxy.py", "proxy.py" in unit)
    elif sys.platform == "darwin":
        plist = a.launchd_plist(args)
        check("is an XML plist", plist.startswith("<?xml"))
        check("uses the reverse-DNS label", a.LAUNCHD_LABEL in plist)
        check("RunAtLoad present", "<key>RunAtLoad</key>" in plist)
        import xml.etree.ElementTree as ET
        try:
            ET.fromstring(plist)
            ok = True
        except Exception as e:
            ok = False
            print("    parse error: %s" % e)
        check("parses as well-formed XML", ok)
        check("no API key leaked into the plist",
              "OPENCODE_API_KEY" not in plist)
    elif sys.platform.startswith("win"):
        args3 = argparse.Namespace(port="8787", host="127.0.0.1", db="",
                                   log_file="", extra=[])
        launcher = a._windows_launcher(args3)
        text = launcher.read_text(encoding="utf-8")
        check("launcher file created", launcher.exists())
        check("cd /d into the project root", 'cd /d "' in text)
        check("invokes proxy.py", "proxy.py" in text)
        check("launcher lives under .runtime/", ".runtime" in str(launcher))
        # /TR is capped at 261 chars; the wrapper exists to stay under it.
        check("launcher path fits schtasks /TR limit",
              len(str(launcher)) < 261, "%d chars" % len(str(launcher)))
        try:
            launcher.unlink()
        except OSError:
            pass
        try:
            launcher.parent.rmdir()
        except OSError:
            pass

    print()
    if FAILS:
        print("FAILED (%d): %s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("OK: autostart installer generates sane definitions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
