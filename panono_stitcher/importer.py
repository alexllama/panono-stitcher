"""Discover/copy Panono UPFs over USB-MTP or from local files, and organize them.

MTP files are copied with `gio copy` because plain reads from the gvfs FUSE
mount fail with "Operation not supported" on the Panono firmware.
"""
import datetime
import io
import json
import os
import shutil
import subprocess
import zipfile

from .upf import iso_time, manifest, short_id


def run(cmd):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def mtp_activation_roots():
    """Return ('mtp://Panono.../', 'Panono_Panono-G4FCZG_G4FCZG') pairs."""
    roots = []
    for args in (['gio', 'mount', '-li'], ['gio', 'mount', '-l']):
        p = run(args)
        for line in p.stdout.splitlines():
            if 'panono' not in line.lower() or 'mtp://' not in line:
                continue
            uri = line.split('mtp://', 1)[1].strip().split()[0].rstrip(')/,')
            uri = 'mtp://' + uri
            host = uri.split('mtp://', 1)[1].rstrip('/')
            if (uri, host) not in roots:
                roots.append((uri, host))
    return roots


def mount_panono():
    """Mount the Panono MTP volume; return local mount path or None."""
    base = os.path.join('/run/user', str(os.getuid()), 'gvfs')
    roots = mtp_activation_roots()
    if roots:
        run(['gio', 'mount', roots[0][0]])
    if os.path.isdir(base):
        for name in sorted(os.listdir(base)):
            if name.startswith('mtp:host=') and 'panono' in name.lower():
                return os.path.join(base, name)
    return None


def list_mtp_upfs(mount_path):
    """Return list of dicts: path, name, size."""
    out = []
    if not mount_path or not os.path.isdir(mount_path):
        return out
    for dirpath, _, filenames in os.walk(mount_path):
        for fn in sorted(filenames):
            if fn.lower().endswith('.upf'):
                full = os.path.join(dirpath, fn)
                try:
                    size = os.path.getsize(full)
                except OSError:
                    size = 0
                out.append({'path': full, 'name': fn, 'size': size,
                            'short_id': short_id(fn), 'source': 'mtp'})
    return out


def list_local_upfs(paths):
    out = []
    for p in paths:
        if os.path.isdir(p):
            for dirpath, _, filenames in os.walk(p):
                for fn in sorted(filenames):
                    if fn.lower().endswith('.upf'):
                        full = os.path.join(dirpath, fn)
                        out.append({'path': full, 'name': fn, 'size': os.path.getsize(full),
                                    'short_id': short_id(fn), 'source': 'local'})
        elif p.lower().endswith('.upf') and os.path.isfile(p):
            out.append({'path': p, 'name': os.path.basename(p), 'size': os.path.getsize(p),
                        'short_id': short_id(p), 'source': 'local'})
    return out


def stage_for_read(src_path, tmp_dir=None):
    """Return a local readable path for src_path (copies MTP/gvfs files to temp)."""
    if not (src_path.startswith('/run/user/') and '/gvfs/' in src_path):
        return src_path, False
    tmp_dir = tmp_dir or os.path.join('/tmp', 'opencode', 'panono-preview')
    os.makedirs(tmp_dir, exist_ok=True)
    dst = os.path.join(tmp_dir, os.path.basename(src_path))
    if os.path.exists(dst) and os.path.getsize(dst) > 0:
        return dst, True
    p = run(['gio', 'copy', src_path, dst])
    if p.returncode != 0:
        raise RuntimeError('gio copy failed: ' + p.stderr.strip())
    return dst, True


def delete_upf(path):
    """Delete a UPF from camera (gvfs/mtp) or local filesystem."""
    if path.startswith('/run/user/') and '/gvfs/' in path:
        p = run(['gio', 'remove', path])
        if p.returncode != 0:
            raise RuntimeError('gio remove failed: ' + (p.stderr.strip() or p.stdout.strip()))
        return
    os.remove(path)


def existing_upf_names(root):
    """Set of UPF filenames already organized under root (by filename, not mtime)."""
    found = set()
    if not root or not os.path.isdir(root):
        return found
    for dirpath, _, filenames in os.walk(root):
        for fn in filenames:
            if fn.lower().endswith('.upf'):
                found.add(fn)
    return found


