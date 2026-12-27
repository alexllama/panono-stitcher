"""Write a simple GIMP XCF (v011, RLE) containing the collage layers.

This creates a real editable .xcf: one layer per camera cutout, positioned/rotated
as rendered, plus a black background. Intended as a starting point for manual tweaks.
"""
import os, struct, zlib
import numpy as np

from .imageops import resize_to, rotate_float
from .upf import FW, FH, demosaic_simple, load_planes, manifest
import zipfile

TILE = 64

def _u32(v): return struct.pack('>I', int(v) & 0xffffffff)
def _u64(v): return struct.pack('>Q', int(v) & 0xffffffffffffffff)
def _i32(v): return struct.pack('>i', int(v))
def _f32(v): return struct.pack('>f', float(v))
def _s(s):
    b = (s or '').encode('utf-8') + b'\x00'
    return _u32(len(b)) + b

def _prop(ptype, payload=b''):
    return _u32(ptype) + _u32(len(payload)) + payload
def _prop_end():
    return _u32(0) + _u32(0)

# property types
P_END=0; P_OPACITY=6; P_MODE=7; P_VISIBLE=8; P_OFFSETS=15; P_COMPRESSION=17
P_TATTOO=20; P_PARASITES=21; P_LOCK_CONTENT=28; P_LOCK_ALPHA=10
P_FLOAT_OPACITY=31; P_COLOR_TAG=32

COMPRESSION_RLE = 1

# parasite helpers
def _parasite(name, flags, data: bytes):
    nb = name.encode('utf-8') + b'\x00'
    return _u32(len(nb)) + nb + _u32(flags) + _u32(len(data)) + data

def _rle_encode_tile(tile):
    # tile: (h,w,bpp) uint8
    h,w,bpp = tile.shape
    out = bytearray()
    for c in range(bpp):
        plane = tile[:,:,c].tobytes()
        i = 0
        n = len(plane)
        while i < n:
            # find run
            run_val = plane[i]
            run = 1
            while i+run < n and plane[i+run] == run_val and run < 126:
                run += 1
            if run >= 2:
                if run <= 127:
                    out.append(run)
                else:
                    out.extend((129, run - 128))
                out.append(run_val)
                i += run
                continue
            # literal
            lit_start = i
            i += 1
            while i < n:
                # don't swallow a run
                run2 = 1
                while i+run2 < n and plane[i+run2] == plane[i] and run2 < 3:
                    run2 += 1
                if run2 >= 2:
                    break
                i += 1
                if i - lit_start >= 127:
                    break
            lit = plane[lit_start:i]
            ln = len(lit)
            if ln <= 127:
                out.append(256 - ln if ln != 0 else 0)
                if ln == 0:
                    # shouldn't happen; encode 1 byte
                    out.append(255); out.append(lit[0:1][0] if lit else 0)
                else:
                    out.extend(lit)
            else:
                # split (shouldn't with 127 cap)
                while len(lit) > 0:
                    chunk = lit[:127]
                    out.append(256 - len(chunk))
                    out.extend(chunk)
                    lit = lit[127:]
    return bytes(out)

def _write_level(f, pixels, w, h, bpp):
    # pixels: (h,w,bpp)
    level_ptr_pos = f.tell()
    f.write(_u64(0)) # width/height ptr? actually level struct: width u32, height u32
    # Wait - need correct structure. We'll build in memory with pointers.
    pass

# Easier: build whole file in-memory with pointer patching.

class Buf:
    def __init__(self):
        self.b = bytearray()
    def tell(self): return len(self.b)
    def write(self, data): self.b.extend(data); return len(data)
    def patch_u64(self, pos, val):
        self.b[pos:pos+8] = struct.pack('>Q', int(val) & 0xffffffffffffffff)
    def patch_u32(self, pos, val):
        self.b[pos:pos+4] = struct.pack('>I', int(val) & 0xffffffff)


def _encode_tiles(pixels, w, h, bpp, compression=0):
    # return list of bytes per tile in row-major tile order
    tiles = []
    ny = (h + TILE - 1) // TILE
    nx = (w + TILE - 1) // TILE
    for ty in range(ny):
        for tx in range(nx):
            y0,y1 = ty*TILE, min((ty+1)*TILE, h)
            x0,x1 = tx*TILE, min((tx+1)*TILE, w)
            tile = np.ascontiguousarray(pixels[y0:y1, x0:x1, :])
            if compression == 0:
                tiles.append(tile.tobytes())
            elif compression == 1:
                tiles.append(_rle_encode_tile(tile))
            else:
                raise ValueError(compression)
    return tiles, nx, ny


