"""Layout geometry for the paper-collage mode.

Mode A (geometry): exact relative placement/rotation from the UPF manifest,
plus one global orientation (yaw/pitch/roll).
Mode B (geometry + content alignment): Mode A followed by local NCC refinement
of each cutout's offset and roll against already-placed neighbors.
Mode C (XCF template): reuse recorded offsets/angles from a layout guide JSON.
"""
import json
import math
import os
import zipfile

import numpy as np

from .imageops import resize_to, rotate_float, to_luma
from .upf import FW, FH, euler_from_view, load_planes, demosaic_simple


def _wrap180(deg):
    return ((deg + 180.0) % 360.0) - 180.0


def compute_layout(m, width, height, yaw=0.0, pitch=0.0, roll=0.0, scale=0.9):
    """Compute unscaled-cutout placement for all cameras from manifest geometry."""
    from .upf import camera_geometry

    cams = m['imageSets'][0]['cameras']
    layout = []
    for cam in cams:
        R, lon, lat = camera_geometry(cam, yaw, pitch, roll)
        K = np.array(cam['intrinsicMatrix'], dtype=np.float64)
        fx, fy, cx, cy = K[0, 0], K[1, 1], K[0, 2], K[1, 2]

        def rel_dir(dx, dy):
            d = R.T @ np.array([dx / fx, dy / fy, 1.0])
            d /= np.linalg.norm(d)
            la = math.asin(np.clip(d[1], -1, 1))
            lo = math.atan2(d[0], d[2])
            dlo = (lo - lon + math.pi) % (2 * math.pi) - math.pi
            return np.array([dlo / (2 * math.pi) * width, -(la - lat) / math.pi * height])

        # Image +x is camera +x; image-down (+y on screen) is camera -y.
        pr = rel_dir(100.0, 0.0)
        pd = rel_dir(0.0, -100.0)
        ang_r = math.degrees(math.atan2(pr[1], pr[0]))
        ang_d = math.degrees(math.atan2(pd[1], pd[0])) - 90.0
        ang_d = ang_r + _wrap180(ang_d - ang_r)
        angle_cw = _wrap180(-0.5 * (ang_r + ang_d))

        hfov = 2 * math.atan2(cx, fx)
        vfov = 2 * math.atan2(cy, fy)
        w_px = max(8, width * hfov / (2 * math.pi) * scale)
        h_px = max(8, height * vfov / math.pi * scale)
        if w_px / h_px > FW / FH:
            w_px = h_px * FW / FH
        else:
            h_px = w_px / (FW / FH)

        layout.append(dict(
            cam=cam['id'],
            cx=(lon + math.pi) / (2 * math.pi) * width,
            cy=(0.5 - lat / math.pi) * height,
            w=w_px, h=h_px, angle_cw=angle_cw,
            lon=lon, lat=lat,
        ))
    return layout