def retime_upf(upf_path, dt=None):
    """Rewrite manifest.json isoTime to dt (local time) inside the UPF.

    The Panono camera clock is unset (reports 2001), and there is no exposed
    host API to set it. Rewriting the UPF manifest makes the capture time
    meaningful for our tools, but it invalidates the embedded Panono signature.
    """
    dt = dt or datetime.datetime.now().astimezone()
    new_time = dt.strftime('%Y-%m-%d %H:%M:%S,000')
    with zipfile.ZipFile(upf_path) as z:
        names = z.namelist()
        m = json.loads(z.read('manifest.json'))
        old = m.get('imageSets', [{}])[0].get('isoTime')
        m.setdefault('imageSets', [{}])[0]['isoTime'] = new_time
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_STORED) as out:
            for name in names:
                data = z.read(name)
                if name == 'manifest.json':
                    data = json.dumps(m, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                info = z.getinfo(name)
                zi = zipfile.ZipInfo(name)
                zi.date_time = info.date_time
                zi.compress_type = info.compress_type
                zi.external_attr = info.external_attr
                out.writestr(zi, data)
    with open(upf_path, 'wb') as f:
        f.write(buf.getvalue())
    return old, new_time


def organize_capture(src_path, root, move=False, set_time=True, on_log=None):
    """Copy (or move) one UPF into <root>/<shortid>/<name>.upf.

    Returns the created folder path. The real import timestamp is recorded in
    metadata.json. If set_time is True, the copied UPF's manifest isoTime is also
    rewritten to the import time (this invalidates the Panono signature, which our
    tools don't use).
    """
    os.makedirs(root, exist_ok=True)
    name = os.path.basename(src_path)
    imported_at = datetime.datetime.now().astimezone()
    sid = short_id(name)
    folder = os.path.join(root, sid)
    os.makedirs(folder, exist_ok=True)
    dst = os.path.join(folder, name)
    # If a same-named UPF already exists in this folder, keep it (idempotent).
    # If a different UPF name exists, still copy this one alongside.
    if on_log:
        on_log(f'Copying {name} -> {folder}')
    if os.path.abspath(src_path) == os.path.abspath(dst):
        pass
    elif move:
        shutil.move(src_path, dst)
    elif src_path.startswith('/run/user/') and '/gvfs/' in src_path:
        p = run(['gio', 'copy', src_path, dst])
        if p.returncode != 0:
            raise RuntimeError('gio copy failed: ' + p.stderr.strip())
    else:
        shutil.copy2(src_path, dst)

    camera_iso_time = None
    original_camera_iso_time = None
    time_rewritten = False
    try:
        m = manifest(dst)
        camera_iso_time = iso_time(m)
        original_camera_iso_time = camera_iso_time
    except Exception:
        pass
    if set_time:
        try:
            old, new = retime_upf(dst, imported_at)
            original_camera_iso_time = old.split(',')[0].strip() if old else original_camera_iso_time
            camera_iso_time = new.split(',')[0].strip()
            time_rewritten = True
            if on_log:
                on_log(f'Set UPF manifest time: {original_camera_iso_time} -> {camera_iso_time} (signature invalidated)')
        except Exception as e:
            if on_log:
                on_log(f'Could not rewrite UPF time: {e}')

    meta = {
        'upf_file': name,
        'short_id': short_id(name),
        'imported_at': imported_at.isoformat(timespec='seconds'),
        'source_path': src_path,
        'camera_iso_time': camera_iso_time,
        'original_camera_iso_time': original_camera_iso_time,
        'time_rewritten': time_rewritten,
        'camera_count': 0,
    }
    try:
        m = manifest(dst)
        meta['camera_count'] = len(m.get('imageSets', [{}])[0].get('cameras', []))
    except Exception as e:
        meta['manifest_error'] = str(e)
    with open(os.path.join(folder, 'metadata.json'), 'w') as f:
        json.dump(meta, f, indent=2)
    os.makedirs(os.path.join(folder, 'outputs'), exist_ok=True)
    return folder


def list_imports(root):
    """Return sorted list of organized capture folders with their UPF paths.

    Flat .upf files directly under root are also listed (legacy library), with
    their outputs looked up in a sibling <shortid>_* folder if one exists.
    """
    out = []
    if not root or not os.path.isdir(root):
        return out
    for name in sorted(os.listdir(root)):
        full = os.path.join(root, name)
        if os.path.isdir(full):
            upfs = [os.path.join(full, f) for f in sorted(os.listdir(full))
                    if f.lower().endswith('.upf')]
            if not upfs:
                continue
            folder = full
        elif name.lower().endswith('.upf'):
            folder, upfs = None, [full]
        else:
            continue
        meta_path = os.path.join(full, 'metadata.json') if os.path.isdir(full) else None
        meta = {}
        if meta_path and os.path.isfile(meta_path):
            try:
                meta = json.load(open(meta_path))
            except Exception:
                pass
        sid = short_id(upfs[0])
        out_dir = os.path.join(folder, 'outputs') if folder else None
        if out_dir is None:
            for cand in os.listdir(root):
                if cand.startswith(sid + '_') and os.path.isdir(os.path.join(root, cand, 'outputs')):
                    out_dir = os.path.join(root, cand, 'outputs')
                    break
        out.append({
            'folder': folder, 'name': name, 'upf': upfs[0],
            'short_id': sid, 'meta': meta,
            'has_frames': bool(folder and os.path.isdir(os.path.join(folder, 'frames'))),
            'outputs': [os.path.join(out_dir, f)
                        for f in sorted(os.listdir(out_dir))
                        if f.lower().endswith(('.jpg', '.jpeg', '.png'))]
                       if out_dir and os.path.isdir(out_dir) else [],
        })
    return out
