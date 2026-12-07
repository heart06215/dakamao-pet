# SPDX-License-Identifier: CC-BY-NC-SA-4.0
# Project-owned code only; upstream drawing rights remain separate.
"""Subpixel registration and motion-compensated filtering of final PNG frames."""
import hashlib
from pathlib import Path
import cv2
import numpy as np
from PIL import Image

X,Y=np.meshgrid(np.arange(512,dtype=np.float32),np.arange(512,dtype=np.float32))

def premultiplied(image):
    p=np.asarray(image).astype(np.float32)/255
    p[...,:3]*=p[...,3:4]
    return p

def rgba(p):
    alpha=np.clip(p[...,3:4],0,1)
    pixels=np.concatenate((p[...,:3]/np.maximum(alpha,.001),alpha),axis=2)
    return Image.fromarray(np.uint8(np.clip(np.rint(pixels*255),0,255)))

def anchor(image):
    alpha=np.asarray(image)[...,3].astype(float)/255
    # Ignore moving feet and tail tips when measuring overall placement.
    weight=alpha.copy();weight[(X<180)|(X>390)|(Y<340)|(Y>490)]=0
    return [float((weight*X).sum()/weight.sum()),float((weight*Y).sum()/weight.sum())]

def shake(points):
    return float(np.sqrt(np.mean(np.diff(points,n=2,axis=0)**2)))


def roll_centers(pixels):
    silhouette = cv2.moments((pixels[..., 3] > 128).astype(np.uint8), binaryImage=True)
    body = (silhouette["m10"] / silhouette["m00"], silhouette["m01"] / silhouette["m00"])
    crop = pixels[200:430, :225].astype(np.int16)
    r, g, b, alpha = np.moveaxis(crop, 2, 0)
    gold = (r > 125) & (r - g > 9) & (r - g < 96) & (g - b > 27) & (alpha > 190)
    count, _, stats, centers = cv2.connectedComponentsWithStats(gold.astype(np.uint8))
    horn = centers[1 + np.argmax(stats[1:, cv2.CC_STAT_AREA])] if count > 1 else (np.nan, np.nan)
    return body, horn


def stabilize_roll_acceleration(frames, cadence, *, limit_curvature=False):
    """Smooth screen placement over time. The torso and head retain their painted shapes."""
    time = np.arange(len(frames)) * cadence
    fade = np.clip(np.minimum(time, time[-1] - time) / 170, 0, 1)
    fade *= fade * (3 - 2 * fade)
    head = np.clip(np.minimum((271 - X) / 41, (472 - Y) / 42), 0, 1)
    head *= head * (3 - 2 * head)
    points = np.asarray([roll_centers(np.asarray(frame)) for frame in frames], dtype=np.float32)
    for track in points.transpose(1, 0, 2):
        valid = np.isfinite(track[:, 0])
        if valid.sum() < 3:
            return
        for column in range(2):
            track[:, column] = np.interp(time, time[valid], track[valid, column])
    smooth = cv2.GaussianBlur(points.reshape(1, len(frames), 4), (0, 1), sigmaX=65 / cadence).reshape(points.shape)
    targets = (points + np.clip(smooth - points, -7, 7) * fade[:, None, None]).astype(np.float32)
    if limit_curvature:
        targets = points.copy()
        for track, limit in zip(targets.transpose(1, 0, 2), (.40, .72)):
            # Project only sharp bends onto a bounded-acceleration path. Keep
            # endpoint landmarks fixed and distribute the correction locally.
            for _ in range(80):
                changed = False
                for i in range(1, len(track) - 1):
                    bend = track[i - 1] - 2 * track[i] + track[i + 1]
                    magnitude = float(np.hypot(*bend))
                    if magnitude <= limit:
                        continue
                    weights = np.float32((i > 1, -2, i < len(track) - 2))
                    step = bend * ((1 - limit / magnitude) / float(weights @ weights))
                    track[i-1:i+2] -= weights[:, None] * step
                    changed = True
                if not changed:
                    break

    for i in range(1, len(frames) - 1):
        correction = targets[i] - points[i]
        if np.max(np.abs(correction)) < .02:
            continue
        rgba_source = np.asarray(frames[i])
        foreground = rgba_source[..., 3] > 128
        head_share = float(head[foreground].mean())
        source = premultiplied(frames[i])
        for _ in range(3):
            # Moving the head also moves the body centroid. Counter that share
            # in the torso while keeping the head's absolute path independent.
            dx, dy = (correction[0] - correction[1] * head_share) / max(.35, 1 - head_share)
            hx, hy = np.clip(correction[1], -7, 7)
            dx, dy = np.clip((dx, dy), -7, 7).astype(np.float32)
            moved = cv2.remap(source, X - (dx + (hx - dx) * head), Y - (dy + (hy - dy) * head),
                              cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_CONSTANT)
            frames[i] = rgba(moved)
            residual = targets[i] - np.asarray(roll_centers(np.asarray(frames[i])), dtype=np.float32)
            if not np.isfinite(residual).all() or np.max(np.abs(residual)) < .12:
                break
            correction = np.clip(correction + residual, -7, 7)


