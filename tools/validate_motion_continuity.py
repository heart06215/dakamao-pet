# SPDX-License-Identifier: CC-BY-NC-SA-4.0
# Original contributions only; upstream character rights are not relicensed.
"""Detect twitch, pops and color flicker in every runtime sequence.

validate_smooth_playback.py checks counts, timing and endpoints; it cannot see
a sudden pose/texture switch in the middle of a sequence. This script measures,
for each pair of consecutive frames in fluid/manifest.json:

* pixel step   mean |delta| of premultiplied RGB (0-255)
* body jump    movement of the opaque silhouette centroid (px, 512 frame)
* fur step     change of the median silhouette-fur brightness
* ink step     change of the outline-ink brightness

A step is an issue when it is both large in absolute terms and far above the
sequence's own median step (so slow and fast actions are judged fairly).
B_Loop sequences are also checked across the wrap (last -> first).

Usage:  python tools/validate_motion_continuity.py [--strict] [--only key1,key2]
Writes tools/qa/motion-continuity.json. --strict exits 1 when issues exist.
"""
from pathlib import Path
import argparse
from concurrent.futures import ThreadPoolExecutor
import json

import numpy as np
import cv2
from PIL import Image

from global_palette import _fur_weight, _ink_weight

ROOT = Path(__file__).resolve().parents[1]
PET = ROOT / "DakamaoPet/PetMod/pet/dakamao"
FLUID = ROOT / "DakamaoPet/PetMod/fluid"
REPORT = ROOT / "tools/qa/motion-continuity.json"
# (absolute floor, ratio to the sequence median step)
LIMITS = {
    "pixel_step": (12.0, 3.5),
    "body_jump": (6.0, 4.0),
    "fur_step": (2.0, 4.0),
    "ink_step": (14.0, 4.0),
}


def measure(pixels: np.ndarray, *, include_pixels: bool = True) -> dict:
    alpha = pixels[..., 3]
    body = cv2.moments((alpha > 128).astype(np.uint8), binaryImage=True)
    opaque = pixels[alpha > 250][None, ...]
    rgb = opaque[..., :3].astype(np.float32)
    brightness = rgb.mean(axis=2)
    # Weighted means are stable under sub-pixel motion; band medians are not.
    fur = _fur_weight(rgb, opaque[..., 3]) * (brightness > 150)
    ink = _ink_weight(rgb, opaque[..., 3])
    result = {
        "centroid": (body["m10"] / body["m00"], body["m01"] / body["m00"]) if body["m00"] else (256.0, 256.0),
        "fur": float((brightness * fur).sum() / fur.sum()) if fur.sum() > 400 else np.nan,
        "ink": float((brightness * ink).sum() / ink.sum()) if ink.sum() > 400 else np.nan,
    }
    if include_pixels:
        result["premul"] = pixels[..., :3].astype(np.float32) * (alpha[..., None].astype(np.float32) / 255.0)
    return result


def steps(first: dict, second: dict) -> dict:
    return {
        "pixel_step": float(np.abs(second["premul"] - first["premul"]).mean()),
        "body_jump": float(np.hypot(second["centroid"][0] - first["centroid"][0],
                                    second["centroid"][1] - first["centroid"][1])),
        "fur_step": abs(second["fur"] - first["fur"]),
        "ink_step": abs(second["ink"] - first["ink"]),
    }


def check(key: str, config: dict) -> tuple[dict, list[str]]:
    source = PET if config.get("source") == "pet" else FLUID
    paths = sorted((source / config["path"]).glob("frame_*.png"))
    issues = []
    if len(paths) < 2:
        return {"frames": len(paths)}, issues
    def read(path):
        with Image.open(path) as frame:
            return measure(np.asarray(frame.convert("RGBA")))

    first = previous = read(paths[0])
    values = []
    for path in paths[1:]:
        current = read(path)
        values.append(steps(previous, current))
        previous = current
    pairs = [(i, i + 1) for i in range(len(paths) - 1)]
    looped = key.endswith("/B_Loop")
    if looped:
        pairs.append((len(paths) - 1, 0))
        values.append(steps(previous, first))
    summary = {"frames": len(paths)}
    for metric, (floor, ratio) in LIMITS.items():
        series = np.asarray([v[metric] for v in values], dtype=np.float64)
        moving = series[np.nan_to_num(series) > 1e-6]
        median = float(np.median(moving)) if moving.size else 0.0
        limit = max(floor, ratio * median)
        summary[metric] = {"max": round(float(np.nanmax(series)), 2), "median": round(median, 2),
                           "limit": round(limit, 2)}
        for (a, b), value in zip(pairs, series):
            if np.isnan(value) or value <= limit:
                continue
            where = "loop wrap" if (a, b) == (len(paths) - 1, 0) else f"{paths[a].name}->{paths[b].name}"
            issues.append(f"{key}: {metric} {value:.1f} > {limit:.1f} at {where}")
    if looped and config.get("source") == "pet" and len(paths) > 2 and \
            paths[0].read_bytes() == paths[-1].read_bytes():
        durations = config.get("frame_durations") or []
        hold = durations[-1] if durations else config.get("frame_ms")
        summary["duplicate_loop_endpoint_ms"] = hold
    return summary, issues


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--only", default="")
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    manifest = json.loads((FLUID / "manifest.json").read_text(encoding="utf-8"))
    only = {item for item in args.only.split(",") if item}
    report, issues = {}, []
    entries = [(key, config) for key, config in manifest.items() if not only or key in only]
    cv2.setNumThreads(1)
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        for (key, _), (summary, found) in zip(entries, pool.map(lambda entry: check(*entry), entries)):
            report[key] = summary
            issues.extend(found)
            print(f"{key}: {len(found)} issue(s)", flush=True)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps({"limits": LIMITS, "issues": issues, "sequences": report},
                                 ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"issues": len(issues), "first": issues[:20]}, ensure_ascii=False), flush=True)
    if args.strict and issues:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
