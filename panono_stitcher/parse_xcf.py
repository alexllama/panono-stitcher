#!/usr/bin/env python3
"""Lightweight XCF v011 reader: header, properties, layers, hierarchy/tiles.

Handles 64-bit pointers (v011+), RLE and zlib tile compression, RGB/RGBA/gray.
"""
import struct, zlib, sys
import numpy as np

def read_u32(f):
    b = f.read(4)
    return struct.unpack('>I', b)[0] if len(b) == 4 else None

def read_u64(f):
    b = f.read(8)
    return struct.unpack('>Q', b)[0] if len(b) == 8 else None

def read_str(f):
    n = read_u32(f)
    s = f.read(n)
    return s[:-1].decode('utf-8', 'replace') if n else ''

PROP_NAMES = {
    0: 'END', 1: 'COLORMAP', 2: 'ACTIVE_LAYER', 3: 'ACTIVE_CHANNEL',
    4: 'SELECTION', 5: 'FLOATING_SELECTION', 6: 'OPACITY', 7: 'MODE',
    8: 'VISIBLE', 9: 'LINKED', 10: 'LOCK_ALPHA', 11: 'APPLY_MASK',
    12: 'EDIT_MASK', 13: 'SHOW_MASK', 14: 'SHOW_MASKED', 15: 'OFFSETS',
    16: 'COLOR', 17: 'COMPRESSION', 18: 'GUIDES', 19: 'RESOLUTION',
    20: 'TATTOO', 21: 'PARASITES', 22: 'UNIT', 23: 'PATHS',
    24: 'USER_UNIT', 25: 'VECTORS', 26: 'TEXT_LAYER_FLAGS',
    27: 'LOCALE', 28: 'COMPOSITE_MODE', 29: 'COMPOSITE_SPACE',
    30: 'BLEND_SPACE', 31: 'FLOAT_OPACITY', 32: 'COLOR_TAG',
    33: 'EXIF_DATA', 34: 'XMP_DATA', 35: 'HDR', 36: 'GUIDE_LIST',
}

