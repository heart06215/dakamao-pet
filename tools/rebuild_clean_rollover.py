# SPDX-License-Identifier: CC-BY-NC-SA-4.0
"""Replaces ONLY the twitchy sleep rollover sequences in DakamaoPet/PetMod
with a silky-smooth 60fps spring-roll transition between exact curled_b and belly_b frames."""
from __future__ import annotations

import json
import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
PET_SLEEP = ROOT / "DakamaoPet/PetMod/pet/dakamao/sleep"
FLUID_SLEEP = ROOT / "DakamaoPet/PetMod/fluid/sleep"
MANIFEST_PATH = ROOT / "DakamaoPet/PetMod/fluid/manifest.json"


def smoothstep(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3.0 - 2.0 * t)


def warp_rgba(rgba: np.ndarray, pivot_x: float, pivot_y: float, dx: float, dy: float, rot_deg: float, sx: float, sy: float) -> np.ndarray:
    h, w = rgba.shape[:2]
    rad = math.radians(rot_deg)
    c, s = math.cos(rad), math.sin(rad)
    # Transform: T(pivot + (dx, dy)) * R(rot) * S(sx, sy) * T(-pivot)
    a00 = c * sx
    a01 = -s * sy
    a10 = s * sx
    a11 = c * sy
    tx = (pivot_x + dx) - (a00 * pivot_x + a01 * pivot_y)
    ty = (pivot_y + dy) - (a10 * pivot_x + a11 * pivot_y)
    M = np.array([[a00, a01, tx], [a10, a11, ty]], dtype=np.float32)

    # Warp in premultiplied alpha space to avoid dark haloing at edges!
    alpha = rgba[..., 3:4].astype(np.float32) / 255.0
    premul = np.concatenate([rgba[..., :3].astype(np.float32) * alpha, rgba[..., 3:4].astype(np.float32)], axis=2)
    warped = cv2.warpAffine(premul, M, (w, h), flags=cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0, 0))
    wa = np.clip(warped[..., 3:4], 0.0, 255.0)
    out_rgb = np.where(wa > 0.5, np.clip(warped[..., :3] / np.maximum(wa / 255.0, 1e-4), 0.0, 255.0), 0.0)
    return np.uint8(np.clip(np.rint(np.concatenate([out_rgb, wa], axis=2)), 0, 255))


def blend_rgba(a_img: np.ndarray, b_img: np.ndarray, t: float) -> np.ndarray:
    s = smoothstep(t)
    w_a = (1.0 - s) ** 0.55
    w_b = s ** 0.72
    aa = (a_img[..., 3:4].astype(np.float32) / 255.0) * w_a
    ab = (b_img[..., 3:4].astype(np.float32) / 255.0) * w_b
    # Porter-Duff over (b over a)
    out_a = ab + aa * (1.0 - ab)
    out_premul = b_img[..., :3].astype(np.float32) * ab + a_img[..., :3].astype(np.float32) * aa * (1.0 - ab)
    out_rgb = np.where(out_a > 1e-4, np.clip(out_premul / np.maximum(out_a, 1e-4), 0.0, 255.0), 0.0)
    return np.uint8(np.clip(np.rint(np.concatenate([out_rgb, np.clip(out_a * 255.0, 0.0, 255.0)], axis=2)), 0, 255))