def sky_orientation(upf_path, m):
    """Estimate global orientation by pointing the mean sky direction up (+y).

    Returns (yaw, pitch, roll) in degrees, compatible with view_matrix().
    Uses only the half-res blue and red planes of each camera (fast).
    """
    cams = m['imageSets'][0]['cameras']
    black = cams[0].get('blackLevel', 64)
    scores = []
    dirs = []
    with zipfile.ZipFile(upf_path) as z:
        for cam in cams:
            planes = load_planes(z, cam)
            # imageFilenames order: red, green0, green1, blue
            red = np.clip(planes[0] - black, 0, None)
            blue = np.clip(planes[3] - black, 0, None)
            score = float(np.mean(blue) - np.mean(red) + 0.5 * np.mean(blue))
            R = np.array(cam['rotationMatrix'], dtype=np.float64)
            fwd = R.T @ np.array([0.0, 0.0, 1.0])
            fwd /= np.linalg.norm(fwd)
            scores.append(score)
            dirs.append(fwd)
    scores = np.array(scores)
    dirs = np.array(dirs)
    k = max(4, min(10, len(dirs) // 4))
    top = np.argsort(scores)[-k:]
    s = dirs[top].mean(axis=0)
    s /= np.linalg.norm(s)
    # Minimal rotation A such that A @ s = [0, 1, 0] (display up)
    up = np.array([0.0, 1.0, 0.0])
    v = np.cross(s, up)
    c = float(np.dot(s, up))
    if np.linalg.norm(v) < 1e-6:
        A = np.eye(3) if c > 0 else np.diag([1.0, -1.0, -1.0])
    else:
        vx = np.array([[0, -v[2], v[1]], [v[2], 0, -v[0]], [-v[1], v[0], 0]])
        A = np.eye(3) + vx + vx @ vx * ((1 - c) / max(1e-9, float(np.dot(v, v))))
    # Rview @ up = s  ->  Rview = A.T
    return euler_from_view(A.T)


def _ncc(a, b):
    a = a - a.mean()
    b = b - b.mean()
    den = math.sqrt(float(np.sum(a * a) * np.sum(b * b)))
    return float(np.sum(a * b) / den) if den > 1e-6 else 0.0


def refine_layout(upf_path, m, layout, width, height, work_w=1024):
    """Local content-alignment refinement of geometric layout (Mode B)."""
    work_h = max(1, int(round(height * work_w / width)))
    sw = work_w / width
    cams = {c['id']: c for c in m['imageSets'][0]['cameras']}
    black = m['imageSets'][0]['cameras'][0].get('blackLevel', 64)

    comp = np.zeros((work_h, work_w), np.float32)
    cmask = np.zeros((work_h, work_w), bool)

    # Load downsampled luma for each camera once
    luma = {}
    with zipfile.ZipFile(upf_path) as z:
        for item in layout:
            cid = item['cam']
            p4 = load_planes(z, cams[cid])
            img = demosaic_simple(p4, black=black)
            del p4
            l = to_luma(img)
            luma[cid] = resize_to(l, 128, 96)

    # Place bright/textured frames first
    order = sorted(range(len(layout)), key=lambda i: -float(luma[layout[i]['cam']].std()))
    refined = [dict(it) for it in layout]

    def composite_patch(x0, y0, ph, pw):
        ys = np.arange(y0, y0 + ph) % work_h
        xs = np.arange(x0, x0 + pw) % work_w
        return comp[np.ix_(ys, xs)], cmask[np.ix_(ys, xs)]

    for idx in order:
        it = refined[idx]
        cand = luma[it['cam']]
        cw = max(4, int(round(it['w'] * sw)))
        ch = max(4, int(round(it['h'] * sw)))
        cand = resize_to(cand, cw, ch)
        cx0, cy0, a0 = it['cx'] * sw, it['cy'] * sw, it['angle_cw']
        best = (0.0, 0.0, 0.0, 0.0)  # score, d_angle, dx, dy

        def evaluate(da, dx, dy):
            rot, valid = rotate_float(cand, a0 + da)
            rh, rw = rot.shape[:2]
            x0 = int(round(cx0 + dx - rw / 2.0))
            y0 = int(round(cy0 + dy - rh / 2.0))
            sx0, sy0 = max(0, -x0), max(0, -y0)
            sx1, sy1 = min(rw, work_w - x0), min(rh, work_h - y0)
            if sx1 - sx0 < 8 or sy1 - sy0 < 8:
                return -1.0, None
            cp, cm = composite_patch(x0 + sx0, y0 + sy0, sy1 - sy0, sx1 - sx0)
            vm = valid[sy0:sy1, sx0:sx1]
            both = cm & vm
            if both.sum() < 400:
                return -1.0, None
            score = _ncc(rot[sy0:sy1, sx0:sx1][both], cp[both])
            score -= 0.0003 * (abs(dx) + abs(dy)) + 0.01 * abs(da)
            return score, (rot, valid, x0, y0)

        # coarse
        for da in (-12, -8, -4, 0, 4, 8, 12):
            for dx in (-48, -24, 0, 24, 48):
                for dy in (-48, -24, 0, 24, 48):
                    sc, _ = evaluate(da, dx, dy)
                    if sc > best[0]:
                        best = (sc, da, dx, dy)
        # fine
        _, da0, dx0, dy0 = best
        for da in np.arange(da0 - 4, da0 + 4.1, 1.0):
            for dx in range(int(dx0 - 12), int(dx0 + 12.1), 4):
                for dy in range(int(dy0 - 12), int(dy0 + 12.1), 4):
                    sc, _ = evaluate(da, dx, dy)
                    if sc > best[0]:
                        best = (sc, da, dx, dy)

        _, da, dx, dy = best
        it['angle_cw'] = a0 + da
        it['cx'] = cx0 + dx
        it['cy'] = cy0 + dy

        # Composite refined cutout into working canvas (wrap horizontally)
        rot, valid = rotate_float(cand, it['angle_cw'])
        rh, rw = rot.shape[:2]
        x0 = int(round(it['cx'] - rw / 2.0))
        y0 = int(round(it['cy'] - rh / 2.0))
        for sy in range(max(0, -y0), min(rh, work_h - y0)):
            for ox in (0, -work_w, work_w):
                sx_start = max(0, -x0 - ox)
                sx_end = min(rw, work_w - x0 - ox)
                if sx_end <= sx_start:
                    continue
                vm = valid[sy, sx_start:sx_end]
                dyi = y0 + sy
                dxi = (x0 + ox + sx_start) % work_w
                length = sx_end - sx_start
                xs = (np.arange(dxi, dxi + length)) % work_w
                m = vm
                if m.any():
                    comp[dyi, xs[m]] = rot[sy, sx_start:sx_end][m]
                    cmask[dyi, xs[m]] = True

    # Scale refinements back to output canvas
    for it in refined:
        it['cx'] /= sw
        it['cy'] /= sw
    return refined


def load_template(path):
    """Load an XCF guide JSON (from work/recover_xcf_guide.py)."""
    with open(path) as f:
        g = json.load(f)
    layers = []
    for l in g['layers']:
        layers.append(dict(
            cam=int(l['cam']), angle_cw=float(l['angle_cw']),
            cx=l['offset'][0] + l['size'][0] / 2.0,
            cy=l['offset'][1] + l['size'][1] / 2.0,
            w=float(l['size'][0]), h=float(l['size'][1]),
        ))
    return {'canvas': g['canvas'], 'layers': layers}
