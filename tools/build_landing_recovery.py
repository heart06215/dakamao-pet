# SPDX-License-Identifier: CC-BY-NC-SA-4.0
"""Rebuild only the falling, squash and recovery transition from the existing art."""

import argparse
from itertools import accumulate
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2
import numpy as np
from PIL import Image

from global_palette import normalize_keyframe
from landing_side_contour import refine_side_contours
from seamless import _fields, _gray, _inverse_warp, _premultiplied, _unpremultiplied
from sleep_roll_landmarks import monotone_track


ROOT = Path(__file__).resolve().parents[1]
FLUID = ROOT / 'DakamaoPet/PetMod/fluid'
FALLING = ROOT / 'DakamaoPet/PetMod/pet/dakamao/common/falling_single/frame_01.png'
BASE = ROOT / 'tools/base_frames/common/fall_single'
DRAWINGS = ROOT / 'tools/keyframes/picture_style'
IDLE = FLUID / 'default/breathe_b/frame_0001.png'
STEP_MS = 16
PRONE_START_MS = 416
PRONE_END_MS = 544
APPROACH_DURATION_MS = 300
PRONE_HOLD_MS = 800
BOUNDARY = [(0, 0), (511, 0), (511, 511), (0, 511), (256, 0), (511, 256), (256, 511), (0, 256)]

# Horn tip and root, left and right eye, mouth, ear tips, ribbon ends,
# outer cheeks, front paws, hind paw, tail top/outer edge/curl.
POSES = (
    (0, 'falling', [(261, 58), (264, 140), (224, 194), (287, 205), (250, 216), (199, 80), (369, 114), (155, 133), (379, 176), (135, 212), (368, 233), (181, 245), (313, 269), (308, 348), (294, 374), (321, 410), (264, 424)]),
    (240, 'fall_impact_front', [(253, 185), (253, 280), (218, 343), (293, 345), (253, 365), (157, 220), (360, 222), (129, 284), (388, 288), (125, 386), (393, 385), (190, 478), (319, 478), (355, 436), (408, 300), (454, 382), (407, 399)]),
    (PRONE_START_MS, 1, [(226, 319), (242, 400), (208, 454), (282, 454), (240, 470), (146, 340), (364, 340), (118, 400), (383, 397), (126, 444), (369, 445), (109, 475), (378, 477), (416, 446), (352, 210), (430, 292), (333, 295)]),
    (PRONE_END_MS, 1, [(226, 319), (242, 400), (208, 454), (282, 454), (240, 470), (146, 340), (364, 340), (118, 400), (383, 397), (126, 444), (369, 445), (109, 475), (378, 477), (416, 446), (352, 210), (430, 292), (333, 295)]),
    (704, 'fall_recover', [(185, 270), (203, 361), (171, 416), (246, 416), (204, 434), (112, 289), (322, 286), (90, 361), (350, 362), (77, 433), (336, 432), (128, 470), (273, 473), (407, 457), (374, 237), (438, 321), (359, 322)]),
    (864, 5, [(161, 236), (171, 328), (141, 390), (204, 390), (165, 410), (111, 280), (289, 289), (78, 339), (307, 359), (88, 434), (291, 445), (111, 477), (221, 482), (386, 470), (379, 273), (441, 350), (352, 353)]),
    (1008, 7, [(159, 233), (167, 320), (136, 373), (196, 374), (162, 395), (107, 271), (276, 275), (75, 328), (298, 340), (87, 419), (304, 414), (114, 474), (194, 480), (357, 475), (370, 311), (433, 392), (352, 377)]),
    (1248, 9, [(155, 192), (167, 286), (130, 334), (193, 343), (154, 359), (110, 233), (290, 244), (78, 294), (309, 307), (70, 415), (312, 394), (131, 479), (199, 483), (408, 467), (400, 322), (448, 391), (389, 380)]),
    (1504, 11, [(166, 190), (169, 279), (136, 313), (193, 321), (156, 336), (112, 224), (282, 235), (77, 278), (296, 298), (72, 399), (309, 397), (126, 476), (212, 478), (365, 474), (383, 324), (441, 391), (383, 391)]),
    (1760, 13, [(199, 141), (195, 242), (159, 287), (231, 296), (191, 314), (125, 175), (322, 186), (88, 238), (363, 256), (76, 365), (344, 367), (166, 476), (232, 478), (297, 470), (389, 316), (438, 387), (371, 389)]),
    (1984, 14, [(212, 115), (211, 220), (169, 278), (247, 283), (201, 299), (136, 147), (337, 164), (92, 226), (364, 243), (87, 340), (354, 342), (188, 478), (248, 480), (311, 474), (391, 316), (430, 397), (367, 389)]),
    (2352, 'idle', [(255, 138), (256, 239), (216, 298), (293, 302), (252, 315), (156, 177), (353, 177), (130, 245), (384, 248), (111, 348), (401, 348), (217, 477), (287, 478), (320, 450), (371, 347), (381, 399), (360, 401)]),
)


