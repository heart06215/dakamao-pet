# SPDX-License-Identifier: CC-BY-NC-SA-4.0
# Original project contributions; upstream character rights remain separate.
"""Interpolate reviewed whole-body drawings without independent paw relocation."""
from functools import lru_cache
import cv2
import numpy as np
from PIL import Image
from sleep_roll import X,Y,motion

@lru_cache(maxsize=48)
def bounded_motion(first,second):
    a,b,forward,backward=motion(first,second)
    result=[]
    for flow in (forward,backward):
        # Foreground occlusion is an appearance change, not a foot travelling
        # across the torso. Bound local displacement and regularize tiny folds.
        flow=cv2.GaussianBlur(flow,(0,0),.9)
        length=np.maximum(np.linalg.norm(flow,axis=2,keepdims=True),.001)
        result.append(flow*np.minimum(1,40/length))
    return a,b,*result

@lru_cache(maxsize=12)
def landmark_residual(first,second):
    from sleep_roll_landmarks import controls,placed
    from continuous_morph import fields
    a,b,*_=bounded_motion(first,second)
    a,b=placed(a,b,.5,controls(first,second))
    def gray(pixels):
        return cv2.cvtColor(np.uint8(np.clip((pixels[...,:3]+(1-pixels[...,3:4])*.5)*255,0,255)),cv2.COLOR_RGB2GRAY)
    f,r=fields(gray(a).tobytes(),gray(b).tobytes())
    return np.clip(f,-16,16),np.clip(r,-16,16)

def inverse_warp(pixels,flow,amount):
    amount=float(amount)
    u,v=X.copy(),Y.copy()
    for _ in range(4):
        displacement=cv2.remap(flow,u,v,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)
        u=X-displacement[...,0]*amount;v=Y-displacement[...,1]*amount
    return cv2.remap(pixels,u,v,cv2.INTER_LANCZOS4,borderMode=cv2.BORDER_CONSTANT)


@lru_cache(maxsize=48)
def roll_palette(first, second):
    from global_palette import palette_delta, signature
    a, b = (signature(np.frombuffer(data, np.uint8).reshape(512, 512, 4)) for data in (first, second))
    return palette_delta(a, b)


def render(first,second,t,*,landmark_target=None,match_palette=False):
    if t<=1e-7:return first.copy()
    if t>=1-1e-7:return second.copy()
    a,b,forward,backward=bounded_motion(first.tobytes(),second.tobytes())
    if match_palette:
        from global_palette import scale_delta, shift_palette
        from stabilize_sleep_roll import premultiplied
        delta = roll_palette(first.tobytes(), second.tobytes())
        a = premultiplied(shift_palette(np.asarray(first), scale_delta(delta, t)))
        b = premultiplied(shift_palette(np.asarray(second), scale_delta(delta, t - 1)))
    from sleep_roll_landmarks import controls,placed
    control=controls(first.tobytes(),second.tobytes())
    if control is None:
        a,b=inverse_warp(a,forward,t),inverse_warp(b,backward,1-t)
    else:
        a,b=placed(a,b,t,control,landmark_target)
        f,r=landmark_residual(first.tobytes(),second.tobytes())
        a,b=inverse_warp(a,f,t),inverse_warp(b,r,1-t)
    # A broad continuous local handoff avoids showing two whole silhouettes
    # at once while both anatomical surfaces continue to move every frame.
    threshold=.34+.32*(1-X/511)
    transfer=np.clip((t-threshold+.12)/.24,0,1)[...,None]
    transfer=transfer*transfer*(3-2*transfer)
    mixed=a*(1-transfer)+b*transfer
    alpha=np.clip(mixed[...,3:4],0,1)
    rgba=np.concatenate((mixed[...,:3]/np.maximum(alpha,.001),alpha),axis=2)
    return Image.fromarray(np.uint8(np.clip(np.rint(rgba*255),0,255)))


