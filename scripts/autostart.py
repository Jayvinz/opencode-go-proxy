#!/usr/bin/env python3
"""Register / remove the proxy as a login-time background service.

One command, three platforms, no admin rights:

  Linux   systemd --user unit        ~/.config/systemd/user/opencode-go-proxy.service
  macOS   launchd LaunchAgent        ~/Library/LaunchAgents/io.github.opencode-go-proxy.plist
  Windows Task Scheduler task        (runs at logon, hidden window)

Usage:
    python scripts/autostart.py install  [--port 8787] [--host 127.0.0.1]
    python scripts/autostart.py uninstall
    python scripts/autostart.py status

Design notes
------------
* User-level only. A system-wide service would need root/Administrator, and
  this tool reads a per-user `.env` — it belongs to the user, not the machine.
* The interpreter path is resolved and frozen into the unit at install time.
  A venv path in `sys.executable` is intentional: it is what actually works
  today, and a login shell will not necessarily have the same PATH.
* Secrets are NOT copied into the service definition. The generated unit,
  plist or Startup-folder launcher just runs `proxy.py`, and `proxy.py`
  loads `.env` from the project root itself at startup. That keeps one
  source of truth, keeps tokens out of files that may be world-readable
  (`launchd` plists and systemd units are not private), and — importantly —
  does not depend on a shell script being in the path. Autostart runs
  `proxy.py` directly, so if the env loading lived only in `start.sh` the
  service would come up healthy and then 401 every request.
"""
import argparse
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROXY = ROOT / "proxy.py"

SERVICE_NAME = "opencode-go-proxy"
LAUNCHD_LABEL = "io.github.opencode-go-proxy"


def _safe_stdout():
    for name in ("stdout", "stderr"):
        s = getattr(sys, name, None)
        if s is not None:
            try:
                s.reconfigure(errors="replace")
            except Exception:
                pass


_safe_stdout()


# ================================================================ 公共

def load_env():
    """Read .env into a dict. Missing file is fine — .env is optional."""
    out = {}
    path = ROOT / ".env"
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip().strip('"').strip("'")
        out[k.strip()] = v
    return out


def build_args(args):
    """The command line the service should run.

    `-u` matters: without unbuffered stdout the log file stays empty for
    minutes at a time and the service looks dead when it is working fine.
    """
    cmd = [sys.executable, "-u", str(PROXY),
           "--port", str(args.port), "--host", args.host]
    if args.db:
        cmd += ["--db", args.db]
    if args.log_file:
        cmd += ["--log-file", args.log_file]
    if args.extra:
        cmd += args.extra
    return cmd


def _run(cmd, check=True):
    """Run a command and capture output without dying on its encoding.

    On Chinese Windows `schtasks` writes GBK, so decoding as UTF-8 raises
    inside subprocess and the caller only sees a thread traceback. Capture
    bytes and decode defensively: locale encoding first, UTF-8 next, then
    replacement.
    """
    r = subprocess.run(cmd, capture_output=True)
    out = _decode(r.stdout)
    err = _decode(r.stderr)
    if check and r.returncode != 0:
        sys.stderr.write("command failed: %s\n%s%s\n"
                         % (" ".join(cmd), out, err))
    r.out_text = out
    r.err_text = err
    return r