def stabilize_head_turn(frames, cadence):
    """Steady the head's screen-space motion during the turn and settle."""
    start, end = 1200 // cadence, min(len(frames) - 2, 3600 // cadence)
    if len(frames) <= start + 10:
        return 0.0

    centers = []
    for image in frames[start:end + 1]:
        crop = np.asarray(image)[200:420, :225].astype(np.int16)
        r, g, b, alpha = np.moveaxis(crop, 2, 0)
        gold = (r > 125) & (r - g > 9) & (r - g < 96) & (g - b > 27) & (alpha > 190)
        y, x = np.nonzero(gold)
        centers.append([x.mean(), y.mean()] if x.size > 25 else [np.nan, np.nan])

    centers = np.asarray(centers, dtype=np.float32)
    valid = np.isfinite(centers[:, 0])
    if valid.sum() < 16:
        return 0.0
    if not valid.all():
        idx = np.arange(len(centers))
        for col in (0, 1):
            centers[:, col] = np.interp(idx, idx[valid], centers[valid, col])
    time = np.arange(len(centers)) * cadence
    target = cv2.GaussianBlur(centers[None, ...], (0, 1), sigmaX=80 / cadence)[0]
    fade = np.clip(np.minimum(time, time[-1] - time) / 160, 0, 1)
    shift = np.clip(target - centers, -4.5, 4.5) * (fade * fade * (3 - 2 * fade))[:, None]
    region = np.clip(np.minimum((247 - X) / 40, (450 - Y) / 44), 0, 1)
    region = region * region * (3 - 2 * region)
    outside = region == 0
    for i, (dx, dy) in enumerate(shift, start):
        if abs(dx) + abs(dy) <= .02:
            continue
        dx, dy = float(dx), float(dy)
        original = frames[i]
        translated = cv2.remap(premultiplied(original), X - dx * region, Y - dy * region,
                               cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_CONSTANT)
        result = np.asarray(rgba(translated)).copy()
        result[outside] = np.asarray(original)[outside]
        frames[i] = Image.fromarray(result)
    return round(float(np.abs(shift).max()), 3)

def register_body_anchors(frames, sigma=7.5):
    """Smooth sub-pixel whole-body placement without re-filtering textures."""
    first, last = frames[0], frames[-1]
    anchors = np.asarray([anchor(im) for im in frames], dtype=np.float32)
    smooth = cv2.GaussianBlur(anchors.reshape(1, -1, 2), (0, 0), sigmaX=sigma, sigmaY=0).reshape(-1, 2)
    correction = np.clip(smooth - anchors, -4.5, 4.5)
    for i in range(1, len(frames) - 1):
        fade = min(1, i / 16, (len(frames) - 1 - i) / 16)
        dx, dy = map(float, correction[i] * fade)
        if abs(dx) + abs(dy) > .005:
            frames[i] = rgba(cv2.remap(premultiplied(frames[i]), X - dx, Y - dy, cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_CONSTANT))
    frames[0] = first
    frames[-1] = last
    return anchors, correction


def stabilize(frames):
    first,last=frames[0],frames[-1]
    anchors, correction = register_body_anchors(frames, sigma=7.5)
    # Neighbours are registered to the current frame before filtering, so
    # this removes line flicker without leaving a trailing double silhouette.
    def gray(p):
        return cv2.cvtColor(np.uint8(np.clip((p[...,:3]+(1-p[...,3:4])*.5)*255,0,255)),cv2.COLOR_RGB2GRAY)
    previous=premultiplied(first)
    for i in range(1,len(frames)-1):
        current=premultiplied(frames[i]);following=premultiplied(frames[i+1])
        cg=gray(current);filtered=current*.6
        for neighbour in (previous,following):
            flow=cv2.calcOpticalFlowFarneback(cg,gray(neighbour),None,.5,2,13,3,5,1.1,0)
            flow=np.clip(flow,-3,3)
            registered=cv2.remap(neighbour,X+flow[...,0],Y+flow[...,1],cv2.INTER_LANCZOS4,borderMode=cv2.BORDER_CONSTANT)
            filtered+=registered*.2
        frames[i]=rgba(filtered);previous=current
    frames[0]=first;frames[-1]=last
    after=np.asarray([anchor(im) for im in frames])
    return {'frame_count':len(frames),'unique_pixel_frames':len({hashlib.sha256(im.tobytes()).digest() for im in frames}),
            'anchor_acceleration_rms_before':shake(anchors),'anchor_acceleration_rms_after':shake(after),
            'max_registration_pixels':float(np.max(np.abs(correction))),
            'exact_sleep_endpoints_preserved':True,'temporal_filter':'3-frame motion compensated'}
