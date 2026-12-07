# SPDX-License-Identifier: CC-BY-NC-SA-4.0
"""Register the side fur and haunch, and tuck the tail behind the torso."""

import cv2
import numpy as np
from PIL import Image

from seamless import _fields, _gray, _inverse_warp, _premultiplied, _unpremultiplied
from sleep_roll_landmarks import triangulate, warp


X, Y = np.meshgrid(np.arange(512, dtype=np.float32), np.arange(512, dtype=np.float32))
CORNERS = [(0, 0), (511, 0), (511, 511), (0, 511), (256, 0), (511, 256), (256, 511), (0, 256)]

# Tail crown, curl, outer edge and base; back, haunch and grounded hind paw;
# three successive near-side tufts and the lower edge of the near-side fringe.
REAR_POINTS = {
    35: [(352, 208), (335, 296), (429, 297), (389, 360), (401, 380), (420, 416), (417, 440),
         (365, 403), (389, 419), (383, 445), (359, 474)],
    45: [(370, 238), (353, 325), (437, 322), (402, 393), (409, 399), (420, 429), (414, 459),
         (343, 387), (371, 409), (370, 436), (349, 466)],
    55: [(370, 273), (353, 353), (444, 355), (401, 416), (390, 410), (410, 441), (389, 468),
         (323, 362), (341, 389), (339, 418), (331, 452)],
    95: [(386, 324), (364, 405), (443, 395), (395, 465), (334, 386), (371, 435), (364, 471),
         (313, 331), (316, 364), (323, 391), (310, 436)],
    111: [(385, 317), (360, 387), (439, 400), (399, 466), (351, 377), (374, 432), (344, 466),
          (338, 329), (366, 348), (351, 380), (336, 423)],
}

# The line follows the inner edge of the fur tips in the seated drawing.
# Keep overlapping paint under that line so the retreating rear stays covered.
TUCK_ROWS = (303, 323, 344, 363, 381, 401, 420, 440, 457, 475, 488, 504)
TUCK_EDGE = (355, 360, 370, 364, 369, 378, 371, 359, 356, 346, 325, 320)
FOREGROUND_A = [(166, 259), (249, 285), (294, 282), (329, 317), (365, 342),
                (366, 367), (373, 398), (365, 425), (352, 453), (310, 481), (266, 479)]
FOREGROUND_B = [(188, 280), (289, 303), (330, 298), (362, 327), (401, 345),
                (375, 365), (391, 398), (374, 428), (335, 453), (304, 481), (266, 481)]


def smoothstep(value, lo, hi):
    amount = np.clip((value - lo) / (hi - lo), 0, 1)
    return amount * amount * (3 - 2 * amount)


def distance(alpha):
    mask = np.uint8(alpha > 0.5)
    inside = cv2.distanceTransform(mask, cv2.DIST_L2, cv2.DIST_MASK_5)
    outside = cv2.distanceTransform(1 - mask, cv2.DIST_L2, cv2.DIST_MASK_5)
    signed = np.where(mask, inside - 0.5, 0.5 - outside)
    return cv2.GaussianBlur(signed, (0, 0), 0.65)


def sample(pixels, x, y):
    return cv2.remap(pixels, x.astype(np.float32), y.astype(np.float32), cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_CONSTANT)


def contour_color(pixels, field, target):
    dx = cv2.Sobel(field, cv2.CV_32F, 1, 0, ksize=3, scale=0.125)
    dy = cv2.Sobel(field, cv2.CV_32F, 0, 1, ksize=3, scale=0.125)
    depth = 1 - smoothstep(np.abs(target), 1, 14)
    length = np.maximum(np.hypot(dx, dy), 0.45)
    correction = np.clip(target - field, -13, 13) * depth
    u = X + dx * correction / length
    v = Y + dy * correction / length
    moved = sample(pixels, u, v)
    # At a thin fur tip, a normal can reach a neighbouring gap. Use a
    # nearby sample inside that same drawing before comparing pigments.
    if np.any((moved[..., 3] < 0.22) & (target > -1)):
        fill = sample(pixels, u + dx * 6 / length, v + dy * 6 / length)
        use_fill = (moved[..., 3] < 0.22) & (target > -1) & (fill[..., 3] > moved[..., 3])
        moved[use_fill] = fill[use_fill]
    return moved[..., :3] / np.maximum(moved[..., 3:4], 0.08), moved[..., 3]


def registered_contour(a, b, phase):
    # Shape moves for the whole pose interval; texture changes on that moving
    # surface. Both drawings share one edge, including during the handoff.
    da, db = distance(a[..., 3]), distance(b[..., 3])
    shape = da * (1 - phase) + db * phase
    color_a, visible_a = contour_color(a, da, shape)
    color_b, visible_b = contour_color(b, db, shape)
    weight = smoothstep(phase + 0.12 * (Y / 511 - X / 511), 0.27, 0.74)
    wa = (1.04 - weight) * visible_a
    wb = (0.04 + weight) * visible_b
    color = (color_a * wa[..., None] + color_b * wb[..., None]) / np.maximum((wa + wb)[..., None], 0.025)
    alpha = smoothstep(shape, -0.82, 0.92) * smoothstep(np.maximum(visible_a, visible_b), 0.025, 0.15)
    return np.dstack((np.clip(color, 0, 1) * alpha[..., None], alpha))


def load_surface(directory, number):
    with Image.open(directory / f'frame_{number:04}.png') as frame:
        pixels = np.asarray(frame.convert('RGBA'))
    return _premultiplied(pixels), pixels


