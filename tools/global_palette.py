# SPDX-License-Identifier: CC-BY-NC-SA-4.0
# Original contributions only; upstream character rights are not relicensed.
"""Material-aware palette tools shared by every keyframe, morph and sequence.

GPT keyframes are generated independently, so the same silver fur and brown
outline arrive with slightly different colors in every drawing. When the
animation hands off from one drawing to the next this shows up as a color pop.

* ``signature`` measures the neutral fur (three brightness bands) and the
  outline ink of one RGBA frame.
* ``shift_palette`` moves only those materials by a per-band offset, with a
  feathered mask that protects saturated eyes, horn, ornaments and mouth.
* ``normalize_keyframe`` pulls every picture-style keyframe toward
  ``front_neutral`` once, before any interpolation.

Alpha is never modified, so silhouettes and all geometry checks stay exact.
"""
from pathlib import Path
import json

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
KEYS = ROOT / "tools/keyframes/picture_style"
REPORT_PATH = ROOT / "tools/qa/palette-calibration.json"
# The darkest fur band (<150) covers well under 1% of the pixels in almost
# every drawing; matching it only amplifies noise.
BANDS = ((150, 210), (210, 245), (245, 256))
MIN_BAND_PIXELS = 400
FUR_LIMIT = 16.0
INK_LIMIT = 40.0
REPORT: dict = {}


def _fur_weight(rgb: np.ndarray, alpha: np.ndarray) -> np.ndarray:
    """1 on neutral silver fur, 0 on saturated accents, feathered between."""
    saturation = (rgb.max(axis=2) - rgb.min(axis=2)) / np.maximum(rgb.max(axis=2), 1)
    weight = np.clip((0.17 - saturation) / 0.04, 0, 1)
    weight *= np.clip((12 - np.abs(rgb[..., 1] - rgb[..., 2])) / 3, 0, 1)
    weight *= np.clip((20 - (rgb[..., 0] - rgb[..., 1])) / 3, 0, 1)
    weight *= np.clip(((rgb[..., 0] - rgb[..., 1]) + 9) / 3, 0, 1)
    weight *= np.clip((rgb.mean(axis=2) - 140) / 10, 0, 1)
    return weight * (alpha > 0)


def _ink_weight(rgb: np.ndarray, alpha: np.ndarray) -> np.ndarray:
    """Brown outline ink, including the antialiased silhouette edge."""
    weight = np.clip((135 - rgb[..., 1]) / 6, 0, 1)
    weight *= np.clip(((rgb[..., 0] - rgb[..., 1]) - 8) / 3, 0, 1)
    weight *= np.clip((48 - (rgb[..., 0] - rgb[..., 1])) / 3, 0, 1)
    weight *= np.clip((22 - np.abs(rgb[..., 2] - rgb[..., 1])) / 3, 0, 1)
    return weight * (alpha > 0)