def render_roll_frame(curled: np.ndarray, belly: np.ndarray, t: float, to_belly: bool, pivot: tuple[float, float]) -> np.ndarray:
    if t <= 0.0:
        return curled.copy() if to_belly else belly.copy()
    if t >= 1.0:
        return belly.copy() if to_belly else curled.copy()

    p = smoothstep(t) if to_belly else 1.0 - smoothstep(t)
    px, py = pivot

    curl_comp = smoothstep(min(1.0, max(0.0, p / 0.50)))
    curled_w = warp_rgba(
        curled, px, py,
        dx=0.0,
        dy=-curl_comp * 15.0,
        rot_deg=-curl_comp * 12.0,
        sx=1.0 - curl_comp * 0.20,
        sy=1.0 - curl_comp * 0.54,
    )

    open_t = min(1.0, max(0.0, (p - 0.48) / 0.52))
    open_ease = smoothstep(open_t)
    spring_over = math.sin((open_t - 0.35) / 0.65 * math.pi * 1.8) * (1.0 - open_t) * 0.075 if open_t > 0.35 else 0.0
    belly_sy = 0.46 + open_ease * 0.54 + spring_over
    belly_sx = 0.80 + open_ease * 0.20 - spring_over * 0.45
    belly_w = warp_rgba(
        belly, px, py,
        dx=0.0,
        dy=-(1.0 - open_ease) * 14.0,
        rot_deg=(1.0 - open_ease) * 12.0,
        sx=belly_sx,
        sy=belly_sy,
    )

    if p < 0.44:
        return curled_w
    if p > 0.56:
        return belly_w
    return blend_rgba(curled_w, belly_w, (p - 0.44) / 0.12)


def write_sequence(target_dir: Path, frames: list[np.ndarray], digits: int) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    for old in target_dir.glob("*.png"):
        old.unlink()
    for idx, arr in enumerate(frames, start=1):
        Image.fromarray(arr).save(target_dir / f"frame_{idx:0{digits}d}.png")


def main() -> None:
    curled_path = sorted((PET_SLEEP / "curled_b").glob("*.png"))[0]
    belly_path = sorted((PET_SLEEP / "belly_b").glob("*.png"))[0]
    curled = np.asarray(Image.open(curled_path).convert("RGBA"))
    belly = np.asarray(Image.open(belly_path).convert("RGBA"))

    # Anchor pivot at bottom-center of the resting cat silhouette so she rolls cleanly on the floor
    ys_c, xs_c = np.where(curled[..., 3] > 20)
    ys_b, xs_b = np.where(belly[..., 3] > 20)
    pivot_x = float((xs_c.mean() + xs_b.mean()) * 0.5)
    pivot_y = float(max(ys_c.max(), ys_b.max()) - 12.0)

    n_frames = 60
    to_belly_frames = [render_roll_frame(curled, belly, i / (n_frames - 1), True, (pivot_x, pivot_y)) for i in range(n_frames)]
    to_curled_frames = [render_roll_frame(curled, belly, i / (n_frames - 1), False, (pivot_x, pivot_y)) for i in range(n_frames)]

    write_sequence(PET_SLEEP / "flip_to_belly_single", to_belly_frames, digits=2)
    write_sequence(PET_SLEEP / "flip_to_curled_single", to_curled_frames, digits=2)
    write_sequence(FLUID_SLEEP / "flip_to_belly_single", to_belly_frames, digits=4)
    write_sequence(FLUID_SLEEP / "flip_to_curled_single", to_curled_frames, digits=4)

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    for key in ("sleep_roll_to_belly/Single", "sleep_roll_to_curled/Single"):
        manifest[key]["count"] = n_frames
        manifest[key]["frame_ms"] = 16
        manifest[key]["duration_ms"] = n_frames * 16
    MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Save 12-frame QA preview sheet
    sample_idx = np.linspace(0, n_frames - 1, 12).round().astype(int)
    cols, rows = 4, 3
    cw, ch = 260, 275
    sheet = Image.new("RGBA", (cols * cw, rows * ch), (48, 52, 60, 255))
    draw = ImageDraw.Draw(sheet)
    for k, fi in enumerate(sample_idx):
        im = Image.fromarray(to_belly_frames[fi]).resize((246, 246), Image.Resampling.LANCZOS)
        x, y = (k % cols) * cw + 7, (k // cols) * ch + 22
        sheet.alpha_composite(im, (x, y))
        draw.text((x + 4, y - 16), f"frame_{fi+1:02d}/60 (t={fi/(n_frames-1):.2f})", fill=(255, 255, 255, 255))
    qa_path = ROOT / ".build/clean_rollover_qa.png"
    qa_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(qa_path)
    print(f"Replaced rollover cleanly: frames={n_frames}, duration={n_frames*16}ms, pivot=({pivot_x:.1f},{pivot_y:.1f})")


if __name__ == "__main__":
    main()
