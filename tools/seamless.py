# SPDX-License-Identifier: CC-BY-NC-SA-4.0
# Original contributions only; upstream character rights are not relicensed.
"""Seam-free in-betweens between two independently generated drawings.

The previous ``midpoint(..., single_texture=True)`` path showed pixels from
drawing A up to fraction 0.5 and from drawing B after it. Every keyframe pair
therefore had one frame where texture, outline color and (for large posture
changes, which skipped horizontal alignment) the whole body position switched
at once. That switch is the periodic pop/twitch visible in walk, stretch,
landing and body-touch.

``seamless_inbetween`` removes the switch in three steps:

1. Color ramp: the fur/ink palette of both drawings is moved to the same
   interpolated palette for this fraction, so the texture handoff carries no
   color step even when the two GPT images disagree.
2. Geometric pre-alignment (large changes only): both drawings are mapped onto
   the interpolated bounding box and horn anchor on *both* axes, so the body
   centre moves continuously instead of jumping at the handoff.
3. Bidirectional inverse-warp along DIS optical flow, then a spatially swept,
   feathered texture handoff spanning several output frames.

Endpoints are returned unchanged (fraction 0 / 1), so seams with neighbouring
phases remain pixel-exact.
"""
from functools import lru_cache

import cv2
import numpy as np
from PIL import Image, ImageFilter

from global_palette import palette_delta, scale_delta, shift_palette, signature

SIZE = 512
_X, _Y = np.meshgrid(np.arange(SIZE, dtype=np.float32), np.arange(SIZE, dtype=np.float32))
LARGE_CHANGE_PX = 24
# Handoff sweep: each pixel crossfades over FEATHER of the pair's progress,
# and the sweep travels across the body between SWEEP_START and SWEEP_END.
SWEEP_START, SWEEP_END, FEATHER = 0.30, 0.70, 0.22
# Resampling softens 3-4px outlines; without compensation every in-between is
# lighter/blurrier than the crisp keys around it, which pulses at key rate.
UNSHARP_SIGMA, UNSHARP_AMOUNT, UNSHARP_THRESHOLD = 0.7, 0.7, 2 / 255


def _premultiplied(pixels: np.ndarray) -> np.ndarray:
    result = pixels.astype(np.float32) / 255.0
    result[..., :3] *= result[..., 3:4]
    return result


def _unpremultiplied(pixels: np.ndarray) -> Image.Image:
    alpha = np.clip(pixels[..., 3:4], 0, 1)
    rgb = np.clip(pixels[..., :3], 0, alpha) / np.maximum(alpha, 0.001)
    return Image.fromarray(np.uint8(np.clip(np.rint(np.concatenate((rgb, alpha), axis=2) * 255), 0, 255)))


def _interpolated_signature(first: dict, second: dict, fraction: float) -> dict:
    bands = []
    for a, b in zip(first["bands"], second["bands"]):
        bands.append(None if a is None or b is None else
                     (a[0] * (1 - fraction) + b[0] * fraction, a[1] * (1 - fraction) + b[1] * fraction))
    ink = None if first["ink"] is None or second["ink"] is None else \
        first["ink"] * (1 - fraction) + second["ink"] * fraction
    return {"bands": bands, "ink": ink}


def _bounds(pixels: np.ndarray):
    mask = pixels[..., 3] > 240
    rows, columns = np.flatnonzero(mask.any(axis=1)), np.flatnonzero(mask.any(axis=0))
    if rows.size == 0:
        return None
    return int(columns[0]), int(rows[0]), int(columns[-1]) + 1, int(rows[-1]) + 1


def _anchor(pixels: np.ndarray, bounds) -> float:
    """Median row of the gold horn; falls back to the upper third of the body."""
    p = pixels.astype(np.int16)
    gold = (p[..., 0] > p[..., 1] + 15) & (p[..., 1] > p[..., 2] + 30) & (p[..., 3] > 240)
    rows = np.nonzero(gold)[0]
    top, bottom = bounds[1], bounds[3]
    anchor = float(np.median(rows)) if rows.size else top + (bottom - top) / 3
    return float(np.clip(anchor, top + 2, bottom - 2))


def _align(premul: np.ndarray, source, target) -> np.ndarray:
    """Map a drawing from its own box/anchor onto the target box/anchor."""
    (sl, st, sr, sb, sa), (tl, tt, tr, tb, ta) = source, target
    # Knots must be strictly increasing; boxes may touch the frame edge.
    edge = lambda v: float(np.clip(v, 1, SIZE - 2))
    map_x = np.interp(_X, [-1, edge(tl), edge(tr), SIZE], [-1, edge(sl), edge(sr), SIZE]).astype(np.float32)
    map_y = np.interp(_Y, [-1, edge(tt), ta, edge(tb), SIZE], [-1, edge(st), sa, edge(sb), SIZE]).astype(np.float32)
    return cv2.remap(premul, map_x, map_y, cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT)


def _gray(premul: np.ndarray) -> np.ndarray:
    rgb = premul[..., :3] + (1 - premul[..., 3:4]) * 0.5
    return cv2.cvtColor(np.uint8(np.clip(rgb * 255, 0, 255)), cv2.COLOR_RGB2GRAY)


