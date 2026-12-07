# SPDX-License-Identifier: CC-BY-NC-SA-4.0
# Original contributions only; upstream character rights are not relicensed.
"""Temporal color deflicker for every runtime sequence (final post-pass).

Run after build_smooth_playback.py (and after any roll rebuild). For each
sequence in fluid/manifest.json it measures the fur/ink palette of every frame,
smooths that curve over time and shifts each frame onto the smoothed curve.

* Only fur and outline ink are touched; alpha, eyes, horn, ornaments and mouth
  colors are never modified (see global_palette.shift_palette).
* First and last frames are pinned, so every A->B->C seam stays pixel-exact
  and the endpoint checks in validate_smooth_playback.py keep passing.
* Corrections below 0.75 levels are skipped, so still/eye-only/mouth-only
  sequences remain byte-identical.
* Outline ink is treated differently from fur: resampled in-betweens have
  lighter, softer lines than the crisp keys, so ink follows the local *darkest*
  envelope (the crisp keys) instead of the average, removing the sharpness
  pulse at key rate.
* The two roll directions stay exact reverses of each other.

Usage:  python tools/deflicker_sequences.py [--dry-run] [--only key1,key2]
"""
from pathlib import Path
import argparse
import json
import shutil

import numpy as np
from PIL import Image

from global_palette import shift_palette, signature

POSE_REFINEMENT = {"land/Single", "idel_stretch/Single", "touch_body_touch/A_Start", "touch_head_touch/A_Start"}

ROOT = Path(__file__).resolve().parents[1]
PET = ROOT / "DakamaoPet/PetMod/pet/dakamao"
FLUID = ROOT / "DakamaoPet/PetMod/fluid"
REPORT = ROOT / "tools/qa/deflicker.json"
SIGMA_MS = 110.0      # removes per-keyframe steps, keeps deliberate lighting changes
PIN_MS = 40.0         # fade the correction in/out next to the pinned endpoints
MIN_SHIFT = 0.75
ROLL_FORWARD = "sleep_roll_to_belly/Single"
ROLL_REVERSE = "sleep_roll_to_curled/Single"


def sequence_frames(config: dict) -> tuple[list[Path], np.ndarray]:
    source = PET if config.get("source") == "pet" else FLUID
    paths = sorted((source / config["path"]).glob("frame_*.png"))
    if config.get("frame_durations"):
        durations = np.asarray(config["frame_durations"], dtype=np.float64)
    else:
        durations = np.full(len(paths), float(config["frame_ms"]))
    starts = np.concatenate(([0.0], np.cumsum(durations)[:-1]))
    return paths, starts + durations / 2


def vectors(signatures: list[dict]) -> tuple[np.ndarray, np.ndarray]:
    """(frames, 4 materials, 3 channels) colors and (frames, 3) band brightness."""
    count = len(signatures)
    colors = np.full((count, 4, 3), np.nan)
    levels = np.full((count, 3), np.nan)
    for i, sig in enumerate(signatures):
        for band, value in enumerate(sig["bands"]):
            if value is not None:
                levels[i, band] = value[0]
                colors[i, band] = value[1]
        if sig["ink"] is not None:
            colors[i, 3] = sig["ink"]
    return colors, levels


def smooth(times: np.ndarray, values: np.ndarray) -> np.ndarray:
    """Gaussian smoothing on a non-uniform time axis, ignoring missing samples."""
    weights = np.exp(-0.5 * ((times[:, None] - times[None, :]) / SIGMA_MS) ** 2)
    flat = values.reshape(len(times), -1)
    valid = ~np.isnan(flat)
    filled = np.where(valid, flat, 0.0)
    total = weights @ valid.astype(np.float64)
    result = (weights @ filled) / np.maximum(total, 1e-9)
    result[~valid] = np.nan
    return result.reshape(values.shape)


