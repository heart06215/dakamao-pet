# SPDX-License-Identifier: CC-BY-NC-SA-4.0
# Original project contributions; upstream character rights remain separate.
"""Draw the rollover's local transitions with one registered contour."""
import cv2
import numpy as np
from PIL import Image
from sleep_roll_landmarks import monotone_track


def smoothstep(value, lower=0, upper=1):
    t = np.clip((value - lower) / (upper - lower), 0, 1)
    return t * t * (3 - 2 * t)


def premultiply(pixels):
    pixels = np.asarray(pixels, dtype=np.float32) / 255
    pixels[..., :3] *= pixels[..., 3:4]
    return pixels


def image_from_premultiplied(pixels):
    pixels = pixels.copy()
    pixels[..., :3] /= np.maximum(pixels[..., 3:4], 1e-6)
    return Image.fromarray(np.uint8(np.rint(np.clip(pixels, 0, 1) * 255)))


def overlay(frame, box, pixels, mask):
    left, top, right, bottom = box
    old = premultiply(frame.crop(box))
    blend = old + (pixels - old) * mask[..., None]
    patch = image_from_premultiplied(blend)
    result = frame.copy()
    result.paste(patch, (left, top))
    return result


def grid(box):
    left, top, right, bottom = box
    y, x = np.mgrid[top:bottom, left:right].astype(np.float32)
    return x, y


def sample(pixels, x, y):
    return cv2.remap(pixels, np.float32(x), np.float32(y), cv2.INTER_LINEAR)


def redraw_paw_edge(frames):
    """Match the same visible paw arc before transferring the incoming drawing."""
    first, last = 199, 209
    box = (327, 368, 410, 424)
    x, y = grid(box)
    rows = (376, 385, 394, 403, 412)
    first_edge = np.interp(y, rows, (376, 368, 364, 363, 366))
    last_edge = np.interp(y, rows, (363, 354, 352, 352, 355))
    a = premultiply(frames[first - 1])
    b = premultiply(frames[last - 1])
    for number in range(first + 1, last):
        t = (number - first) / (last - first)
        edge = first_edge * (1 - t) + last_edge * t
        registered_a = sample(a, x + first_edge - edge, y)
        registered_b = sample(b, x + last_edge - edge, y)
        pigment = registered_a * (1 - t) + registered_b * t
        distance = x - edge
        mask = (
            smoothstep(distance, -27, -14) * (1 - smoothstep(distance, 7, 13))
            * smoothstep(y, 368, 376) * (1 - smoothstep(y, 412, 423))
        )
        frames[number - 1] = overlay(frames[number - 1], box, pigment, mask)


def redraw_first_paw_lift(frames):
    first, last = 129, 143
    box = (341, 379, 433, 466)
    x, y = grid(box)
    paw = premultiply(frames[last - 1])
    start, end = np.array((371, 452)), np.array((378, 418))
    bottom = 456 + 5 * smoothstep(x, 352, 367)
    region = (smoothstep(x, 341, 356) * (1 - smoothstep(x, 417, 433))
              * smoothstep(y, 379, 394) * (1 - smoothstep(y, bottom, 466)))
    for number in range(first + 1, last):
        t = (number - first) / (last - first)
        travel = smoothstep(t)
        target = start + (end - start) * travel
        dx, dy = end - target
        ax = 1 - smoothstep(np.abs(x - target[0]), 22, 42)
        ay = 1 - smoothstep(np.abs(y - target[1] + 8), 23, 56)
        influence = ax * ay
        plate = sample(paw, x + dx * influence, y + dy * influence)
        blend = smoothstep(t, 0, .27) * (1 - smoothstep(t, .86, 1))
        frames[number - 1] = overlay(frames[number - 1], box, plate, region * blend)


def ear_center(frame):
    pixels = np.asarray(frame)[284:416, :81].astype(np.int16)
    r, g, b, alpha = np.moveaxis(pixels, 2, 0)
    pink = (r - g > 28) & (r - b > 20) & (r > 150) & (alpha > 245)
    count, _, stats, centers = cv2.connectedComponentsWithStats(pink.astype(np.uint8))
    if count < 2:
        raise ValueError("No visible ear found in the rollover ear interval")
    return centers[1 + np.argmax(stats[1:, cv2.CC_STAT_AREA])] + (0, 284)


def stabilize_ear(frames):
    first, last = 338, 367
    box = (0, 273, 117, 428)
    x, y = grid(box)
    track = np.array([ear_center(frames[number - 1]) for number in range(first, last + 1)])
    target = cv2.GaussianBlur(track[None, ...], (0, 1), 3.4)[0]
    for i, (cx, cy) in enumerate(track):
        weight = float(smoothstep(i, 0, 6) * (1 - smoothstep(i, 23, 29)))
        dx, dy = (target[i] - track[i]) * weight
        # The visible ear translates as one drawing. The correction drops to
        # zero over the attachment before it reaches the forehead or cheek.
        mask = (
            (1 - smoothstep(x, 73, 115))
            * smoothstep(y, cy - 56, cy - 33)
            * (1 - smoothstep(y, cy + 33, cy + 59))
        )
        index = first + i - 1
        if weight:
            pixels = sample(premultiply(frames[index]), x - mask * dx, y - mask * dy)
            frames[index] = overlay(frames[index], box, pixels, np.ones_like(mask))


