"""Recover a collage layout guide JSON from a (possibly tweaked) GIMP XCF.

The XCF must contain layers named like cam01.jpg..cam36.jpg. We recover each
layer's rotation by matching the original raw camera frame's rotated silhouette
to the layer's alpha bbox/content. Offsets and sizes come from the XCF.
"""
import json, math, os, re
import numpy as np

from .parse_xcf import XCF
from .imageops import resize_to, rotate_float

FW, FH = 2064, 1552


def _load_cam_rgb(path):
    # local import to avoid hard dependency at module import in some contexts
    import subprocess
    p = subprocess.run(['ffmpeg', '-v', 'error', '-i', path, '-f', 'rawvideo',
                        '-pix_fmt', 'rgb24', 'pipe:1'], stdout=subprocess.PIPE)
    if p.returncode != 0:
        raise RuntimeError('ffmpeg failed: ' + path)
    return np.frombuffer(p.stdout, np.uint8).reshape(FH, FW, 3).astype(np.float32) / 255.0


def recover_from_xcf(xcf_path, cams_dir, out_json, max_dim=256, progress=None):
    x = XCF(xcf_path)
    guide = {'xcf': os.path.abspath(xcf_path), 'canvas': [x.w, x.h], 'layers': []}
    cam_cache = {}
    cam_layers = [l for l in x.layers if re.search(r'cam(\d+)\.jpg', l['name'], re.I)]
    total = len(cam_layers)
    done = 0
    for layer in x.layers:
        m = re.search(r'cam(\d+)\.jpg', layer['name'], re.I)
        if not m:
            continue
        cid = int(m.group(1))
        guess = '?' in layer['name']
        w, h = layer['w'], layer['h']
        px = x.layer_pixels(layer)
        s = min(1.0, max_dim / max(w, h))
        lw, lh = max(1, int(round(w * s))), max(1, int(round(h * s)))
        rgb = resize_to(px[:, :, :3].astype(np.float32) / 255.0, lw, lh)
        alpha = resize_to(px[:, :, 3].astype(np.float32) / 255.0, lw, lh) if px.shape[2] == 4 else np.ones((lh, lw), np.float32)
        am = alpha > 0.5
        del px
        if cid not in cam_cache:
            cam_cache[cid] = resize_to(_load_cam_rgb(os.path.join(cams_dir, f'cam{cid:02d}.jpg')),
                                       max(1, int(round(FW * s))), max(1, int(round(FH * s))))
        orig = cam_cache[cid]
        orig4 = np.concatenate([orig, np.ones(orig.shape[:2], np.float32)[..., None]], axis=2)

        def score(ang):
            r4, valid = rotate_float(orig4, ang)
            rh, rw = r4.shape[:2]
            x0 = (lw - rw) // 2
            y0 = (lh - rh) // 2
            sx0, sy0 = max(0, -x0), max(0, -y0)
            sx1, sy1 = min(rw, lw - x0), min(rh, lh - y0)
            if sx1 <= sx0 or sy1 <= sy0:
                return (1e9, -1.0, 1e9, 0.0)
            sm = valid[sy0:sy1, sx0:sx1]
            lm = am[y0+sy0:y0+sy1, x0+sx0:x0+sx1]
            inter = np.logical_and(sm, lm).sum()
            union = np.logical_or(sm, lm).sum()
            iou = inter / max(1, union)
            c = r4[sy0:sy1, sx0:sx1, :3]
            lr = rgb[y0+sy0:y0+sy1, x0+sx0:x0+sx1]
            both = sm & lm
            d = (c - lr)[both]
            mse = float(np.mean(d * d)) if d.size else 1e9
            corr = float(np.corrcoef(c[both].ravel(), lr[both].ravel())[0, 1]) if d.size > 10 else 0.0
            obj = mse + 0.05 * (1.0 - iou)
            return (obj, iou, mse, corr)

        coarse = []
        for ang in range(0, 360, 2):
            obj, iou, mse, corr = score(ang)
            coarse.append((obj, ang))
        coarse.sort()
        best = None
        for _, a0 in coarse[:3]:
            for da in np.arange(-2.0, 2.01, 0.1):
                ang = a0 + da
                obj, iou, mse, corr = score(ang)
                if best is None or obj < best[0]:
                    best = (obj, ang, iou, mse, corr)
        a0 = best[1]
        for da in np.arange(-0.1, 0.101, 0.02):
            ang = a0 + da
            obj, iou, mse, corr = score(ang)
            if obj < best[0]:
                best = (obj, ang, iou, mse, corr)
        _, ang, iou, mse, corr = best
        ang = ((ang + 180) % 360) - 180
        entry = dict(cam=cid, name=layer['name'], guess=guess,
                     offset=list(layer['offset']), size=[w, h],
                     angle_cw=round(ang, 2), iou=round(iou, 4),
                     corr=round(corr, 4), mse=round(mse, 5))
        guide['layers'].append(entry)
        done += 1
        if progress:
            progress(f'cam{cid:02d}: angle={ang:+.2f} iou={iou:.4f} corr={corr:.3f} ({done}/{total})')
    os.makedirs(os.path.dirname(os.path.abspath(out_json)), exist_ok=True)
    with open(out_json, 'w') as f:
        json.dump(guide, f, indent=2)
    return out_json