def ink_envelope(times: np.ndarray, ink: np.ndarray) -> np.ndarray:
    """Darkest ink color in a local window, then smoothed (crisp-key level)."""
    if np.isnan(ink[:, 0]).all():
        return ink
    darkness = np.nanmean(ink, axis=1)
    envelope = np.full_like(ink, np.nan)
    for i, t in enumerate(times):
        window = (np.abs(times - t) <= 1.5 * SIGMA_MS) & ~np.isnan(darkness)
        if window.any():
            candidates = np.flatnonzero(window)
            envelope[i] = ink[candidates[np.argmin(darkness[candidates])]]
    smoothed = smooth(times, envelope)
    # Never lighten a frame: only lift soft in-betweens up to the crisp level.
    return np.where(np.nanmean(smoothed, axis=1, keepdims=True) < darkness[:, None], smoothed, ink)


def process(key: str, config: dict, dry_run: bool) -> dict:
    paths, times = sequence_frames(config)
    if len(paths) < 3:
        return {"frames": len(paths), "changed": 0, "max_shift": 0.0}
    images = [np.asarray(Image.open(path).convert("RGBA")) for path in paths]
    colors, levels = vectors([signature(image) for image in images])
    # A material that is missing from many frames is not a stable signal.
    for material in range(4):
        if np.isnan(colors[:, material, 0]).mean() > 0.3:
            colors[:, material] = np.nan
    target = smooth(times, colors)
    target[:, 3] = ink_envelope(times, colors[:, 3])
    corrections = target - colors
    span = np.minimum(times - times[0], times[-1] - times)
    pin = np.clip(span / PIN_MS, 0, 1)
    pin = pin * pin * (3 - 2 * pin)
    corrections *= pin[:, None, None]
    corrections = np.nan_to_num(corrections)
    steps_before = np.nanmax(np.abs(np.diff(colors, axis=0)), axis=(1, 2)) if len(paths) > 1 else np.zeros(1)
    changed, max_shift = 0, 0.0
    for i, (path, image) in enumerate(zip(paths, images)):
        shift = corrections[i]
        if i in (0, len(paths) - 1) or np.abs(shift).max() < MIN_SHIFT:
            continue
        bands = [b for b in range(3) if not np.isnan(levels[i, b]) and np.abs(shift[b]).max() >= 0.25]
        delta = {"knots": [float(levels[i, b]) for b in bands],
                 "offsets": [shift[b] for b in bands],
                 "ink": shift[3] if np.abs(shift[3]).max() >= 0.25 else None}
        corrected = shift_palette(image, delta)
        if np.array_equal(corrected, image):
            continue
        changed += 1
        max_shift = max(max_shift, float(np.abs(shift).max()))
        if not dry_run:
            Image.fromarray(corrected).save(path)
    return {"frames": len(paths), "changed": changed, "max_shift": round(max_shift, 2),
            "max_color_step_before": round(float(np.nan_to_num(steps_before).max()), 2)}


def main() -> None:
    from validate_motion_continuity import check
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--only", default="")
    args = parser.parse_args()
    manifest = json.loads((FLUID / "manifest.json").read_text(encoding="utf-8"))
    only = {item for item in args.only.split(",") if item}
    report = {}
    for key, config in manifest.items():
        if key == ROLL_REVERSE or (only and key not in only):
            continue
        report[key] = process(key, config, args.dry_run)
        if key != ROLL_FORWARD and not args.dry_run:
            _, issues = check(key, config)
            if key in POSE_REFINEMENT or issues:
                shaped = any("body_jump" in issue for issue in issues)
                report[key]["refined"] = refine_pose_sequence(key, config, stabilize_shape=shaped)
                _, remaining = check(key, config)
                if remaining:
                    report[key]["refined"] += refine_pose_sequence(
                        key, config, stabilize_shape=shaped, limit_steps=True)
        print(f"{key}: {report[key]}", flush=True)
    if ROLL_FORWARD in report and not args.dry_run:
        forward = sorted((FLUID / manifest[ROLL_FORWARD]["path"]).glob("frame_*.png"))
        reverse = sorted((FLUID / manifest[ROLL_REVERSE]["path"]).glob("frame_*.png"))
        if len(forward) != len(reverse):
            raise SystemExit("Roll directions have different frame counts")
        for source, destination in zip(forward, reversed(reverse)):
            for attempt in range(5):
                try:
                    shutil.copyfile(source, destination)
                    break
                except OSError:
                    if attempt == 4:
                        raise
                    import time
                    time.sleep(0.05)
        report[ROLL_REVERSE] = {"mirrored_from": ROLL_FORWARD}
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps({"sigma_ms": SIGMA_MS, "pin_ms": PIN_MS, "dry_run": args.dry_run,
                                  "sequences": report}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"deflicker sequences={len(report)} frames_changed={sum(v.get('changed', 0) for v in report.values())}")