# First sideward roll, keys 01 and 02. The near rear paw moves outwards as
# the far rear paw stays below it. Match their contours separately so neither
# drawing can leave a second paw or tail edge behind in the middle of the turn.
_EARLY_REAR_CORRESPONDENCE = (
    ((263, 386), (262, 386)), ((324, 375), (333, 379)),
    ((416, 380), (424, 380)), ((461, 418), (461, 411)),
    ((260, 484), (260, 472)), ((467, 478), (466, 469)),
    ((281, 451), (357, 428)), ((308, 423), (393, 399)),
    ((336, 421), (407, 401)), ((353, 434), (415, 419)),
    ((336, 455), (390, 438)), ((302, 466), (372, 449)),
    ((282, 470), (326, 461)), ((310, 486), (348, 476)),
    ((331, 481), (364, 470)), ((397, 430), (420, 434)),
    ((334, 496), (378, 498)), ((415, 500), (427, 490)),
)

_SECOND_REAR_CORRESPONDENCE = (
    ((262,386),(269,388)), ((333,379),(345,390)), ((424,380),(431,392)),
    ((461,411),(464,428)), ((260,472),(267,480)), ((466,469),(466,480)),
    ((357,428),(354,443)), ((393,399),(392,417)), ((415,419),(411,434)),
    ((390,438),(391,449)), ((372,449),(372,465)), ((326,461),(336,470)),
    ((348,476),(353,486)), ((364,470),(370,482)), ((420,434),(427,450)),
    ((378,498),(378,500)), ((427,490),(427,498)),
)


def repair_early_rear(frames, keys, positions):
    first = _repair_rear_pair(frames, keys, positions, 1, _EARLY_REAR_CORRESPONDENCE)
    return first + _repair_rear_pair(frames, keys, positions, 2, _SECOND_REAR_CORRESPONDENCE)


def _repair_rear_pair(frames, keys, positions, pair, correspondence):
    from continuous_morph import fields
    from sleep_roll_landmarks import triangulate, warp
    from stabilize_sleep_roll import premultiplied, rgba

    first, second = map(premultiplied, keys[pair:pair + 2])
    pa, pb = np.float32(correspondence).transpose(1, 0, 2)
    corners = np.float32([(0, 0), (511, 0), (511, 511), (0, 511)])
    pa, pb = (np.concatenate((p, corners)) for p in (pa, pb))
    triangles = triangulate(pa, pb)
    midpoint = (pa + pb) / 2

    def gray(pixels):
        composite = (pixels[..., :3] + (1 - pixels[..., 3:4]) * 0.5) * 255
        return cv2.cvtColor(np.uint8(np.clip(composite, 0, 255)), cv2.COLOR_RGB2GRAY).tobytes()

    middle_a = warp(first, pa, midpoint, triangles)
    middle_b = warp(second, pb, midpoint, triangles)
    forward, backward = fields(gray(middle_a), gray(middle_b))
    forward, backward = (np.clip(flow, -9, 9) for flow in (forward, backward))

    def smoothstep(value):
        return value * value * (3 - 2 * value)

    updated = []
    for i, pos in enumerate(positions):
        t = float(pos) - pair
        if not 0 < t < 1:
            continue
        target = pa * (1 - t) + pb * t
        # Transfer the matched rear surface together. Feather into the
        # existing belly above it and leave the face and forepaws untouched.
        blend = smoothstep(min(1.0, max(0.0, (t - 0.46) / 0.16)))
        a = warp(first, pa, target, triangles)
        b = warp(second, pb, target, triangles)
        if 0 < blend < 1:
            align = 4 * blend * (1 - blend)
            a = inverse_warp(a, forward, t * align)
            b = inverse_warp(b, backward, (1 - t) * align)
        corrected = a * (1 - blend) + b * blend
        left = 248 + 6 * t
        top = 409 - 22 * t
        region = np.clip(np.minimum((X - left) / 24, (Y - top) / 20), 0, 1)
        fade = min(t / 0.14, (1 - t) / 0.14, 1)
        region = (smoothstep(region) * smoothstep(fade))[..., None]
        base = premultiplied(frames[i])
        result = np.asarray(rgba(base * (1 - region) + corrected * region)).copy()
        # Keep untouched pixels bit-identical, including transparent RGB.
        outside = region[..., 0] == 0
        result[outside] = np.asarray(frames[i])[outside]
        frames[i] = Image.fromarray(result)
        updated.append(i + 1)
    return updated