class XCF:
    def __init__(self, path, verbose=False):
        self.f = open(path, 'rb')
        magic = self.f.read(14)
        assert magic.startswith(b'gimp xcf '), magic
        ver = magic[9:13]
        self.version = int(ver[1:]) if ver.startswith(b'v') else 0
        self.ptrsize = 8 if self.version >= 11 else 4
        self.w, self.h, self.base_type, self.precision = struct.unpack('>IIII', self.f.read(16))
        if self.precision == 0:
            self.precision = 150
        self.compression = 0
        self.image_props = {}
        self._image_props()
        self.layers = []
        self._layer_list(verbose)

    def _ptr(self): return read_u64(self.f) if self.ptrsize == 8 else read_u32(self.f)

    def _read_prop(self):
        t = read_u32(self.f)
        n = read_u32(self.f)
        data = self.f.read(n)
        return t, data

    def _image_props(self):
        while True:
            t, d = self._read_prop()
            if t == 0: break
            name = PROP_NAMES.get(t, f'PROP_{t}')
            val = None
            if t == 17 and len(d) >= 1:
                self.compression = d[0]
                val = d[0]
            elif t == 15 and len(d) >= 8:
                val = struct.unpack('>ii', d[:8])
            elif t == 19 and len(d) >= 8:
                val = struct.unpack('>ff', d[:8])
            elif t in (2, 3, 20, 22, 24, 28, 29, 30, 31, 32) and len(d) >= self.ptrsize:
                val = int.from_bytes(d[:self.ptrsize], 'big')
            elif t in (6, 7, 8, 9, 10, 11, 12, 13, 14, 26) and len(d) >= 4:
                val = struct.unpack('>I', d[:4])[0]
            self.image_props[name] = val

    def _layer_list(self, verbose=False):
        off = self.f.tell()  # points directly to layer pointer array
        self.f.seek(off)
        while True:
            p = self._ptr()
            if not p: break
            next_pos = self.f.tell()
            self.f.seek(p)
            layer, _ = self._layer(verbose)
            self.layers.append(layer)
            self.f.seek(next_pos)

    def _layer(self, verbose=False):
        w, h, ltype = struct.unpack('>III', self.f.read(12))
        name = read_str(self.f)
        props = {}
        while True:
            t, d = self._read_prop()
            if t == 0: break
            nm = PROP_NAMES.get(t, f'PROP_{t}')
            val = None
            if t == 15 and len(d) >= 8:
                val = struct.unpack('>ii', d[:8])
            elif t in (2, 20, 25, 33, 34) and len(d) >= self.ptrsize:
                val = int.from_bytes(d[:self.ptrsize], 'big')
            elif t in (6, 7, 8, 9, 10, 11, 12, 13, 14, 26, 28, 29, 30, 31, 32) and len(d) >= 4:
                val = struct.unpack('>I', d[:4])[0]
            elif t == 31 and len(d) >= 4:
                val = struct.unpack('>f', d[:4])[0]
            props[nm] = val
        hier = self._ptr()
        mask = self._ptr()
        nxt = self._ptr()
        if verbose:
            print('layer', repr(name), 'props', props, 'hier', hier, 'mask', mask, 'next', nxt)
        return dict(name=name, w=w, h=h, type=ltype, props=props,
                    offset=props.get('OFFSETS', (0, 0)),
                    visible=props.get('VISIBLE', 1),
                    opacity=props.get('OPACITY', 255),
                    mode=props.get('MODE', 0),
                    composite_mode=props.get('COMPOSITE_MODE', 0),
                    hier=hier, mask=mask), nxt

    def layer_pixels(self, layer):
        """Return uint8 array (h,w,bpp) of top hierarchy level."""
        if not layer['hier']: return None
        self.f.seek(layer['hier'])
        w, h, bpp = struct.unpack('>III', self.f.read(12))
        levels = []
        while True:
            p = self._ptr()
            if not p: break
            levels.append(p)
        if not levels: return None
        self.f.seek(levels[0])
        lw, lh = struct.unpack('>II', self.f.read(8))
        tile_ptrs = []
        while True:
            p = self._ptr()
            if not p: break
            tile_ptrs.append(p)
        tile_w = tile_h = 64
        nx = (lw + tile_w - 1) // tile_w
        ny = (lh + tile_h - 1) // tile_h
        if len(tile_ptrs) != nx * ny:
            raise RuntimeError(f'{len(tile_ptrs)} tiles != {nx*ny} for {lw}x{lh}')
        out = np.zeros((lh, lw, bpp), np.uint8)
        comp = self.compression
        for ti, tp in enumerate(tile_ptrs):
            tx, ty = (ti % nx) * tile_w, (ti // nx) * tile_h
            th = min(tile_h, lh - ty)
            tw = min(tile_w, lw - tx)
            size = tile_ptrs[ti + 1] - tp if ti + 1 < len(tile_ptrs) else tw * th * bpp
            self.f.seek(tp)
            data = self.f.read(size)
            if comp == 0:
                tile = np.frombuffer(data, np.uint8).reshape(th, tw, bpp)
            elif comp == 1:
                tile = self._rle_tile(data, tw, th, bpp)
            elif comp == 2:
                # zlib tile: bpp uint32 sizes followed by compressed channel planes
                pos = 0
                tile = np.zeros((th, tw, bpp), np.uint8)
                for c in range(bpp):
                    sz = struct.unpack('>I', data[pos:pos+4])[0]; pos += 4
                    tile[:, :, c] = np.frombuffer(zlib.decompress(data[pos:pos+sz]), np.uint8).reshape(th, tw)
                    pos += sz
            else:
                raise RuntimeError(f'unknown compression {comp}')
            out[ty:ty+th, tx:tx+tw] = tile
        return out

    def _rle_tile(self, data, tw, th, bpp):
        """GIMP XCF RLE tile: interleaved per-channel stream (see xcf-load.c)."""
        out = np.zeros(tw * th * bpp, np.uint8)
        pos = 0
        n = data_length = len(data)
        for c in range(bpp):
            idx = c
            size = tw * th
            while size > 0:
                if pos >= data_length:
                    raise RuntimeError('truncated RLE tile')
                val = data[pos]; pos += 1
                length = val
                if length >= 128:
                    length = 256 - val
                    if length == 128:
                        length = (data[pos] << 8) + data[pos + 1]
                        pos += 2
                    size -= length
                    if size < 0 or pos + length > data_length:
                        raise RuntimeError('bad RLE literal run')
                    out[idx:idx + length * bpp:bpp] = np.frombuffer(data[pos:pos + length], np.uint8)
                    pos += length
                    idx += length * bpp
                else:
                    length += 1
                    if length == 128:
                        length = (data[pos] << 8) + data[pos + 1]
                        pos += 2
                    size -= length
                    if size < 0 or pos >= data_length:
                        raise RuntimeError('bad RLE repeat run')
                    v = data[pos]; pos += 1
                    out[idx:idx + length * bpp:bpp] = v
                    idx += length * bpp
        return out.reshape(th, tw, bpp)

if __name__ == '__main__':
    x = XCF(sys.argv[1], verbose='-v' in sys.argv)
    print('version', x.version, 'size', x.w, x.h, 'base', x.base_type, 'prec', x.precision,
          'comp', x.compression, 'image_props', x.image_props)
    print('num layers', len(x.layers))
    for i, l in enumerate(x.layers):
        print(f'{i:2d}: {l["name"]!r:30s} off={l["offset"]} size={l["w"]}x{l["h"]} type={l["type"]} vis={l["visible"]} op={l["opacity"]} mode={l["mode"]} cmode={l["composite_mode"]} hier={l["hier"]}')
