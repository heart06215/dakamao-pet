# SPDX-License-Identifier: CC-BY-NC-SA-4.0
"""Measure acceleration and silhouette continuity in the baked sleep roll."""
import argparse
import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from sleep_roll_contours import blue_ink, ear_center

DEFAULT_ROLL = Path(__file__).resolve().parents[1] / "DakamaoPet/PetMod/fluid/sleep/flip_to_belly_single"


def measure_roll(directory):
    body, horn, edges = [], [], []
    previous = None
    for path in sorted(directory.glob("frame_*.png")):
        with Image.open(path) as image:
            pixels = np.asarray(image.convert("RGBA"))
        mask = pixels[..., 3] > 128
        y, x = np.nonzero(mask)
        if not x.size:
            raise ValueError(f"空翻身帧：{path}")
        body.append((x.mean(), y.mean()))
        crop = pixels[200:430, :225].astype(np.int16)
        r, g, b, alpha = np.moveaxis(crop, 2, 0)
        gold = (r > 125) & (r - g > 9) & (r - g < 96) & (g - b > 27) & (alpha > 190)
        count, _, stats, centers = cv2.connectedComponentsWithStats(gold.astype(np.uint8))
        if count < 2:
            raise ValueError(f"翻身帧找不到金角：{path}")
        horn.append(centers[1 + np.argmax(stats[1:, cv2.CC_STAT_AREA])])
        if previous is not None:
            distances = cv2.distanceTransform((~mask).astype(np.uint8), cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
            edges.append(float(distances[previous].max()))
        previous = mask

    def peak(values, frame_offset):
        index = int(np.argmax(values))
        return {"max": round(float(values[index]), 4), "frame": index + frame_offset}

    if len(body) != 551:
        raise ValueError(f"翻身需要 551 帧，实际 {len(body)} 帧")
    return {"body_d2": peak(np.linalg.norm(np.diff(body, n=2, axis=0), axis=1), 2),
            "horn_d2": peak(np.linalg.norm(np.diff(horn, n=2, axis=0), axis=1), 2),
            "edge_disappearance": peak(edges, 2)}


def measure_local_contours(directory):
    """Check individual strokes and marks that can jump with a steady centroid."""
    paw, star, ear = range(201, 206), range(246, 270), range(345, 361)
    lift, extension = range(129, 144), range(431, 461)
    samples = []
    wanted = {342}.union(paw, star, ear, lift, extension)
    for number, path in enumerate(sorted(directory.glob("frame_*.png")), 1):
        if number in wanted:
            with Image.open(path) as image:
                samples.append((number, image.convert("RGBA")))
    images = dict(samples)
    if set(images) != wanted:
        raise ValueError("翻身缺少局部轮廓验收所需的帧")
    paw_lines = []
    for number in paw:
        pixels = np.asarray(images[number])
        row = cv2.cvtColor(pixels[385:386, 335:387], cv2.COLOR_RGBA2GRAY)[0] < 125
        starts = row & ~np.r_[False, row[:-1]]
        paw_lines.append(int(starts.sum()))
    stars, star_track = [], []
    for number in star:
        image = np.asarray(images[number])[290:354, 227:286]
        _, _, stats, centers = cv2.connectedComponentsWithStats(blue_ink(image).astype(np.uint8))
        visible = stats[1:, cv2.CC_STAT_AREA] >= 30
        stars.append(int(visible.sum()))
        if not stars[-1]:
            raise ValueError(f"第 {number} 帧找不到蓝色星形饰纹")
        star_track.append(centers[1 + np.argmax(stats[1:, cv2.CC_STAT_AREA])])
    ear_track = np.array([ear_center(images[number])[1] for number in ear])
    lift_track = pink_pad_track(images, lift, (346, 378, 424, 461))
    extension_track = pink_pad_track(images, extension, (251, 313, 425, 410))
    crown = np.asarray(images[342])[200:279, 132:227, 3]
    crown_distance = cv2.distanceTransform(np.uint8(crown < 136), cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
    result = {
        "paw_scanline_max_strokes": max(paw_lines),
        "blue_star_max_instances": max(stars),
        "blue_star_step_px": round(float(np.linalg.norm(np.diff(star_track, axis=0), axis=1).max()), 4),
        "ear_vertical_d2": round(float(np.abs(np.diff(ear_track, n=2)).max()), 4),
        "foremost_paw_lift_step_px": round(float(np.linalg.norm(np.diff(lift_track, axis=0), axis=1).max()), 4),
        "foremost_paw_extension_d2": round(float(np.linalg.norm(np.diff(extension_track, n=2, axis=0), axis=1).max()), 4),
        "crown_detached_fringe_px": int(np.count_nonzero((crown >= 24) & (crown < 136) & (crown_distance >= 3))),
    }
    result["passed"] = (result["paw_scanline_max_strokes"] == result["blue_star_max_instances"] == 1
                        and result["blue_star_step_px"] < 4
                        and result["ear_vertical_d2"] < 1.2
                        and result["foremost_paw_lift_step_px"] < 8
                        and result["foremost_paw_extension_d2"] < 2.5
                        and result["crown_detached_fringe_px"] < 12)
    return result


def pink_pad_track(images, frames, box):
    x0, y0, x1, y1 = box
    points = []
    for number in frames:
        crop = np.asarray(images[number])[y0:y1, x0:x1].astype(np.int16)
        r, g, b, alpha = np.moveaxis(crop, 2, 0)
        pink = (r > 225) & (r - g > 38) & (r - b > 33) & (alpha > 240)
        count, _, stats, centers = cv2.connectedComponentsWithStats(np.uint8(pink))
        if count < 2:
            raise ValueError(f"第 {number} 帧找不到后爪肉垫")
        points.append(centers[1 + stats[1:, cv2.CC_STAT_AREA].argmax()])
    return np.array(points)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?", default=DEFAULT_ROLL)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--local-contours", action="store_true", help="check the forward roll's paw, star and ear")
    args = parser.parse_args()
    cv2.setNumThreads(1)
    report = measure_roll(args.directory)
    report["passed"] = (report["body_d2"]["max"] < 0.7 and report["horn_d2"]["max"] < 1.2
                        and report["edge_disappearance"]["max"] <= 30)
    if args.local_contours:
        report["local_contours"] = measure_local_contours(args.directory)
        report["passed"] &= report["local_contours"]["passed"]
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.strict and not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
