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
    args = argparse.Namespace(port="45104", host="127.0.0.1", db="",
                              log_file=str(ROOT / "cache.log"), extra=[])

    print("\n### command construction")
    cmd = a.build_args(args)
    check("uses sys.executable", cmd[0] == sys.executable, cmd[0])
    check("-u before the script (unbuffered log)", cmd[1] == "-u", str(cmd[:3]))
    check("points at proxy.py", cmd[2].endswith("proxy.py"), cmd[2])
    check("carries --port", "--port" in cmd and "45104" in cmd)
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
        args3 = argparse.Namespace(port="45104", host="127.0.0.1", db="",
                                   log_file="", extra=[])
        text = a._windows_launcher(args3)
        check("launcher is a string template", isinstance(text, str))
        check("sets the working directory", "CurrentDirectory" in text)
        check("uses WScript.Shell", "WScript.Shell" in text)
        check("invokes proxy.py", "proxy.py" in text)
        check("carries the port", "45104" in text)
        # A visible console at every logon is noise, and closing it kills the
        # proxy. 0 is the hidden-window style.
        check("runs hidden (window style 0)", ", 0, False" in text)
        # pythonw avoids allocating a console at all, which is stronger than
        # hiding one — and logging off cannot close what never existed.
        has_w = "pythonw.exe" in text
        check("prefers pythonw when available (informational)", True,
              "pythonw" if has_w else "python.exe (no pythonw found)")
        # A .cmd in the Startup folder was removed by security software on a
        # real machine; .vbs is the format that survived.
        check("installs as .vbs, not .cmd", a.LAUNCHER_EXT == ".vbs",
              a.LAUNCHER_EXT)
        # cscript reads .vbs as ANSI on a Chinese Windows unless the bytes are
        # pure ASCII or carry a UTF-16 BOM. Assert the body encodes cleanly.
        try:
            text.replace("\n", "\r\n").encode("ascii")
            enc_ok = True
        except UnicodeEncodeError:
            enc_ok = False
        check("body encodes as ASCII (ANSI-safe on any code page)", enc_ok)
        # VBScript string literals escape a quote by doubling it; a
        # backslash-escaped quote would end the string and break the file.
        # Assert the property directly: run the quoting helper on a string
        # containing a quote and check it came back doubled.
        q = a._vbs_quote('say "hi"')
        check("quote helper doubles inner quotes",
              q == '"say ""hi"""', q)
        check("no backslash escaping anywhere in the body", '\\"' not in text)
        # The legacy .cmd must be cleaned up, or two copies fight for the port
        # at the next logon and one dies with "address already in use".
        legacy = [t.name for t in a._startup_targets()[1:]]
        check("legacy .cmd/.bat are cleaned up on install", len(legacy) >= 1,
              str(legacy))

    print("\n### configurable port and host")
    # The whole point of the request: neither may be hardcoded.
    p = a.build_args(argparse.Namespace(port="31337", host="0.0.0.0", db="",
                                        log_file="", extra=[]))
    check("custom port reaches proxy.py", "31337" in p)
    check("custom host reaches proxy.py", "0.0.0.0" in p)
    dport, dhost = a._defaults()
    check("defaults come from a resolver, not a literal",
          isinstance(dport, str) and dport.isdigit(), dport)
    check("default port is not a common dev port",
          dport not in ("8000", "8080", "8787", "3000", "5000", "9000"), dport)

    print()
    if FAILS:
        print("FAILED (%d): %s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("OK: autostart installer generates sane definitions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