def paint(directory, number, plate, region, *, preserve_blue=True):
    original, rgb = load_surface(directory, number)
    if preserve_blue:
        red, green, blue, alpha = np.moveaxis(rgb.astype(np.int16), 2, 0)
        blue_detail = np.uint8((blue - red > 42) & (blue - green > 22) & (blue > 152) & (alpha > 140))
        keep = cv2.GaussianBlur(cv2.dilate(blue_detail, np.ones((9, 9), np.uint8)).astype(np.float32), (0, 0), 1.2)
        region = region * (1 - keep)
    result = np.asarray(_unpremultiplied(original + (plate - original) * region[..., None])).copy()
    result[region == 0] = rgb[region == 0]
    Image.fromarray(result).save(directory / f'frame_{number:04}.png', compress_level=3)


def match_inner_fur(a, b, phase):
    # Refine small differences in the line work after the shape has been posed.
    # The exterior contour is registered independently by the distance fields.
    a_flow, b_flow = _fields(_gray(a).tobytes(), _gray(b).tobytes())
    interior = smoothstep(np.minimum(a[..., 3], b[..., 3]), 0.62, 0.91)[..., None]
    return (_inverse_warp(a, np.clip(a_flow, -7, 7) * interior, phase),
            _inverse_warp(b, np.clip(b_flow, -7, 7) * interior, 1 - phase))


def local_pair(directory, first, last, beginning, ending, cut_start, cut_end, top):
    a, _ = load_surface(directory, first)
    b, _ = load_surface(directory, last)
    pa = np.float32(beginning + CORNERS)
    pb = np.float32(ending + CORNERS)
    triangles = triangulate(pa, pb)
    for number in range(first + 1, last):
        t = (number - first) / (last - first)
        target = (1 - t) * pa + t * pb
        posed_a, posed_b = match_inner_fur(warp(a, pa, target, triangles), warp(b, pb, target, triangles), t)
        plate = registered_contour(posed_a, posed_b, t)
        cut = (1 - t) * cut_start + t * cut_end
        region = smoothstep(X, cut - 15, cut + 21) * smoothstep(Y, top - 12, top + 13)
        region *= smoothstep(t, 0, 0.18) * (1 - smoothstep(t, 0.82, 1))
        paint(directory, number, plate, region)


def tuck(directory, first, last):
    original, _ = load_surface(directory, first)
    standing, _ = load_surface(directory, last)
    seam = np.interp(Y, TUCK_ROWS, TUCK_EDGE)
    rear_cover = smoothstep(X - seam, -12, -4) * smoothstep(Y, 298, 318)
    rear = original * rear_cover[..., None]
    a = np.float32(FOREGROUND_A + CORNERS)
    b = np.float32(FOREGROUND_B + CORNERS)
    triangles = triangulate(a, b)

    for number in range(first + 1, last):
        t = (number - first) / (last - first)
        turn = smoothstep(t, 0, 1)
        target = (1 - turn) * a + turn * b
        # Use a single fur drawing throughout the turn so a fringe cannot split
        # into two semi-transparent outlines when the hip crosses behind it.
        facing = warp(standing, b, target, triangles)
        # The hip and tail move behind the near-side fur as one surface. Keep
        # the curl opaque while visible and only clear its last hidden fringe.
        slide = smoothstep(t, 0.08, 0.97)
        swayed = sample(rear, 355 + (X - 355 + 104 * slide) / (1 - 0.19 * slide),
                        441 + (Y - 441 + 16 * slide) / (1 - 0.15 * slide))
        swayed *= 1 - smoothstep(t, 0.83, 0.99)
        plate = facing + swayed * (1 - facing[..., 3:4])
        chest = smoothstep(Y, 343, 406)
        region = smoothstep(X + 25 * chest, 281, 319) * smoothstep(Y, 306, 319)
        region *= smoothstep(t, 0, 0.23) * (1 - smoothstep(t, 0.86, 1))
        paint(directory, number, plate, region, preserve_blue=False)


def clear_detached_fringe(directory):
    # Clean faint copies left outside the moving silhouette. A few source
    # pixels of antialiasing and the real fur tips remain attached to the ink.
    for first, last, left, top in [(35, 55, 277, 201), (95, 111, 273, 306), (125, 148, 276, 303)]:
        region = smoothstep(X, left, left + 25) * smoothstep(Y, top, top + 15)
        for number in range(first + 1, last):
            _, pixels = load_surface(directory, number)
            alpha = pixels[..., 3].astype(np.float32)
            outside = cv2.distanceTransform(np.uint8(alpha < 151), cv2.DIST_L2, cv2.DIST_MASK_5)
            fringe = region * smoothstep(outside, 2.1, 5.1) * (1 - smoothstep(alpha, 100, 151))
            result = np.rint(alpha * (1 - fringe)).astype(np.uint8)
            if np.any(result != pixels[..., 3]):
                pixels = pixels.copy()
                pixels[..., 3] = result
                Image.fromarray(pixels).save(directory / f'frame_{number:04}.png', compress_level=3)


def refine_side_contours(directory):
    local_pair(directory, 35, 45, REAR_POINTS[35], REAR_POINTS[45], 337, 310, 235)
    local_pair(directory, 45, 55, REAR_POINTS[45], REAR_POINTS[55], 310, 285, 240)
    local_pair(directory, 95, 111, REAR_POINTS[95], REAR_POINTS[111], 274, 309, 316)
    tuck(directory, 125, 148)
    clear_detached_fringe(directory)