def upper_edge(pixels):
    """Subpixel top edge where the connected head silhouette is visible."""
    alpha = pixels[..., 3]
    y = np.argmax(alpha > .5, axis=0)
    x = np.arange(len(y))
    low = alpha[np.maximum(y - 1, 0), x]
    high = alpha[y, x]
    edge = y - 1 + (.5 - low) / np.maximum(high - low, .01)
    return cv2.GaussianBlur(edge[None, :], (0, 1), .65)[0]


def redraw_top_ornament(frames):
    first, last = 333, 356
    box = (130, 196, 289, 333)
    x, y = grid(box)
    a, b = (premultiply(frames[n - 1]) for n in (first, last))
    edge_a, edge_b = upper_edge(a), upper_edge(b)
    from_columns = np.array((130, 147, 164, 181, 197, 211, 239, 254, 272, 289))
    to_columns = np.array((130, 147, 168, 188, 201, 224, 255, 273, 279, 289))
    columns = np.arange(512)
    lateral = smoothstep(x, 130, 144) * (1 - smoothstep(x, 272, 289))
    for number in range(first + 1, last):
        t = (number - first) / (last - first)
        target_columns = from_columns * (1 - t) + to_columns * t
        ax = np.interp(x, target_columns, from_columns)
        bx = np.interp(x, target_columns, to_columns)
        a_y = np.interp(ax, columns, edge_a)
        b_y = np.interp(bx, columns, edge_b)
        target_y = a_y * (1 - t) + b_y * t
        depth = y - target_y
        # Both samples meet at the same alpha contour before pigments transfer.
        # Reduce the correction deeper inside the head to preserve nearby features.
        weight = 1 - smoothstep(depth, 13, 49)
        a_map = sample(a, x + (ax - x) * weight, y + (a_y - target_y) * weight)
        b_map = sample(b, x + (bx - x) * weight, y + (b_y - target_y) * weight)
        # Paint the visible surface progressively from the ribbon attachment.
        # A local transfer keeps one drawing in charge of each sharp detail.
        fold = .47 + (x - 200) * .0015 + np.clip(depth, 0, 45) * .004
        transfer = smoothstep(t - fold, -.07, .07)[..., None]
        rgb_a = a_map[..., :3] / np.maximum(a_map[..., 3:4], .08)
        rgb_b = b_map[..., :3] / np.maximum(b_map[..., 3:4], .08)
        transfer *= b_map[..., 3:4] > .08
        transfer = np.where(a_map[..., 3:4] < .08, 1, transfer)
        pigment = rgb_a + (rgb_b - rgb_a) * transfer
        alpha = smoothstep(depth, -1, .8)[..., None]
        plate = np.concatenate((pigment * alpha, alpha), axis=2)
        envelope = smoothstep(t, 0, .22) * (1 - smoothstep(t, .79, 1))
        mask = lateral * (1 - smoothstep(depth, 27, 47)) * envelope
        original = np.asarray(frames[number - 1].crop(box)).astype(np.int16)
        r, g, b_channel = np.moveaxis(original[..., :3], 2, 0)
        gold = (r - g > 13) & (g - b_channel > 27) & (x < 169) & (original[..., 3] > 90)
        p_r, p_g, p_b = np.moveaxis(pigment, 2, 0)
        imported_gold = (p_r - p_g > .04) & (p_g - p_b > .095) & (x < 169)
        # The horn is a separate foreground surface and may enter the left
        # edge of either reference. Protect its original ink at that edge.
        horn = cv2.dilate((gold | imported_gold).astype(np.float32), np.ones((9, 9), np.uint8))
        mask *= 1 - cv2.GaussianBlur(horn, (0, 0), .9)
        result = overlay(frames[number - 1], box, plate, mask)
        patch = np.asarray(result.crop(box)).copy()
        # Keep the antialias fringe connected to the ink. The distant low-
        # alpha copy of the previous silhouette is left by the old dissolve.
        distance = cv2.distanceTransform(np.uint8(patch[..., 3] < 136), cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
        fringe = (x > 131) & (x < 277) & (y < 286)
        patch[..., 3] = np.rint(patch[..., 3] * (1 - fringe * smoothstep(distance, 1.1, 2.7))).astype(np.uint8)
        result.paste(Image.fromarray(patch), box[:2])
        frames[number - 1] = result


def coverage(points):
    """Feather around the outside of a drawn surface, keeping its ink intact."""
    polygon = np.zeros((512, 512), dtype=np.uint8)
    cv2.fillPoly(polygon, [np.asarray(points, dtype=np.int32)], 1)
    return cv2.GaussianBlur(polygon.astype(np.float32), (0, 0), 3)


def redraw_rear_extension(frames):
    first, last = 427, 463
    box = (239, 300, 448, 453)
    x, y = grid(box)
    a, b = (premultiply(frames[n - 1]) for n in (434, 455))
    a_paw = coverage(((349, 354), (351, 329), (361, 318), (385, 312), (405, 317),
                      (419, 333), (429, 363), (427, 385), (420, 403),
                      (406, 418), (380, 410), (365, 389), (353, 373)))
    b_paw = coverage(((255, 384), (255, 370), (263, 354), (278, 345), (301, 344),
                      (315, 352), (331, 377), (343, 406), (343, 433),
                      (324, 435), (296, 428), (279, 413), (263, 401)))
    start_center = np.array((395, 349))
    end_center = np.array((297, 381))
    left, top, right, bottom = box
    fade = (smoothstep(x, left, left + 15) * (1 - smoothstep(x, right - 17, right))
            * smoothstep(y, top, top + 12) * (1 - smoothstep(y, bottom - 21, bottom)))
    region_a, region_b = (surface[top:bottom, left:right] for surface in (a_paw, b_paw))
    body_a, body_b = (surface[top:bottom, left:right] for surface in (a, b))
    for number in range(first + 1, last):
        t = (number - first) / (last - first)
        # Each reference provides clean torso underneath the other paw.
        confidence_a = (1 - region_a) * (1 - t)
        confidence_b = (1 - region_b) * t
        blend = confidence_b / np.maximum(confidence_a + confidence_b, 1e-5)
        body = body_a + (body_b - body_a) * blend[..., None]
        # One painted paw travels on a slow-in/slow-out path while occluding
        # the torso. It retains its own shape throughout the move.
        progress = .5 - .5 * np.cos(np.pi * t)
        center = start_center + (end_center - start_center) * progress
        dx, dy = end_center - center
        paw_mask = sample(b_paw, x + dx, y + dy)[..., None]
        paw = sample(b, x + dx, y + dy)
        plate = body * (1 - paw_mask) + paw * paw_mask
        envelope = smoothstep(t, 0, .24) * (1 - smoothstep(t, .89, 1))
        frames[number - 1] = overlay(frames[number - 1], box, plate, fade * envelope)


def blue_ink(pixels):
    r, g, b, alpha = np.moveaxis(pixels.astype(np.int16), 2, 0)
    return (b - r > 29) & (b - g > 21) & (b > 145) & (alpha > 170)


def redraw_blue_star(frames):
    box = (227, 290, 286, 354)
    x, y = grid(box)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    reference = np.asarray(frames[250].crop(box))
    blue = blue_ink(reference)
    ys, xs = np.where(blue)
    if not len(xs):
        raise ValueError("The rollover reference frame is missing the blue star")
    origin_x, origin_y = xs.mean() + box[0], ys.mean() + box[1]

    # The center of the star is translucent over the fur. Keep only its ink.
    sprite = np.zeros((512, 512, 4), dtype=np.float32)
    r, g, b = np.moveaxis(reference[..., :3].astype(np.float32) / 255, 2, 0)
    alpha = smoothstep(b - np.maximum(r, g), .055, .23) * (reference[..., 3] / 255)
    sprite[box[1]:box[3], box[0]:box[2]] = np.dstack((r * alpha, g * alpha, b * alpha, alpha))
    times = (246, 251, 262, 269)
    centers = ((257, 331.1), (257.7, 330), (259.6, 311.1), (256.1, 315.8))
    samples = np.arange(times[0] + 1, times[-1])
    path = monotone_track(times, centers, samples)
    for number, point in zip(samples, path):
        original = np.asarray(frames[number - 1].crop(box)).copy()
        removal = cv2.dilate(blue_ink(original).astype(np.uint8), kernel)
        original[..., :3] = cv2.inpaint(np.ascontiguousarray(original[..., :3]), removal, 3, cv2.INPAINT_TELEA)
        backdrop = premultiply(original)
        star = sample(sprite, x + origin_x - point[0], y + origin_y - point[1])
        star *= backdrop[..., 3:4]
        corrected = backdrop * (1 - star[..., 3:4]) + star
        blend = smoothstep(number, 246, 250) * (1 - smoothstep(number, 264, 269))
        frames[number - 1] = overlay(frames[number - 1], box, corrected, np.full(x.shape, blend))


def redraw_roll_contours(frames):
    if len(frames) != 551 or any(frame.size != (512, 512) for frame in frames):
        raise ValueError("The rollover contour corrections require the 551-frame 512px sequence")
    redraw_first_paw_lift(frames)
    redraw_paw_edge(frames)
    redraw_blue_star(frames)
    redraw_top_ornament(frames)
    stabilize_ear(frames)
    redraw_rear_extension(frames)