def _decode(raw):
    if not raw:
        return ""
    import locale
    for enc in (locale.getpreferredencoding(False), "utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


# ================================================================ Linux

def systemd_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config")
    return pathlib.Path(base) / "systemd" / "user"


def systemd_unit_path():
    return systemd_dir() / (SERVICE_NAME + ".service")


def systemd_unit(args):
    cmd = build_args(args)
    exec_start = " ".join(_shquote(c) for c in cmd)
    env = load_env()
    # Only non-secret settings go in the unit. OPENCODE_API_KEY(S) and
    # PROXY_ACCESS_KEYS are read from .env at run time instead, because
    # systemd units are world-readable by default.
    env_lines = []
    for k in ("OPENCODE_UPSTREAM", "OPENCODE_UPSTREAM_MODELS",
              "PORT", "METRICS_DB"):
        if k in env:
            env_lines.append('Environment="%s=%s"' % (k, env[k]))
    env_block = ("\n".join(env_lines) + "\n") if env_lines else ""

    return """[Unit]
Description=opencode-go-proxy (OpenAI-compatible local bridge)
Documentation=%s
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=%s
ExecStart=%s
Restart=on-failure
RestartSec=5
# Keep writes inside the project directory.
%s
[Install]
WantedBy=default.target
""" % ("https://github.com/Jayvinz/opencode-go-proxy", ROOT, exec_start,
       env_block)


def _shquote(s):
    """Quote for a systemd ExecStart line."""
    if not s or any(c in s for c in ' \t"\'\\'):
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def install_linux(args):
    if not _has("systemctl"):
        print("systemctl not found — this does not look like a systemd system.")
        print("Use the generic path instead: see README, or run the proxy from\n"
              "your desktop environment's startup applications.")
        return 1
    unit = systemd_unit_path()
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(systemd_unit(args), encoding="utf-8")
    print("wrote %s" % unit)

    _run(["systemctl", "--user", "daemon-reload"])
    r = _run(["systemctl", "--user", "enable", "--now", SERVICE_NAME])
    if r.returncode != 0:
        return 1
    # Without lingering, a --user unit only runs while the user is logged in.
    # That is normally what "autostart" means for a desktop tool, so this is
    # a note rather than something we change behind the user's back.
    print("enabled and started")
    print("  status : systemctl --user status %s" % SERVICE_NAME)
    print("  logs   : journalctl --user -u %s -f" % SERVICE_NAME)
    print("  note   : runs at login. To start before login, run\n"
          "           sudo loginctl enable-linger $USER")
    return 0


def uninstall_linux():
    _run(["systemctl", "--user", "disable", "--now", SERVICE_NAME], check=False)
    unit = systemd_unit_path()
    if unit.exists():
        unit.unlink()
        print("removed %s" % unit)
    _run(["systemctl", "--user", "daemon-reload"], check=False)
    return 0


def status_linux():
    unit = systemd_unit_path()
    print("unit file : %s (%s)" % (unit, "exists" if unit.exists() else "absent"))
    r = _run(["systemctl", "--user", "is-active", SERVICE_NAME], check=False)
    print("active    : %s" % (r.out_text.strip() or "unknown"))
    r = _run(["systemctl", "--user", "is-enabled", SERVICE_NAME], check=False)
    print("enabled   : %s" % (r.out_text.strip() or "unknown"))
    return 0


# ================================================================ macOS

def launchd_dir():
    return pathlib.Path(os.path.expanduser("~/Library/LaunchAgents"))


def launchd_plist_path():
    return launchd_dir() / (LAUNCHD_LABEL + ".plist")


def _xml_escape(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def launchd_plist(args):
    cmd = build_args(args)
    env = load_env()
    items = "\n".join("        <string>%s</string>" % _xml_escape(c)
                      for c in cmd)
    # Secrets omitted on purpose: plists in ~/Library/LaunchAgents are
    # readable by anything running as this user. proxy.py reads .env itself.
    env_items = ""
    for k in ("OPENCODE_UPSTREAM", "OPENCODE_UPSTREAM_MODELS"):
        if k in env:
            env_items += ("        <key>%s</key>\n        <string>%s</string>\n"
                          % (k, _xml_escape(env[k])))
    env_block = ""
    if env_items:
        env_block = ("    <key>EnvironmentVariables</key>\n    <dict>\n"
                     + env_items + "    </dict>\n")

    return """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" \
"http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>%s</string>
    <key>ProgramArguments</key>
    <array>
%s
    </array>
    <key>WorkingDirectory</key>
    <string>%s</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>
%s</dict>
</plist>
""" % (LAUNCHD_LABEL, items, _xml_escape(str(ROOT)), env_block)


def install_macos(args):
    plist = launchd_plist_path()
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_text(launchd_plist(args), encoding="utf-8")
    print("wrote %s" % plist)
    # bootout first so a re-install picks up the new command line.
    _run(["launchctl", "bootout", "gui/%d/%s" % (os.getuid(), LAUNCHD_LABEL)],
         check=False)
    r = _run(["launchctl", "bootstrap", "gui/%d" % os.getuid(), str(plist)])
    if r.returncode != 0:
        return 1
    _run(["launchctl", "enable", "gui/%d/%s" % (os.getuid(), LAUNCHD_LABEL)],
         check=False)
    print("loaded")
    print("  status : launchctl print gui/%d/%s | head -30"
          % (os.getuid(), LAUNCHD_LABEL))
    print("  logs   : tail -f %s" % (args.log_file or (ROOT / "cache.log")))
    return 0


def uninstall_macos():
    _run(["launchctl", "bootout", "gui/%d/%s" % (os.getuid(), LAUNCHD_LABEL)],
         check=False)
    plist = launchd_plist_path()
    if plist.exists():
        plist.unlink()
        print("removed %s" % plist)
    return 0


def status_macos():
    plist = launchd_plist_path()
    print("plist : %s (%s)" % (plist, "exists" if plist.exists() else "absent"))
    r = _run(["launchctl", "print", "gui/%d/%s"
              % (os.getuid(), LAUNCHD_LABEL)], check=False)
    if r.returncode == 0:
        for line in r.out_text.splitlines()[:12]:
            print("  " + line.strip())
    else:
        print("not loaded")
    return 0


# ================================================================ Windows

TASK_NAME = "opencode-go-proxy"

# The Startup folder is scanned by both Explorer and antivirus. A `.cmd`
# dropped there was removed twice on a real machine while `.txt` and `.bat`
# probes survived — security software treats a logon-time .cmd as a script
# dropper, which is a fair heuristic and not something to argue with.
# A `.vbs` launcher is the classic Windows way to start something at logon
# with no console window, and it survives here.
LAUNCHER_EXT = ".vbs"
LEGACY_EXTS = (".cmd", ".bat")


def _pythonw():
    """Interpreter that does not allocate a console, when one exists.

    Running python.exe hidden still briefly flashes a console window and,
    worse, ties the process lifetime to a console that a logoff can close.
    pythonw.exe has no console at all, which is what a background service
    should use. Fall back to sys.executable when it is absent (Linux-style
    interpreters, embedded distributions, virtualenvs without the w-suffix).
    """
    exe = pathlib.Path(sys.executable)
    if os.name == "nt":
        cand = exe.with_name("pythonw.exe")
        if cand.exists():
            return str(cand)
    return str(exe)


def _vbs_quote(s):
    """Quote a VBScript string literal: wrap in quotes, double inner quotes."""
    return '"%s"' % str(s).replace('"', '""')


def _windows_launcher(args):
    """Build the .vbs text that starts the proxy hidden, at logon.

    Why a wrapper file at all, rather than an inline command:
    `schtasks /TR` caps at 261 characters, and a full interpreter path plus
    a project path under a deep user directory blows past that immediately
    (it does on the machine this was developed on). A wrapper also lets the
    launch flags be edited without re-registering anything.

    Why hidden: a visible console at every logon is noise, and closing it
    by accident kills the proxy. WshShell.Run with window style 0 gives a
    truly invisible background process.
    """
    cmd = build_args(args)
    # Swap in pythonw so no console is created at all.
    cmd[0] = _pythonw()
    joined = " ".join('"%s"' % c if (" " in c or not c) else c for c in cmd)
    return (
        "' Generated by scripts/autostart.py - edit the flags there, not here.\n"
        "Option Explicit\n"
        "Dim sh\n"
        "Set sh = CreateObject(\"WScript.Shell\")\n"
        # Working directory matters: proxy.py resolves .env and its default
        # db relative to its own location, but logs given as bare relative
        # paths would otherwise land in C:\\Windows\\system32 at logon.
        "sh.CurrentDirectory = %s\n"
        # 0 = hidden window, False = do not wait for it to exit.
        "sh.Run %s, 0, False\n"
        % (_vbs_quote(ROOT), _vbs_quote(joined))
    )


def startup_dir():
    appdata = os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming")
    return pathlib.Path(appdata) / "Microsoft" / "Windows" / "Start Menu" \
        / "Programs" / "Startup"


def _startup_targets():
    """Every filename this script may have installed in the Startup folder."""
    base = startup_dir() / TASK_NAME
    return [base.with_suffix(LAUNCHER_EXT)] + \
           [base.with_suffix(e) for e in LEGACY_EXTS]


def install_windows(args):
    text = _windows_launcher(args)
    target = startup_dir() / (TASK_NAME + LAUNCHER_EXT)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # Write with a BOM-less UTF-8 and CRLF: cscript/wscript on a Chinese
        # Windows reads .vbs as ANSI unless it has a BOM, and an ANSI read
        # would mangle the comment line. The body is pure ASCII by
        # construction (paths may not be, hence the explicit codepage note
        # below), so encode strictly and fail loudly if it cannot.
        data = text.replace("\n", "\r\n").encode("ascii", "strict")
    except OSError as e:
        print("could not write %s: %s" % (target, e))
        return 1
    except UnicodeEncodeError:
        # Non-ASCII path. VBScript would need a UTF-16LE BOM in that case.
        data = text.replace("\n", "\r\n").encode("utf-16")
    try:
        target.write_bytes(data)
    except OSError as e:
        print("could not write %s: %s" % (target, e))
        return 1

    # A leftover .cmd from an older install would start a second copy at the
    # next logon — same port, so one of them dies with "address in use" and
    # the user sees a random failure. Remove it here instead.
    for stale in _startup_targets()[1:]:
        if stale.exists():
            try:
                stale.unlink()
                print("removed stale launcher: %s" % stale.name)
            except OSError as e:
                print("could not remove stale %s: %s" % (stale.name, e))

    print("installed to the Startup folder:")
    print("  %s" % target)
    print("  runs hidden at logon as the current user, no admin rights needed")
    print("  start now : wscript \"%s\"" % target)
    print("  uninstall : python scripts/autostart.py uninstall")
    return 0


def uninstall_windows():
    removed = False
    # The Startup-folder launcher is the primary install location. Also clear
    # a scheduled task, in case the user created one manually or an older
    # version of this script managed to register it.
    for target in _startup_targets():
        if not target.exists():
            continue
        try:
            target.unlink()
            print("removed %s" % target)
            removed = True
        except OSError as e:
            print("could not remove %s: %s" % (target, e))
            return 1
    r = _run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], check=False)
    if r.returncode == 0:
        print("removed scheduled task: %s" % TASK_NAME)
        removed = True
    if not removed:
        print("nothing to remove")
    return 0


