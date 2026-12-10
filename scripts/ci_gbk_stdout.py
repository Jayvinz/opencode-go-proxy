#!/usr/bin/env python3
"""Regression guard: unencodable output must not kill the proxy.

Windows consoles default to code page 936 (GBK), which cannot represent
emoji, many non-Latin scripts, or U+FFFD. Model output routinely contains
those, and the crash would happen *after* the upstream has already billed
the request. `_make_stdout_safe()` exists to prevent that.

Run locally:
    PYTHONIOENCODING=gbk python scripts/ci_gbk_stdout.py
"""
import importlib.util
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def main():
    spec = importlib.util.spec_from_file_location("px", ROOT / "proxy.py")
    px = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(px)

    px._make_stdout_safe()

    # Every one of these is unencodable in GBK.
    print("unsupported: \ufffd emoji: \U0001f680 chinese: 中文 "
          "cyrillic: Привет arabic: مرحبا")
    print("OK: did not crash")
    return 0


if __name__ == "__main__":
    sys.exit(main())
