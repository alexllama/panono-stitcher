"""Render the paper-collage (cutouts, no warping, no color matching)."""
import json
import os
import zipfile

import numpy as np

from .geometry import compute_layout, load_template, refine_layout, sky_orientation
from .imageops import resize_to, rotate_float, write_jpg
from .upf import FW, FH, demosaic_simple, load_planes, manifest


def build_layout(mode, upf_path, m, width, height, yaw=0.0, pitch=0.0, roll=0.0,
                 scale=0.9, template_path=None, progress=None):
    """Return (layout, canvas_w, canvas_h, wrap_x) for the requested mode.

    mode: 'geometry' | 'align' | 'template'
    """
    if mode == 'template':
        tpl = load_template(template_path)
        # XCF guide is topmost-first; render bottom-to-top
        return list(reversed(tpl['layers'])), tpl['canvas'][0], tpl['canvas'][1], False
    layout = compute_layout(m, width, height, yaw, pitch, roll, scale=scale)
    if mode == 'align':
        if progress:
            progress('Refining alignment by content correlation...')
        layout = refine_layout(upf_path, m, layout, width, height)
    return layout, width, height, True


def render_collage(upf_path, layout, canvas_w, canvas_h, out_path,
                   render_scale=1.0, wrap_x=True, progress=None, quality=2):
    """Composite raw camera cutouts onto a canvas, no color matching."""
    outW = int(round(canvas_w * render_scale))
    outH = int(round(canvas_h * render_scale))
    canvas = np.zeros((outH, outW, 3), np.uint8)
    m = manifest(upf_path)
    cams = {c['id']: c for c in m['imageSets'][0]['cameras']}
    black = m['imageSets'][0]['cameras'][0].get('blackLevel', 64)

    with zipfile.ZipFile(upf_path) as z:
        for i, it in enumerate(layout):
            cid = it['cam']
            if cid not in cams:
                continue
            img = demosaic_simple(load_planes(z, cams[cid]), black=black)
            # Geometric layouts have unrotated aspect (FW/FH), so pre-scale then rotate.
            # Template layouts give a rotated bbox aspect; rotate at full res then scale
            # uniformly so the cutout is never distorted.
            uniform = abs((it['w'] / it['h']) / (FW / FH) - 1.0) < 0.02
            if uniform:
                tw = max(1, int(round(it['w'] * render_scale)))
                th = max(1, int(round(it['h'] * render_scale)))
                img = resize_to(img, tw, th)
                rot, valid = rotate_float(img, it['angle_cw'])
            else:
                rot, valid = rotate_float(img, it['angle_cw'])
                nw = max(1, int(round(rot.shape[1] * render_scale)))
                nh = max(1, int(round(rot.shape[0] * render_scale)))
                rot = resize_to(rot, nw, nh)
                valid = resize_to(valid, nw, nh)
            del img
            rh, rw = rot.shape[:2]
            x0 = int(round(it['cx'] * render_scale - rw / 2.0))
            y0 = int(round(it['cy'] * render_scale - rh / 2.0))
            rgb = (np.clip(rot, 0, 1) * 255).astype(np.uint8)
            valid = valid > 0.5
            del rot
            xoffsets = (0, -outW, outW) if wrap_x else (0,)
            for ox in xoffsets:
                bx0 = x0 + ox
                sx0, sy0 = max(0, -bx0), max(0, -y0)
                sx1, sy1 = min(rw, outW - bx0), min(rh, outH - y0)
                if sx1 <= sx0 or sy1 <= sy0:
                    continue
                vm = valid[sy0:sy1, sx0:sx1]
                if not vm.any():
                    continue
                dst = canvas[y0 + sy0:y0 + sy1, bx0 + sx0:bx0 + sx1]
                dst[vm] = rgb[sy0:sy1, sx0:sx1][vm]
            if progress:
                progress(i + 1, len(layout))
    write_jpg(canvas, out_path, quality=quality)
    return out_path