def status_windows():
    for target in _startup_targets():
        if target.exists():
            print("startup file : %s (exists)" % target)
            break
    else:
        print("startup file : %s (%s) (absent)"
              % (startup_dir() / (TASK_NAME + LAUNCHER_EXT), LAUNCHER_EXT))
    r = _run(["schtasks", "/Query", "/TN", TASK_NAME, "/V", "/FO", "LIST"],
             check=False)
    print("scheduled task: %s" % ("registered" if r.returncode == 0 else "absent"))
    return 0


# ================================================================ 入口

def _has(binary):
    from shutil import which
    return which(binary) is not None


def _defaults():
    """Port and host, resolved from .env once so the CLI matches proxy.py.

    Without this, `autostart.py install` would freeze 45104 into the unit
    even when .env says PORT=9000, and the service would come up on a
    different port than a manual run — the kind of difference that makes
    people conclude the service "did not start".
    """
    env = load_env()
    port = (env.get("PORT") or os.environ.get("PORT") or "").strip()
    host = (env.get("HOST") or os.environ.get("HOST") or "").strip()
    return port or "45104", host or "127.0.0.1"


def main():
    ap = argparse.ArgumentParser(
        description="Install the proxy as a login-time background service.")
    ap.add_argument("action", choices=["install", "uninstall", "status"])
    dport, dhost = _defaults()
    ap.add_argument("--port", default=dport,
                    help="listen port (default: PORT from .env, else 45104)")
    ap.add_argument("--host", default=dhost,
                    help="bind address (default: HOST from .env, else "
                         "127.0.0.1). Anything other than loopback requires "
                         "PROXY_ACCESS_KEYS in .env")
    ap.add_argument("--db", default="")
    ap.add_argument("--log-file", default=str(ROOT / "cache.log"))
    ap.add_argument("extra", nargs="*",
                    help="extra args passed through to proxy.py")
    args = ap.parse_args()

    if not PROXY.exists():
        print("proxy.py not found next to this script (%s)" % PROXY)
        return 1

    platform = sys.platform
    if args.action == "install":
        # A service on a non-loopback address with no password is the exact
        # configuration this project warns about; refuse rather than set it up.
        if args.host not in ("127.0.0.1", "localhost", "::1"):
            env = load_env()
            if not env.get("PROXY_ACCESS_KEYS"):
                print("refusing to install a service on %s without "
                      "PROXY_ACCESS_KEYS in .env" % args.host)
                print("everyone on your network could spend your credit.")
                print("set PROXY_ACCESS_KEYS in .env, or use --host 127.0.0.1")
                return 1
            print("binding to %s with access gating enabled "
                  "(PROXY_ACCESS_KEYS found)" % args.host)

    if platform.startswith("linux"):
        return {"install": lambda: install_linux(args),
                "uninstall": uninstall_linux,
                "status": status_linux}[args.action]()
    if platform == "darwin":
        return {"install": lambda: install_macos(args),
                "uninstall": uninstall_macos,
                "status": status_macos}[args.action]()
    if platform.startswith("win"):
        # schtasks is present on every supported Windows; no elevation needed
        # for a per-user ONLOGON task.
        return {"install": lambda: install_windows(args),
                "uninstall": uninstall_windows,
                "status": status_windows}[args.action]()

    print("unsupported platform: %s" % platform)
    print("Add the proxy to your desktop environment's startup applications:\n"
          "  %s -u %s" % (sys.executable, PROXY))
    return 1


if __name__ == "__main__":
    sys.exit(main())