def _channel_medians(colors: np.ndarray) -> np.ndarray:
    """Exact medians for byte-valued pixels, using 256 bins per channel."""
    count = len(colors)
    ranks = ((count - 1) // 2, count // 2)
    return np.float32([
        np.searchsorted(np.bincount(channel, minlength=256).cumsum(), ranks, side="right").mean()
        for channel in colors.T
    ])


def signature(pixels: np.ndarray) -> dict:
    """Median colors of the fur bands and of the outline ink (None if absent)."""
    pixels = np.asarray(pixels)
    opaque = pixels[pixels[..., 3] > 250]
    rgb = opaque[None, ..., :3].astype(np.float32)
    alpha = opaque[None, ..., 3]
    brightness = rgb.mean(axis=2)
    fur = (_fur_weight(rgb, alpha) > 0.99) & (alpha > 250)
    bands = []
    for low, high in BANDS:
        mask = fur & (brightness >= low) & (brightness < high)
        if mask.sum() < MIN_BAND_PIXELS:
            bands.append(None)
        else:
            bands.append((float(brightness[mask].mean()), _channel_medians(opaque[mask[0], :3])))
    ink = (_ink_weight(rgb, alpha) > 0.99) & (alpha > 250)
    ink_color = _channel_medians(opaque[ink[0], :3]) if ink.sum() >= MIN_BAND_PIXELS else None
    return {"bands": bands, "ink": ink_color}


def palette_delta(source: dict, target: dict, fur_limit: float = FUR_LIMIT,
                  ink_limit: float = INK_LIMIT) -> dict:
    """Per-band offsets that move ``source`` colors onto ``target`` colors."""
    knots, offsets = [], []
    for got, want in zip(source["bands"], target["bands"]):
        if got is None or want is None:
            continue
        knots.append(got[0])
        offsets.append(np.clip(want[1] - got[1], -fur_limit, fur_limit))
    ink = None
    if source["ink"] is not None and target["ink"] is not None:
        ink = np.clip(target["ink"] - source["ink"], -ink_limit, ink_limit)
    return {"knots": knots, "offsets": offsets, "ink": ink}


def scale_delta(delta: dict, amount: float) -> dict:
    return {"knots": delta["knots"],
            "offsets": [offset * amount for offset in delta["offsets"]],
            "ink": None if delta["ink"] is None else delta["ink"] * amount}


def is_noop(delta: dict, tolerance: float = 0.5) -> bool:
    values = [np.abs(offset).max() for offset in delta["offsets"]]
    if delta["ink"] is not None:
        values.append(float(np.abs(delta["ink"]).max()))
    return not values or max(values) < tolerance


def shift_palette(pixels: np.ndarray, delta: dict) -> np.ndarray:
    """Apply a palette delta to fur and ink only. Returns a new uint8 array."""
    pixels = np.asarray(pixels)
    if is_noop(delta):
        return pixels.copy()
    rgb = pixels[..., :3].astype(np.float32)
    alpha = pixels[..., 3]
    result = rgb.copy()
    if delta["offsets"]:
        brightness = rgb.mean(axis=2)
        order = np.argsort(delta["knots"])
        knots = [float(delta["knots"][i]) for i in order]
        offsets = np.asarray([delta["offsets"][i] for i in order], dtype=np.float32)
        # Fade the correction out toward the dark ink range and pure white.
        knots = [140.0] + knots + [256.0]
        offsets = np.concatenate((np.zeros((1, 3)), offsets, offsets[-1:] * 0.5))
        fur = _fur_weight(rgb, alpha)
        for channel in range(3):
            result[..., channel] += np.interp(brightness, knots, offsets[:, channel]) * fur
    if delta["ink"] is not None:
        ink = _ink_weight(rgb, alpha)
        result += ink[..., None] * np.asarray(delta["ink"], dtype=np.float32)
    output = pixels.copy()
    output[..., :3] = np.uint8(np.clip(np.rint(result), 0, 255))
    return output


_REFERENCE_SIGNATURE = None


def reference_signature() -> dict:
    global _REFERENCE_SIGNATURE
    if _REFERENCE_SIGNATURE is None:
        reference = np.asarray(Image.open(KEYS / "front_neutral.png").convert("RGBA"))
        _REFERENCE_SIGNATURE = signature(reference)
    return _REFERENCE_SIGNATURE


def normalize_keyframe(image: Image.Image, name: str, skip: set | frozenset = frozenset()) -> Image.Image:
    """Pull one generated keyframe onto the approved front_neutral palette."""
    if name == "front_neutral" or name in skip:
        return image
    pixels = np.asarray(image.convert("RGBA"))
    before = signature(pixels)
    corrected = pixels
    # Band offsets overlap through the interpolation curve; a second pass
    # removes most of the residual without touching accents or alpha.
    for _ in range(3):
        delta = palette_delta(signature(corrected), reference_signature())
        if is_noop(delta, 1.0): break
        corrected = shift_palette(corrected, delta)
    after = signature(corrected)
    REPORT[name] = {
        "fur_before": [None if band is None else band[1].round(1).tolist() for band in before["bands"]],
        "fur_after": [None if band is None else band[1].round(1).tolist() for band in after["bands"]],
        "ink_before": None if before["ink"] is None else before["ink"].round(1).tolist(),
        "ink_after": None if after["ink"] is None else after["ink"].round(1).tolist(),
        "alpha_unchanged": bool(np.array_equal(pixels[..., 3], corrected[..., 3])),
    }
    return Image.fromarray(corrected)


def write_report() -> None:
    target = reference_signature()
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps({
        "reference": "front_neutral",
        "reference_fur": [None if band is None else band[1].round(1).tolist() for band in target["bands"]],
        "reference_ink": None if target["ink"] is None else target["ink"].round(1).tolist(),
        "keyframes": REPORT,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
