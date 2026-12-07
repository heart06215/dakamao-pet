# SPDX-License-Identifier: CC-BY-NC-SA-4.0
"""Deduplicate PetMod assets for release builds.

The runtime pack contains only the manifest and the frames it references.
It can store the source PNGs or encode WebP with verified alpha preservation.
Identical source files share one data block, including reversed roll frames.

The legacy directory and pack modes retain the full source tree and copy the
original bytes. The development build continues to read the one-frame-per-file
source tree directly.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryFile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = ROOT / "DakamaoPet" / "PetMod"
DEFAULT_OUT = ROOT / "DakamaoPet" / "obj" / "petmod-dedup"
LOSSLESS_RUNTIME_SEQUENCES = {
    "idel_sleep/Single",
    "touch_body_touch/C_End",
    "touch_head_purr/C_End",
}


def iter_files(source: Path):
    for path in sorted(source.rglob("*")):
        if path.is_file():
            yield path


def build(source: Path, out: Path, verify: bool = False) -> dict:
    if not source.is_dir():
        raise SystemExit(f"PetMod 目录不存在：{source}")
    source = source.resolve()
    out = out.resolve()
    try:
        out.relative_to(source)
    except ValueError:
        pass
    else:
        raise SystemExit("输出目录不能位于 PetMod 内部。")

    started = time.perf_counter()
    files = list(iter_files(source))
    groups: dict[str, list[Path]] = {}
    for path in files:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        groups.setdefault(digest, []).append(path)

    if out.exists():
        shutil.rmtree(out)
    shared = out / "shared"
    shared.mkdir(parents=True)

    layout: dict[str, str] = {}
    linked = copied = 0
    for digest, paths in groups.items():
        suffix = paths[0].suffix.lower()
        blob_name = digest + suffix
        blob = shared / blob_name
        try:
            os.link(paths[0], blob)
            linked += 1
        except OSError:
            shutil.copyfile(paths[0], blob)
            copied += 1
        for path in paths:
            layout[path.relative_to(source).as_posix()] = f"shared/{blob_name}"

    layout_path = out / "layout.json"
    layout_path.write_text(
        json.dumps(layout, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    if verify:
        for logical, blob in layout.items():
            original = source / logical.replace("/", os.sep)
            stored = out / blob.replace("/", os.sep)
            if hashlib.sha256(original.read_bytes()).digest() != hashlib.sha256(stored.read_bytes()).digest():
                raise SystemExit(f"去重校验失败：{logical}")

    total = sum(path.stat().st_size for path in files)
    unique = sum((shared / (digest + groups[digest][0].suffix.lower())).stat().st_size for digest in groups)
    report = {
        "files": len(files),
        "unique_files": len(groups),
        "duplicate_files": len(files) - len(groups),
        "total_bytes": total,
        "unique_bytes": unique,
        "saved_bytes": total - unique,
        "saved_percent": round((total - unique) / total * 100, 1) if total else 0,
        "linked_blobs": linked,
        "copied_blobs": copied,
        "seconds": round(time.perf_counter() - started, 2),
        "source": str(source),
        "out": str(out),
    }
    return report


def write_pak(out: Path, pak_path: Path) -> int:
    """将去重后的唯一文件打包成单个 PetMod.pak（DKMPAK01），避免单文件 EXE 抽取 3000+ 文件与创建 5498 个硬链接。"""
    import struct
    layout = json.loads((out / "layout.json").read_text(encoding="utf-8"))
    blob_ranges: dict[str, list[int]] = {}
    chunks: list[bytes] = []
    offset = 0
    for logical in sorted(layout):
        blob = layout[logical]
        if blob not in blob_ranges:
            raw = (out / blob.replace("/", os.sep)).read_bytes()
            blob_ranges[blob] = [offset, len(raw)]
            chunks.append(raw)
            offset += len(raw)
    index = {logical: blob_ranges[blob] for logical, blob in sorted(layout.items())}
    index_bytes = json.dumps(index, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    pak_path = pak_path.resolve()
    pak_path.parent.mkdir(parents=True, exist_ok=True)
    with pak_path.open("wb") as fh:
        fh.write(b"DKMPAK01")
        fh.write(struct.pack("<II", len(index_bytes), 0))
        fh.write(index_bytes)
        for chunk in chunks:
            fh.write(chunk)
    return pak_path.stat().st_size


def write_runtime_pak(source: Path, destination: Path, webp: str, verify: bool, *, cached_webp=None) -> dict:
    """Archive exactly the frames used by the manifest; historical PNGs remain authoring inputs."""
    import struct
    from PIL import Image

    started = time.perf_counter()
    manifest_path = source / "fluid/manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = {}
    lossless_frames = set()
    for key, sequence in manifest.items():
        root = source / ("pet/dakamao" if sequence.pop("source", "fluid") == "pet" else "fluid")
        directory = root / sequence["path"]
        paths = sorted(directory.glob("frame_*.png"))
        if len(paths) != sequence["count"]:
            raise ValueError(f"动画帧数不匹配：{directory}")
        for path in paths:
            name = path.with_suffix(".webp").name if webp != "off" else path.name
            logical = f"fluid/{sequence['path']}/{name}"
            if logical in files and files[logical] != path:
                raise ValueError(f"重复动画资源路径：{logical}")
            files[logical] = path
            if key in LOSSLESS_RUNTIME_SEQUENCES:
                lossless_frames.add(logical)

    manifest_bytes = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    groups = {}
    for logical, path in files.items():
        digest = hashlib.sha256(path.read_bytes()).digest()
        groups.setdefault(digest, []).append((logical, path))

    def encode(item):
        digest, group = item
        raw = group[0][1].read_bytes()
        if webp == "off":
            return group, raw
        with Image.open(BytesIO(raw)) as source_image:
            image = source_image.convert("RGBA")
        # RGB quantization can reintroduce measurable palette jumps in these clips.
        # Preserve shared frames as well so clips that meet on those frames still match.
        preserve_rgb = any(logical in lossless_frames for logical, _ in group)
        lossless = webp == "lossless" or preserve_rgb
        data = cached_webp(digest) if cached_webp and not preserve_rgb else None
        if data is None:
            encoded = BytesIO()
            image.save(encoded, format="WEBP", lossless=lossless, exact=True, method=2,
                       quality=70 if lossless else 95)
            data = encoded.getvalue()
        if verify:
            with Image.open(BytesIO(data)) as decoded:
                restored = decoded.convert("RGBA")
            compare = (lambda frame: frame.tobytes()) if lossless else (lambda frame: frame.getchannel("A").tobytes())
            if compare(restored) != compare(image):
                raise ValueError(f"WebP 校验失败：{group[0][1]}")
        return group, data

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".tmp")
    index = {"fluid/manifest.json": [0, len(manifest_bytes)]}
    with TemporaryFile(dir=destination.parent) as blocks:
        blocks.write(manifest_bytes)
        unique_groups = list(groups.items())
        # Keep only one batch of completed encodes in memory while retaining archive order.
        with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as pool:
            for offset in range(0, len(unique_groups), 24):
                for group, data in pool.map(encode, unique_groups[offset:offset + 24]):
                    location = [blocks.tell(), len(data)]
                    blocks.write(data)
                    for logical, _ in group:
                        index[logical] = location
        table = json.dumps(index, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        blocks.seek(0)
        with temporary.open("wb") as output:
            output.write(b"DKMPAK01" + struct.pack("<II", len(table), 0) + table)
            shutil.copyfileobj(blocks, output, 1024 * 1024)
    temporary.replace(destination)
    packed = destination.stat().st_size
    original = sum(path.stat().st_size for path in files.values()) + manifest_path.stat().st_size
    return {"files": len(index), "unique_files": len(groups) + 1, "total_bytes": original,
            "unique_bytes": packed, "saved_bytes": original - packed, "pak_bytes": packed,
            "pak": str(destination), "webp": webp, "seconds": round(time.perf_counter() - started, 2)}


def main() -> int:
    parser = argparse.ArgumentParser(description="生成去重后的 PetMod 发布素材")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--pack", type=Path, default=None, help="同时生成单个 PetMod.pak 文件")
    parser.add_argument("--runtime-pack", type=Path, help="仅打包当前播放器实际引用的动画帧")
    parser.add_argument("--webp", choices=("off", "lossless", "quality95"), default="lossless")
    parser.add_argument("--check", action="store_true", help="只统计，不写文件")
    parser.add_argument("--verify", action="store_true", help="写入后逐文件校验字节一致")
    args = parser.parse_args()

    if args.runtime_pack:
        print(json.dumps(write_runtime_pak(args.source, args.runtime_pack, args.webp, args.verify), ensure_ascii=False, indent=2))
        return 0

    if args.check:
        files = list(iter_files(args.source))
        groups: dict[str, int] = {}
        total = 0
        for path in files:
            size = path.stat().st_size
            total += size
            groups[hashlib.sha256(path.read_bytes()).hexdigest()] = size
        unique = sum(groups.values())
        print(json.dumps({
            "files": len(files),
            "unique_files": len(groups),
            "total_bytes": total,
            "unique_bytes": unique,
            "saved_bytes": total - unique,
            "saved_percent": round((total - unique) / total * 100, 1) if total else 0,
        }, ensure_ascii=False))
        return 0

    report = build(args.source, args.out, args.verify)
    if args.pack is not None:
        report["pak_bytes"] = write_pak(args.out, args.pack)
        report["pak"] = str(args.pack)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
