"""Reading Panono UPF files and exporting raw (unmatched) camera frames.

Derived from ~/Work/Panono/work/collage_panono.py: demosaic + gamma only,
no white balance, color matrix, vignetting, or per-camera color matching.
"""
import json
import math
import os
import subprocess
import zipfile

import numpy as np

HALF_W, HALF_H = 1032, 776
FW, FH = 2 * HALF_W, 2 * HALF_H


def write_jpg(arr_u8, path, quality=2):
    h, w = arr_u8.shape[:2]
    p = subprocess.run(
        ['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgb24',
         '-s', f'{w}x{h}', '-i', 'pipe:0', '-q:v', str(quality), path],
        input=arr_u8.tobytes())
    if p.returncode != 0:
        raise RuntimeError(f'ffmpeg write failed: {path}')


def read_jpg_rgb(path):
    p = subprocess.run(
        ['ffmpeg', '-v', 'error', '-i', path, '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1'],
        stdout=subprocess.PIPE)
    if p.returncode != 0:
        raise RuntimeError(f'ffmpeg read failed: {path}')
    pr = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
         '-show_entries', 'stream=width,height', '-of', 'csv=p=0:s=x', path],
        stdout=subprocess.PIPE, text=True)
    w, h = [int(x) for x in pr.stdout.strip().split('x')]
    return np.frombuffer(p.stdout, np.uint8).reshape(h, w, 3)


def manifest(upf_path):
    with zipfile.ZipFile(upf_path) as z:
        return json.loads(z.read('manifest.json'))


def short_id(upf_path):
    return os.path.basename(upf_path).split('.')[0][:8]


def iso_time(m):
    s = m.get('imageSets', [{}])[0].get('isoTime', '')
    return s.split(',')[0].strip()


def load_planes(z, cam):
    out = []
    for name in cam['imageFilenames']:
        data = z.read(name)
        p = subprocess.run(
            ['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-f', 'rawvideo',
             '-pix_fmt', 'gray', 'pipe:1'],
            input=data, stdout=subprocess.PIPE)
        if p.returncode != 0:
            raise RuntimeError(f'ffmpeg failed decoding {name}')
        a = np.frombuffer(p.stdout, dtype=np.uint8)
        if a.size != HALF_W * HALF_H:
            raise RuntimeError(f'unexpected plane size {a.size} for {name}')
        out.append(a.astype(np.float32).reshape(HALF_H, HALF_W))
    return out


def upsample_phase(plane, px, py):
    h, w = plane.shape
    pad = np.pad(plane, 1, mode='edge')

    def sh(dy, dx):
        return pad[1 + dy:1 + dy + h, 1 + dx:1 + dx + w]

    out = np.empty((2 * h, 2 * w), np.float32)
    qx, qy = 1 - px, 1 - py
    out[py::2, px::2] = plane
    out[py::2, qx::2] = 0.5 * (sh(0, -1) + sh(0, 1))
    out[qy::2, px::2] = 0.5 * (sh(-1, 0) + sh(1, 0))
    out[qy::2, qx::2] = 0.25 * (sh(-1, -1) + sh(-1, 1) + sh(1, -1) + sh(1, 1))
    return out


def demosaic_simple(p4, black=64, gorder='G0G1', phase=(0, 0)):
    """Simple demosaic + gamma, no WB/CM/vignette/color matching."""
    R, G0, G1, B = [np.clip(p - black, 0, None) / max(255.0 - black, 1.0) for p in p4]
    a, b = (G0, G1) if gorder == 'G0G1' else (G1, G0)
    mp = {'R': R, 'Ga': a, 'Gb': b, 'B': B}
    pat = [['R', 'Ga'], ['Gb', 'B']]
    bpx, bpy = phase
    rgb = np.empty((FH, FW, 3), np.float32)
    for dr in range(2):
        for dc in range(2):
            k = pat[dr][dc]
            rgb[:, :, {'R': 0, 'G': 1, 'B': 2}[k[0]]] = upsample_phase(
                mp[k], (bpx + dc) % 2, (bpy + dr) % 2)
    return np.power(np.clip(rgb, 0, 1), 1.0 / 2.2)


def raw_frame(upf_path, cam, black=None):
    with zipfile.ZipFile(upf_path) as z:
        if black is None:
            black = cam.get('blackLevel', 64)
        p4 = load_planes(z, cam)
    return demosaic_simple(p4, black=black)


def export_raw_frames(upf_path, out_dir, progress=None):
    """Export all 36 raw unmatched camXX.jpg frames into out_dir."""
    os.makedirs(out_dir, exist_ok=True)
    m = manifest(upf_path)
    cams = m['imageSets'][0]['cameras']
    black = cams[0].get('blackLevel', 64)
    with zipfile.ZipFile(upf_path) as z:
        for i, cam in enumerate(cams):
            img = demosaic_simple(load_planes(z, cam), black=black)
            write_jpg((np.clip(img, 0, 1) * 255).astype(np.uint8),
                      os.path.join(out_dir, f'cam{cam["id"]:02d}.jpg'))
            if progress:
                progress(i + 1, len(cams))
    return out_dir


def view_matrix(yaw=0.0, pitch=0.0, roll=0.0):
    """Rview maps display world -> body world, matching stitch.py."""
    yr, pr, rr = map(math.radians, (yaw, pitch, roll))
    cy, sy = math.cos(yr), math.sin(yr)
    cp, sp = math.cos(pr), math.sin(pr)
    cr, sr = math.cos(rr), math.sin(rr)
    Ry = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]])
    Rx = np.array([[1, 0, 0], [0, cp, -sp], [0, sp, cp]])
    Rz = np.array([[cr, -sr, 0], [sr, cr, 0], [0, 0, 1]])
    return Ry @ Rx @ Rz


def euler_from_view(Rview):
    """Inverse of view_matrix() -> (yaw, pitch, roll) in degrees."""
    pitch = math.degrees(math.asin(np.clip(-Rview[1, 2], -1, 1)))
    roll = math.degrees(math.atan2(Rview[1, 0], Rview[1, 1]))
    yaw = math.degrees(math.atan2(Rview[0, 2], Rview[2, 2]))
    return yaw, pitch, roll


def camera_geometry(cam, yaw=0.0, pitch=0.0, roll=0.0):
    """Return effective R and optical axis (lon, lat) in display frame.

    Convention matches stitch.py: dc = R_body @ dw_body, and
    dw_display = Rview.T @ dw_body, hence R_eff = R_body @ Rview.
    """
    R = np.array(cam['rotationMatrix'], dtype=np.float64)
    if yaw or pitch or roll:
        R = R @ view_matrix(yaw, pitch, roll)
    fwd = R.T @ np.array([0.0, 0.0, 1.0])
    fwd /= np.linalg.norm(fwd)
    lat = math.asin(np.clip(fwd[1], -1, 1))
    lon = math.atan2(fwd[0], fwd[2])
    return R, lon, lat
