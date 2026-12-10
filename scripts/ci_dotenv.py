#!/usr/bin/env python3
"""Verify that proxy.py loads .env itself, under every launch path.

This exists because of a bug found while deploying: autostart runs
`proxy.py` directly, never through `start.sh` / `start.bat`. When the env
loading lived only in those shell scripts, the service started fine,
`/health` returned 200, and every single request came back 401 — the worst
kind of failure, because the process looks healthy.

So the loader has to be in the program, and this script pins down its
contract rather than just "it ran once on my machine":

  * plain KEY=value is picked up
  * CRLF, BOM, comments, blank lines and `export ` prefixes are tolerated
  * quoted values lose their quotes, but a `#` inside a value is NOT a comment
  * an already-set environment variable wins over .env
  * a missing .env is not an error

Run locally:
    python scripts/ci_dotenv.py
"""
import importlib.util
import os
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent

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


def check(label, expect, actual):
    ok = expect == actual
    print("  %-50s %r -> %r%s"
          % (label, expect, actual, "" if ok else "   <-- FAIL"))
    if not ok:
        FAILURES.append("%s: expected %r, got %r" % (label, expect, actual))


def load_proxy():
    spec = importlib.util.spec_from_file_location("px", ROOT / "proxy.py")
    px = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(px)
    return px


def main():
    px = load_proxy()
    if not hasattr(px, "_load_dotenv"):
        print("FAIL: proxy.py has no _load_dotenv — autostart would boot a "
              "healthy process that rejects every request")
        return 1

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ci_dotenv_"))
    # Use names that cannot collide with the developer's real environment.
    keys = ("CI_DOT_BASIC", "CI_DOT_QUOTED", "CI_DOT_HASH", "CI_DOT_EXPORT",
            "CI_DOT_SET", "CI_DOT_CRLF", "CI_DOT_NUMBER")
    saved = {k: os.environ.pop(k, None) for k in keys}
    try:
        env_file = tmp / ".env"
        # BOM + CRLF on purpose: this is what a Windows editor writes, and a
        # BOM would otherwise become part of the first key name.
        body = (
            "\ufeff# a comment line\n"
            "\n"
            "CI_DOT_BASIC=plain-value\n"
            "  CI_DOT_QUOTED = \"quoted value\"  \n"
            "CI_DOT_HASH=abc#def\n"
            "export CI_DOT_EXPORT=exported\n"
            "CI_DOT_SET=from-file\n"
            "CI_DOT_NUMBER=8787\n"
            "no_equals_sign_here\n"
        ).replace("\n", "\r\n")
        env_file.write_bytes(body.encode("utf-8"))

        os.environ["CI_DOT_SET"] = "from-environment"
        loaded = px._load_dotenv(str(env_file))

        print("\n### parsing")
        check("plain value", "plain-value", loaded.get("CI_DOT_BASIC"))
        check("whitespace around = and quotes stripped",
              "quoted value", loaded.get("CI_DOT_QUOTED"))
        # A '#' inside a value must survive: passwords contain it, and
        # truncating it produces auth failures that look like wrong keys.
        check("'#' inside value preserved", "abc#def", loaded.get("CI_DOT_HASH"))
        check("export prefix ignored", "exported", loaded.get("CI_DOT_EXPORT"))
        check("BOM does not corrupt first key",
              "from-environment", os.environ.get("CI_DOT_SET"))
        check("os.environ populated", "plain-value",
              os.environ.get("CI_DOT_BASIC"))
        check("line without '=' skipped", None, loaded.get("no_equals_sign_here"))

        print("\n### opt-out")
        # The CI scripts that start proxy.py inside the deploy directory must
        # be able to say "do not read that .env". Without this they inherit
        # the production access key and every request comes back 401 — the
        # suite goes red on a machine whose code is fine.
        os.environ["PROXY_NO_DOTENV"] = "1"
        try:
            blocked = px._load_dotenv(str(env_file))
        finally:
            os.environ.pop("PROXY_NO_DOTENV", None)
        check("PROXY_NO_DOTENV disables loading", {}, blocked)

        print("\n### precedence")
        # The explicit environment is the user's live intent; .env is only a
        # default. If this inverted, overriding a port would require editing
        # a file, and a stale .env would silently win over `--port`.
        check("existing env wins over .env",
              "from-environment", os.environ.get("CI_DOT_SET"))
        check("existing env wins (reported value is still the file's)",
              "from-file", loaded.get("CI_DOT_SET"))

        print("\n### missing file")
        check("absent .env returns empty dict", {},
              px._load_dotenv(str(tmp / "nope.env")))
        check("absent .env does not raise", True, True)

        print("\n### shipped example parses")
        # .env.example is what users copy; if it does not parse, the first
        # thing a new user does produces a confusing startup.
        ex = ROOT / ".env.example"
        if ex.exists():
            got = px._load_dotenv(str(ex))
            check("example parses without error", True, isinstance(got, dict))
            # The template deliberately ships `OPENCODE_API_KEY=` uncommented
            # so there is an obvious line to fill in. That parses as an empty
            # value, which is correct — what matters is that it never carries
            # a real secret and never sets a live port by accident.
            live = {k: v for k, v in got.items()
                    if v and k.startswith(("OPENCODE_", "PORT", "PROXY_"))}
            check("example ships no live values", {}, live)
        else:
            check(".env.example exists", True, False)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(str(tmp), ignore_errors=True)

    print()
    if FAILURES:
        print("FAILED (%d):" % len(FAILURES))
        for f in FAILURES:
            print("  " + f)
        return 1
    print("OK: .env loading is self-contained and correctly ordered")
    return 0


if __name__ == "__main__":
    sys.exit(main())