def open_rgba(path):
    with Image.open(path) as image:
        return image.convert('RGBA')


def fit_grounded_pose(name):
    source = open_rgba(DRAWINGS / f'{name}.png')
    bounds = source.getchannel('A').point(lambda value: 255 if value > 220 else 0).getbbox()
    source = source.crop(bounds)
    scale = min(370 / source.width, 310 / source.height)
    source = source.resize((round(source.width * scale), round(source.height * scale)), Image.Resampling.LANCZOS)
    source = normalize_keyframe(source, name)
    image = Image.new('RGBA', (512, 512))
    image.alpha_composite(source, ((512 - source.width) // 2, 493 - source.height))
    return image


def load_poses():
    special = {'falling': FALLING, 'idle': IDLE}
    return [open_rgba(BASE / f'frame_{source:02}.png') if isinstance(source, int) else
            open_rgba(special[source]) if source in special else fit_grounded_pose(source) for _, source, _ in POSES]


SAMPLE_POINTS = np.stack(np.meshgrid(np.linspace(0, 1, 65), np.linspace(0, 1, 65)), axis=-1).reshape(-1, 2)
SAMPLE_AFFINE = np.column_stack((np.ones(len(SAMPLE_POINTS)), SAMPLE_POINTS))
MAP_X, MAP_Y = np.meshgrid(np.linspace(0, 64, 512, dtype=np.float32), np.linspace(0, 64, 512, dtype=np.float32))
ROWS, COLS = np.ogrid[:512, :512]


def radial_basis(first, second):
    distances = ((first[:, None] - second[None, :]) ** 2).sum(axis=2)
    return distances * np.log(np.maximum(distances, 1e-10))


def warp_pair(a, b, points_a, points_b, target):
    controls = target / 511.0
    affine = np.column_stack((np.ones(len(controls)), controls))
    system = np.block([[radial_basis(controls, controls) + np.eye(len(controls)) * 0.0015, affine],
                       [affine.T, np.zeros((3, 3))]])
    basis = np.column_stack((radial_basis(SAMPLE_POINTS, controls), SAMPLE_AFFINE))
    maps = []
    for points in (points_a, points_b):
        delta = (points - target) / 511.0
        weights = np.linalg.solve(system, np.concatenate((delta, np.zeros((3, 2)))))
        coarse = np.float32(((SAMPLE_POINTS + basis @ weights) * 511).reshape(65, 65, 2))
        maps.append(cv2.remap(coarse, MAP_X, MAP_Y, cv2.INTER_LINEAR))
    return tuple(cv2.remap(pixels, uv, None, cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT)
                 for pixels, uv in zip((a, b), maps))


def smoothstep(value):
    value = np.clip(value, 0, 1)
    return value * value * (3 - 2 * value)


def render_pair(a, b, points_a, points_b, target, phase, segment):
    if segment < 2:
        # Tucked limbs and the hidden tail have no visible counterpart at contact.
        # Anchor the head and floor instead of pulling a paw or tail through the face.
        last_point = 11 if segment == 0 else 13
        keep = np.r_[np.arange(last_point), np.arange(17, len(target))]
        points_a, points_b, target = (points[keep] for points in (points_a, points_b, target))
        if segment == 0:
            floor_a = np.float32([(202, 425), (298, 445)])
            floor_b = np.float32([(190, 478), (319, 478)])
            points_a = np.vstack((points_a, floor_a))
            points_b = np.vstack((points_b, floor_b))
            target = np.vstack((target, floor_a * (1 - phase) + floor_b * phase))
    first, second = warp_pair(a, b, points_a, points_b, target)
    gray_a, gray_b = _gray(first), _gray(second)
    forward, backward = _fields(gray_a.tobytes(), gray_b.tobytes())
    first = _inverse_warp(first, np.clip(forward, -10, 10), phase)
    second = _inverse_warp(second, np.clip(backward, -10, 10), 1 - phase)

    # Once the features occupy matching positions, hand over their contour
    # detail across a short interval instead of fading whole drawings together.
    threshold = np.linspace(0.42, 0.58, first.shape[1], dtype=np.float32)[None, :, None]
    feather = 0.19 if segment < 2 else 0.26
    weight = smoothstep((phase - threshold) / feather + 0.5)
    if segment == 1:
        # Reveal the tail upwards from behind the body as it uncurls.
        tail_threshold = 0.38 + 0.30 * np.clip((360 - ROWS) / 160, 0, 1)
        tail_weight = smoothstep((phase - tail_threshold) / 0.36 + 0.5)
        behind_body = smoothstep((COLS - target[3, 0] - 13) / 27) * smoothstep((0.22 - first[..., 3]) / 0.22)
        weight = weight + (tail_weight[..., None] - weight) * behind_body[..., None]
    return _unpremultiplied(first * (1 - weight) + second * weight)


def build(destination):
    cv2.setNumThreads(1)
    destination.mkdir(parents=True, exist_ok=True)
    images = load_poses()
    pixels = [_premultiplied(np.asarray(image)) for image in images]
    points = np.asarray([p + BOUNDARY for _, _, p in POSES], dtype=np.float32)
    times = np.asarray([t for t, _, _ in POSES])
    timestamps = np.arange(0, times[-1] + STEP_MS, STEP_MS)
    padded_times = np.r_[times[0] - STEP_MS, times, times[-1] + STEP_MS]
    padded_points = np.concatenate((points[:1], points, points[-1:]))
    track = monotone_track(padded_times, padded_points, timestamps)
    for i, (time, target) in enumerate(zip(timestamps, track), 1):
        segment = min(len(times) - 2, np.searchsorted(times, time, side='right') - 1)
        if time == times[segment]:
            image = images[segment]
        elif time == times[-1]:
            image = images[-1]
        elif POSES[segment][1] == POSES[segment + 1][1]:
            image = images[segment]
        else:
            fraction = float((time - times[segment]) / (times[segment + 1] - times[segment]))
            image = render_pair(pixels[segment], pixels[segment + 1], points[segment], points[segment + 1],
                                target, fraction, segment)
        image.save(destination / f'frame_{i:04}.png', compress_level=3)
    refine_side_contours(destination)
    return len(timestamps)


def landing_frame_durations(frame_count):
    # Keep the recovery timing from the 10%-longer clip.
    before_prone = PRONE_START_MS // STEP_MS
    prone = (PRONE_END_MS - PRONE_START_MS) // STEP_MS + 1
    recovery = frame_count - before_prone - prone
    moving_frames = [STEP_MS] * before_prone + [14] * recovery
    moving_duration = sum(moving_frames)
    clip_duration = round((moving_duration + PRONE_HOLD_MS) * 1.1)
    scale = (clip_duration - PRONE_HOLD_MS) / moving_duration
    timestamps = [0, *(round(time * scale) for time in accumulate(moving_frames))]
    durations = [second - first for first, second in zip(timestamps, timestamps[1:])]
    approach_timestamps = [round(index * APPROACH_DURATION_MS / before_prone) for index in range(before_prone + 1)]
    approach = [second - first for first, second in zip(approach_timestamps, approach_timestamps[1:])]
    hold_per_frame, remainder = divmod(PRONE_HOLD_MS, prone)
    hold = [hold_per_frame + int(index < remainder) for index in range(prone)]
    return approach + hold + durations[before_prone:]


def update_manifest(manifest):
    stage = manifest['land/Single']
    destination = FLUID / stage['path']
    destination.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as staging:
        rendered = Path(staging)
        count = build(rendered)
        for frame in rendered.glob('frame_*.png'):
            frame.replace(destination / frame.name)
        for obsolete in destination.glob('frame_*.png'):
            if int(obsolete.stem.split('_')[-1]) > count:
                obsolete.unlink()
    durations = landing_frame_durations(count)
    stage.update(count=count, frame_ms=STEP_MS, duration_ms=sum(durations), frame_durations=durations)
    return count, stage['duration_ms']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preview-dir', type=Path, help='Render to a separate review folder')
    args = parser.parse_args()
    if args.preview_dir:
        count = build(args.preview_dir)
        duration = sum(landing_frame_durations(count))
    else:
        manifest_path = FLUID / 'manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        count, duration = update_manifest(manifest)
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'Landing recovery: {count} frames, {duration} ms')


if __name__ == '__main__':
    main()
