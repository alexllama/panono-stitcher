"""Small numpy image helpers (bilinear resize/rotate, no external imaging libs)."""
import math
import numpy as np

from .upf import read_jpg_rgb, write_jpg  # re-export


def resize_to(arr, nw, nh):
    h, w = arr.shape[:2]
    if (w, h) == (nw, nh):
        return arr.copy()
    ys = np.linspace(0, h - 1, nh)
    xs = np.linspace(0, w - 1, nw)
    y0 = np.floor(ys).astype(int)
    x0 = np.floor(xs).astype(int)
    y1 = np.minimum(y0 + 1, h - 1)
    x1 = np.minimum(x0 + 1, w - 1)
    if arr.ndim == 2:
        wy = (ys - y0)[:, None]
        wx = (xs - x0)[None, :]
    else:
        wy = (ys - y0)[:, None, None]
        wx = (xs - x0)[None, :, None]
    return ((1 - wy) * ((1 - wx) * arr[y0[:, None], x0[None, :]] + wx * arr[y0[:, None], x1[None, :]]) +
            wy * ((1 - wx) * arr[y1[:, None], x0[None, :]] + wx * arr[y1[:, None], x1[None, :]])).astype(np.float32)


def rotate_float(img, angle_deg):
    """Rotate clockwise in screen coords (y down), expanding canvas to fit."""
    h, w = img.shape[:2]
    ang = math.radians(angle_deg)
    ca, sa = math.cos(ang), math.sin(ang)
    corners = np.array([[-w / 2, -h / 2], [w / 2, -h / 2], [w / 2, h / 2], [-w / 2, h / 2]], dtype=np.float64)
    rx = corners[:, 0] * ca - corners[:, 1] * sa
    ry = corners[:, 0] * sa + corners[:, 1] * ca
    nw = max(1, int(round(rx.max() - rx.min())))
    nh = max(1, int(round(ry.max() - ry.min())))
    ys, xs = np.mgrid[0:nh, 0:nw].astype(np.float32)
    dx = xs - nw / 2.0
    dy = ys - nh / 2.0
    sx = ca * dx + sa * dy + w / 2.0
    sy = -sa * dx + ca * dy + h / 2.0
    x0 = np.floor(sx).astype(np.int32)
    y0 = np.floor(sy).astype(np.int32)
    wx = (sx - x0)[..., None] if img.ndim == 3 else (sx - x0)
    wy = (sy - y0)[..., None] if img.ndim == 3 else (sy - y0)
    valid = (x0 >= 0) & (x0 < w - 1) & (y0 >= 0) & (y0 < h - 1)
    x0c = np.clip(x0, 0, w - 2)
    y0c = np.clip(y0, 0, h - 2)
    px = ((1 - wy) * ((1 - wx) * img[y0c, x0c] + wx * img[y0c, x0c + 1]) +
          wy * ((1 - wx) * img[y0c + 1, x0c] + wx * img[y0c + 1, x0c + 1]))
    return px.astype(np.float32), valid


def to_luma(rgb):
    return (0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]).astype(np.float32) / 255.0
