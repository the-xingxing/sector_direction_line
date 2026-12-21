# -*- coding: utf-8 -*-
"""生成 GitHub Release 使用的 QGIS 插件压缩包。

用法：
    python build_release.py
    python build_release.py --tag v1.1.1

压缩包内顶层目录固定为 sector_direction_line/，不包含 __pycache__ 与仓库开发文件。
"""
from __future__ import annotations

import argparse
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PLUGIN_NAME = "sector_direction_line"
PLUGIN_FILES = (
    "__init__.py",
    "plugin.py",
    "provider.py",
    "sector_algorithm.py",
    "sector_direction_line.py",
    "metadata.txt",
    "icon.svg",
    "README.md",
)


def read_version() -> str:
    text = (ROOT / "metadata.txt").read_text(encoding="utf-8")
    match = re.search(r"(?m)^version\s*=\s*(\S+)\s*$", text)
    if not match:
        raise SystemExit("metadata.txt 中缺少 version 字段")
    return match.group(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="打包 QGIS 插件 ZIP")
    parser.add_argument("--tag", default="", help="GitHub 标签（如 v1.0.7），需与 metadata.txt 版本一致")
    parser.add_argument("--out", default="dist", help="输出目录（默认 dist）")
    args = parser.parse_args()

    version = read_version()
    if args.tag:
        tag_version = args.tag.strip().lstrip("vV")
        if tag_version != version:
            raise SystemExit(
                "标签版本 %s 与 metadata.txt 版本 %s 不一致" % (args.tag, version))

    missing = [name for name in PLUGIN_FILES if not (ROOT / name).is_file()]
    if missing:
        raise SystemExit("缺少插件文件：" + "、".join(missing))

    out_dir = ROOT / args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / ("%s-%s.zip" % (PLUGIN_NAME, version))
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in PLUGIN_FILES:
            zf.write(ROOT / name, arcname="%s/%s" % (PLUGIN_NAME, name))
    print("已生成 %s（版本 %s）" % (zip_path, version))


if __name__ == "__main__":
    main()
