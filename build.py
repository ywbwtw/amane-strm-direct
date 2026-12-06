#!/usr/bin/env python3
"""打包 strm.direct 插件与 strm-relay 中转, 产物写入 dist/.

用法:
    python build.py            # 打包当前版本
    python build.py --check    # 只校验版本号与文件是否齐全

zip 内部结构与 Amane 插件目录一致:
    strm.direct/plugin.py
    strm.direct/说明.md
"""

from __future__ import annotations

import argparse
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"

PLUGIN_SRC = ROOT / "plugins" / "strm.direct"
PLUGIN_FILES = ("plugin.py", "说明.md")
PLUGIN_ID = "strm.direct"

RELAY_SRC = ROOT / "relay"
RELAY_FILES = ("relay.py", "docker-compose.yml", "README.md")
RELAY_ID = "relay"
RELAY_DEFAULT_VERSION = "1.2"


def plugin_version() -> str:
    text = (PLUGIN_SRC / "plugin.py").read_text(encoding="utf-8")
    match = re.search(r'version="([^"]+)"', text)
    if not match:
        raise SystemExit("plugin.py 里找不到 version=\"x.y.z\"")
    return match.group(1)


def relay_version() -> str:
    """relay.py 没有版本常量时退回默认值, 有就跟着走."""
    text = (RELAY_SRC / "relay.py").read_text(encoding="utf-8")
    match = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else RELAY_DEFAULT_VERSION


def missing(src: Path, names: tuple[str, ...]) -> list[str]:
    return [n for n in names if not (src / n).is_file()]


def build(src: Path, names: tuple[str, ...], arcroot: str, out: Path) -> Path:
    DIST.mkdir(exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in names:
            zf.write(src / name, f"{arcroot}/{name}")
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="只校验, 不打包")
    args = parser.parse_args()

    problems = []
    for src, names in ((PLUGIN_SRC, PLUGIN_FILES), (RELAY_SRC, RELAY_FILES)):
        for name in missing(src, names):
            problems.append(f"缺少 {src / name}")
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1

    pv, rv = plugin_version(), relay_version()
    print(f"strm.direct  {pv}")
    print(f"strm-relay   {rv}")
    if args.check:
        return 0

    plugin_zip = build(PLUGIN_SRC, PLUGIN_FILES, PLUGIN_ID, DIST / f"{PLUGIN_ID}-{pv}.zip")
    relay_zip = build(RELAY_SRC, RELAY_FILES, RELAY_ID, DIST / f"strm-relay-{rv}.zip")

    for path in (plugin_zip, relay_zip):
        print(f"{path.relative_to(ROOT)}  {path.stat().st_size} B")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
