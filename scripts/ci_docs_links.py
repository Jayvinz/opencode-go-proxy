"""文档互链与中英配对的回归测试。

要守住的规则:
    1. 中文是默认入口: `README.md` 是中文, `README.en.md` 是英文, 两份互相链接。
       `docs/` 同理 (`reference.md` / `reference.en.md`)。改文件名时最容易忘掉
       语言切换那一行, 于是英文读者点进中文页就再也出不来。
    2. 相对链接必须指向真实存在的文件。重命名是这类断链的主要来源 ——
       2026-12-12 把 `README.zh-CN.md` 换成 `README.md` 时, 一次就改到 30 多处。
    3. 旧文件名 `*.zh-CN.md` 不该再出现在任何文档里。

只查文件存在性, 不查锚点: GitHub 的锚点 slug 规则 (小写、空格转连字符、去标点,
中文按字面保留) 自己实现一遍容易比链接本身更不可靠, 而断锚点只是跳不到小节,
断文件是整页 404。
"""
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent

# 中文入口 -> 英文版本
PAIRS = [
    ("README.md", "README.en.md"),
    ("docs/reference.md", "docs/reference.en.md"),
    ("docs/protocols.md", "docs/protocols.en.md"),
]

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


LINK = re.compile(r"\]\(([^)\s]+)\)")


def md_files():
    out = [ROOT / "README.md", ROOT / "README.en.md"]
    out += sorted((ROOT / "docs").glob("*.md"))
    return [p for p in out if p.exists()]


def local_targets(path):
    """抽出这份文档里的相对 .md 链接 (跳过 http、锚点、图片)。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    for m in LINK.finditer(text):
        href = m.group(1)
        if href.startswith(("http://", "https://", "mailto:", "#", "//")):
            continue
        if not href.endswith(".md") and ".md#" not in href:
            continue
        yield href.split("#", 1)[0]


def main():
    files = md_files()
    ok("找到文档", len(files) >= 6, "files=%d" % len(files))

    # ---- 1. 中英配对与语言切换 ----
    for zh, en in PAIRS:
        zp, ep = ROOT / zh, ROOT / en
        ok("%s 存在" % zh, zp.exists())
        ok("%s 存在" % en, ep.exists())
        if not (zp.exists() and ep.exists()):
            continue
        zt = zp.read_text(encoding="utf-8", errors="replace")
        et = ep.read_text(encoding="utf-8", errors="replace")
        zname = pathlib.PurePosixPath(en).name
        ename = pathlib.PurePosixPath(zh).name
        ok("%s 链到 %s" % (zh, en), "(%s)" % zname in zt, "缺语言切换")
        ok("%s 链回 %s" % (en, zh), "(%s)" % ename in et, "缺语言切换")

    # ---- 2. 相对链接的目标都存在 ----
    for f in files:
        rel = f.relative_to(ROOT)
        for href in local_targets(f):
            target = (f.parent / href).resolve()
            ok("%s -> %s" % (rel, href), target.exists(), "目标不存在")

    # ---- 3. 旧文件名不许复活 ----
    stale = []
    for f in files:
        if "zh-CN.md" in f.read_text(encoding="utf-8", errors="replace"):
            stale.append(f.relative_to(ROOT))
    ok("文档里不再出现 *.zh-CN.md", not stale, "still in %s" % stale)

    print("\n%d checks, %d failed" % (checks, len(fails)))
    if fails:
        for f in fails:
            print("  - %s" % f)
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