def refine_pose_sequence(key, config, *, stabilize_shape=False, limit_steps=False):
    """Remove short luminance spikes and even out the planted landing trajectory."""
    import cv2
    from global_palette import _fur_weight, _ink_weight
    from validate_motion_continuity import measure

    cv2.setNumThreads(1)
    paths, times = sequence_frames(config)
    pictures = [Image.open(path).convert("RGBA") for path in paths]
    if len(pictures) < 3:
        return 0
    color, center = [], []
    for frame in pictures:
        probe = measure(np.asarray(frame), include_pixels=False)
        color.append((probe['fur'], probe['ink']))
        center.append(probe['centroid'])
    color, center = np.asarray(color), np.asarray(center)

    def target(values, sigma):
        weights = np.exp(-0.5 * ((times[:, None] - times) / sigma) ** 2)
        valid = np.isfinite(values)
        wanted = (weights @ np.nan_to_num(values)) / np.maximum(weights @ valid, 1e-6)
        # Keep the two authored phase joins exactly, and merge their correction
        # into the first/last few samples rather than opening a new seam.
        weight = np.exp(-np.abs(times[:, None] - times[[0, -1]]) / sigma)
        edges = values[[0, -1]] - wanted[[0, -1]]
        return wanted + weight @ np.nan_to_num(edges)

    color_target = target(color, 55)
    center_target = target(center, 52) if stabilize_shape or key == "land/Single" else center
    if limit_steps:
        def limit_motion(values, limit):
            editable = np.nan_to_num(values.copy())
            for _ in range(100):
                changed = False
                for i in range(1, len(editable)):
                    delta = editable[i] - editable[i-1]
                    distance = float(np.sqrt(np.sum(delta**2)))
                    if distance <= limit + .001:
                        continue
                    left, right = i > 1, i < len(editable) - 1
                    if not (left or right):
                        continue
                    shift = delta * ((1 - limit / distance) / (left + right))
                    editable[i-1] += left * shift
                    editable[i] -= right * shift
                    changed = True
                if not changed:
                    break
            return editable
        color_target = np.column_stack([limit_motion(color[:, 0], 1.45), limit_motion(color[:, 1], 10.5)])
        if stabilize_shape:
            center_target = limit_motion(center, 4.5)
    updated = 0
    half_open_walk = key in {"walk_left/B_Loop", "walk_right/B_Loop"}
    for i, image in enumerate(pictures[1:] if half_open_walk else pictures[1:-1], 1):
        dx, dy = np.clip(center_target[i] - center[i], -7, 7)
        if abs(dx) + abs(dy) > .04:
            ground = 496
            scale = (ground - center[i, 1]) / (ground - center[i, 1] - dy)
            image = image.transform(image.size, Image.Transform.AFFINE,
                (1, 0, -dx, 0, scale, ground * (1 - scale)), Image.Resampling.BICUBIC)

        raw = np.asarray(image).copy()
        for _ in range(4 if limit_steps else 2):
            probe = measure(raw, include_pixels=False)
            fur_delta, ink_delta = np.clip(color_target[i] - (probe['fur'], probe['ink']), (-9, -24), (9, 24))
            fur_delta, ink_delta = np.nan_to_num((fur_delta, ink_delta))
            if max(abs(fur_delta), abs(ink_delta)) < .35:
                break
            left, top, right, bottom = image.getbbox()
            subset = raw[top:bottom, left:right]
            rgb = subset[..., :3].astype(np.float32)
            alpha = subset[..., 3]
            correction = fur_delta * _fur_weight(rgb, alpha) + ink_delta * _ink_weight(rgb, alpha)
            subset[..., :3] = np.uint8(np.clip(np.rint(rgb + correction[..., None]), 0, 255))
        if not np.array_equal(raw, np.asarray(pictures[i])):
            Image.fromarray(raw).save(paths[i], compress_level=3)
            updated += 1
    return updated


if __name__ == "__main__":
    main()