def write_collage_xcf(upf_path, layout, canvas_w, canvas_h, out_path, render_scale=1.0, wrap_x=True, progress=None):
    """Render cutouts and save as XCF with one layer per camera."""
    outW = int(round(canvas_w * render_scale))
    outH = int(round(canvas_h * render_scale))

    m = manifest(upf_path)
    cams = {c['id']: c for c in m['imageSets'][0]['cameras']}
    black = m['imageSets'][0]['cameras'][0].get('blackLevel', 64)

    # Build layer pixel data (RGBA), positioned on full canvas
    layers = []  # dicts: name, x,y,w,h, pixels
    # Background black
    bg = np.zeros((outH, outW, 3), np.uint8)
    layers.append({'name': 'Background', 'x':0,'y':0,'w':outW,'h':outH,'pixels':np.dstack([bg, np.full((outH,outW),255,np.uint8)]), 'visible':True})

    with zipfile.ZipFile(upf_path) as z:
        for i, it in enumerate(layout):
            cid = it['cam']
            if cid not in cams:
                continue
            img = demosaic_simple(load_planes(z, cams[cid]), black=black)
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
            rgba = np.zeros((rot.shape[0], rot.shape[1], 4), np.uint8)
            rgba[:,:,:3] = (np.clip(rot,0,1)*255).astype(np.uint8)
            rgba[:,:,3] = (np.clip(valid,0,1)*255).astype(np.uint8)
            x0 = int(round(it['cx'] * render_scale - rot.shape[1] / 2.0))
            y0 = int(round(it['cy'] * render_scale - rot.shape[0] / 2.0))
            # clip to canvas for simplicity
            sx0, sy0 = max(0, -x0), max(0, -y0)
            sx1, sy1 = min(rot.shape[1], outW-x0), min(rot.shape[0], outH-y0)
            if sx1<=sx0 or sy1<=sy0:
                continue
            rgba = rgba[sy0:sy1, sx0:sx1]
            layers.append({'name': f'cam{cid:02d}.jpg', 'x':x0+sx0, 'y':y0+sy0,
                           'w':rgba.shape[1], 'h':rgba.shape[0], 'pixels':rgba, 'visible':True})
            if progress:
                progress(f'XCF layer {i+1}/{len(layout)} cam{cid:02d}')
    # XCF layers are stored top-to-bottom in file? GIMP stores in order, first is top.
    # Our layout is bottom-to-top draw order; reverse so topmost drawn is top layer.
    # Keep background at bottom.
    bg_layer = layers[0]
    cam_layers = list(reversed(layers[1:]))
    ordered = cam_layers + [bg_layer]

    _write_xcf(outW, outH, ordered, out_path)


def _write_xcf(canvas_w, canvas_h, layers, out_path):
    buf = Buf()
    # header
    buf.write(b'gimp xcf v011\x00')
    buf.write(_u32(canvas_w))
    buf.write(_u32(canvas_h))
    buf.write(_u32(0))   # base type RGB
    buf.write(_u32(150)) # precision: 8-bit gamma integer
    # image properties
    buf.write(_prop(P_COMPRESSION, bytes([0]))) # 0 = none (simple/robust)
    buf.write(_prop_end())

    # layer pointers placeholder
    layer_ptr_positions = []
    for _ in layers:
        layer_ptr_positions.append(buf.tell())
        buf.write(_u64(0))
    buf.write(_u64(0)) # terminator

    # channel list (none)
    buf.write(_u64(0))

    # write layers
    for i, layer in enumerate(layers):
        layer_pos = buf.tell()
        buf.patch_u64(layer_ptr_positions[i], layer_pos)
        w,h = layer['w'], layer['h']
        buf.write(_u32(w))
        buf.write(_u32(h))
        buf.write(_u32(1)) # 1 = RGBA
        buf.write(_s(layer['name']))
        # properties
        buf.write(_prop(P_OPACITY, _u32(255)))
        buf.write(_prop(P_MODE, _u32(0))) # normal
        buf.write(_prop(P_VISIBLE, _u32(1 if layer.get('visible',True) else 0)))
        buf.write(_prop(P_OFFSETS, _i32(layer['x']) + _i32(layer['y'])))
        buf.write(_prop(P_COLOR_TAG, _u32(0)))
        buf.write(_prop(P_TATTOO, _u32(i+1)))
        buf.write(_prop(P_COMPRESSION, bytes([0]))) # none
        # parasites minimal
        parasites = b''
        parasites += _parasite('gimp-image-grid', 1, _s('(style solid)\n(fgcolor (color-rgba 0 0 0 1))\n(bgcolor (color-rgba 1 1 1 1))\n(xspacing 10)\n(yspacing 10)\n(spacing-unit inches)\n(xoffset 0)\n(yoffset 0)\n(offset-unit inches)\n'))
        buf.write(_prop(P_PARASITES, parasites))
        buf.write(_prop_end())

        # hierarchy pointer + mask pointer
        hier_ptr_pos = buf.tell(); buf.write(_u64(0))
        mask_ptr_pos = buf.tell(); buf.write(_u64(0))

        # hierarchy
        hier_pos = buf.tell(); buf.patch_u64(hier_ptr_pos, hier_pos)
        buf.write(_u32(w)); buf.write(_u32(h))
        buf.write(_u32(4)) # bpp RGBA
        # level pointer
        level_ptr_pos = buf.tell(); buf.write(_u64(0))
        buf.write(_u64(0)) # level list terminator

        # level
        level_pos = buf.tell(); buf.patch_u64(level_ptr_pos, level_pos)
        buf.write(_u32(w)); buf.write(_u32(h))
        # tile pointers
        tiles, nx, ny = _encode_tiles(layer['pixels'], w, h, 4, compression=0)
        tile_ptr_positions = []
        for _ in tiles:
            tile_ptr_positions.append(buf.tell()); buf.write(_u64(0))
        buf.write(_u64(0)) # sentinel
        # tile data
        for tp, tdata in zip(tile_ptr_positions, tiles):
            pos = buf.tell(); buf.patch_u64(tp, pos)
            buf.write(tdata)

    with open(out_path, 'wb') as f:
        f.write(buf.b)