@lru_cache(maxsize=64)
def _fields(first: bytes, second: bytes):
    half = (SIZE // 2, SIZE // 2)
    a = cv2.resize(np.frombuffer(first, np.uint8).reshape(SIZE, SIZE), half, interpolation=cv2.INTER_AREA)
    b = cv2.resize(np.frombuffer(second, np.uint8).reshape(SIZE, SIZE), half, interpolation=cv2.INTER_AREA)
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    dis.setFinestScale(0)
    dis.setGradientDescentIterations(40)
    dis.setVariationalRefinementIterations(10)
    return tuple(cv2.resize(flow, (SIZE, SIZE), interpolation=cv2.INTER_LINEAR) * 2
                 for flow in (dis.calc(a, b, None), dis.calc(b, a, None)))


def _inverse_warp(pixels: np.ndarray, flow: np.ndarray, amount: float) -> np.ndarray:
    u, v = _X.copy(), _Y.copy()
    for _ in range(5):
        displacement = cv2.remap(flow, u, v, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        u = _X - displacement[..., 0] * amount
        v = _Y - displacement[..., 1] * amount
    return cv2.remap(pixels, u, v, cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT)


def _handoff(fraction: float) -> np.ndarray:
    threshold = SWEEP_START + (SWEEP_END - SWEEP_START) * (1 - _X / (SIZE - 1))
    transfer = np.clip((fraction - threshold) / FEATHER + 0.5, 0, 1)
    return (transfer * transfer * (3 - 2 * transfer))[..., None]


@lru_cache(maxsize=8)
def _pair_info(first: bytes, second: bytes):
    a = np.frombuffer(first, np.uint8).reshape(SIZE, SIZE, 4)
    b = np.frombuffer(second, np.uint8).reshape(SIZE, SIZE, 4)
    bounds_a, bounds_b = _bounds(a), _bounds(b)
    sig_a, sig_b = signature(a), signature(b)
    delta = palette_delta(sig_a, sig_b)
    if bounds_a is None or bounds_b is None:
        return None, None, delta, False, sig_a, sig_b
    box_a = bounds_a + (_anchor(a, bounds_a),)
    box_b = bounds_b + (_anchor(b, bounds_b),)
    large = max(abs(p - q) for p, q in zip(box_a, box_b)) > LARGE_CHANGE_PX
    return box_a, box_b, delta, large, sig_a, sig_b


@lru_cache(maxsize=64)
def _large_pair_fields(first: bytes, second: bytes, box_a, box_b):
    a = _premultiplied(np.frombuffer(first, np.uint8).reshape(SIZE, SIZE, 4))
    b = _premultiplied(np.frombuffer(second, np.uint8).reshape(SIZE, SIZE, 4))
    mid_box = tuple(0.5 * (p + q) for p, q in zip(box_a, box_b))
    mid_a = _align(a, box_a, mid_box)
    mid_b = _align(b, box_b, mid_box)
    return mid_box, _fields(_gray(mid_a).tobytes(), _gray(mid_b).tobytes())


def seamless_inbetween(first: Image.Image, second: Image.Image, fraction: float) -> Image.Image:
    fraction = float(fraction)
    if fraction <= 0:
        return first.copy()
    if fraction >= 1:
        return second.copy()
    a = np.asarray(first.convert("RGBA"))
    b = np.asarray(second.convert("RGBA"))
    if a.shape != (SIZE, SIZE, 4) or b.shape != (SIZE, SIZE, 4):
        raise ValueError("seamless_inbetween expects 512x512 RGBA frames")
    a_bytes, b_bytes = a.tobytes(), b.tobytes()
    box_a, box_b, delta, large, sig_a, sig_b = _pair_info(a_bytes, b_bytes)

    # 1. Both textures carry the palette interpolated for this instant.
    colored_a = _premultiplied(shift_palette(a, scale_delta(delta, fraction)))
    colored_b = _premultiplied(shift_palette(b, scale_delta(delta, fraction - 1)))

    # 2. Large posture changes: compute optical flow ONCE in the midpoint box,
    #    warp in midpoint space, then map onto the interpolated target box.
    if large:
        mid_box, (forward, backward) = _large_pair_fields(a_bytes, b_bytes, box_a, box_b)
        warped_a = _inverse_warp(_align(colored_a, box_a, mid_box), forward, fraction)
        warped_b = _inverse_warp(_align(colored_b, box_b, mid_box), backward, 1 - fraction)
        transfer = _handoff(fraction)
        target = tuple(p * (1 - fraction) + q * fraction for p, q in zip(box_a, box_b))
        mixed = _align(warped_a * (1 - transfer) + warped_b * transfer, mid_box, target)
    else:
        plain_a, plain_b = _premultiplied(a), _premultiplied(b)
        forward, backward = _fields(_gray(plain_a).tobytes(), _gray(plain_b).tobytes())
        warped_a = _inverse_warp(colored_a, forward, fraction)
        warped_b = _inverse_warp(colored_b, backward, 1 - fraction)
        transfer = _handoff(fraction)
        mixed = warped_a * (1 - transfer) + warped_b * transfer

    # 4. Restore outline crispness in premultiplied space (alpha untouched, so no
    #    halo at the silhouette), then lock the palette of the in-between to the
    #    value interpolated between the two keys (no lighter/blurred pulse).
    rgb = mixed[..., :3]
    detail = rgb - cv2.GaussianBlur(rgb, (0, 0), UNSHARP_SIGMA)
    detail[np.abs(detail) < UNSHARP_THRESHOLD] = 0
    mixed = mixed.copy()
    mixed[..., :3] = rgb + UNSHARP_AMOUNT * detail
    pixels = np.asarray(_unpremultiplied(mixed))
    lock = palette_delta(signature(pixels), _interpolated_signature(sig_a, sig_b, fraction),
                         fur_limit=8, ink_limit=40)
    return Image.fromarray(shift_palette(pixels, lock))
