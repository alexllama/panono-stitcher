# Panono Stitcher

PySide6 desktop app for importing Panono 360° UPF captures over USB-MTP (or from local `.upf` files), organizing them on disk, and rendering either a seam-blended 360° stitch or a paper-collage layout of all 36 unscaled camera cutouts.

## Launch

```bash
python3 ~/dev/panono-stitcher/main.py
```

Or from the Omarchy app launcher as **Panono Stitcher** (desktop entry: `~/.local/share/applications/PanonoStitcher.desktop`).

Dependencies: `PySide6`, `numpy`, `ffmpeg`/`ffprobe`, `gio` (gvfs/mtp) — already present on this system.

## Workflow

1. **Import (section 1)**
   - Plug in/unlock the Panono over USB and click **Refresh camera** to list `.upf` files on the device, or **Add local .upf...**.
   - UPF filenames are opaque camera-generated IDs (not capture times), and the camera clock is often unset (`2001-...`), so use **Preview selected UPF** to load the UPF’s internal camera time and frame thumbnails (camera/MTP previews are copied locally first, so they may take a moment). You can pick which 8 camera IDs (1-36) to preview, or use **All 36**.
   - Check the UPFs to import (items default unchecked; checkbox state is preserved across refreshes). Files already present in the library are marked **Already in library**.
   - **Set UPF capture time to import time** (default on) rewrites `manifest.json` `isoTime` in the *imported copy* to the real import time (see “Camera clock” below).
   - Click **Import checked UPFs**.

2. **Library / destination (section 2)**
   - Choose a library root (remembered across runs). Imports are organized as:
     - `<root>/<upf8>/ <original>.upf`
     - `<root>/<upf8>/metadata.json` (real import timestamp, camera-reported time, original camera time)
     - `<root>/<upf8>/frames/cam01.jpg … cam36.jpg` (exported on demand; raw demosaic + gamma only, no WB/color matrix/vignetting/per-camera color matching)
     - `<root>/<upf8>/outputs/` (rendered results)
   - Select a capture in the library to render it.

3. **Output location**
   - Defaults to the selected capture’s folder: `<root>/<upf8>/outputs` and follows the selected capture.
   - **Browse…** picks a custom output folder for a render; **Use selected capture folder** resets back to the selected capture’s default.

4. **Render (section 3)**
   - Pick a mode and click **Render selected capture**. Progress/log shows at the bottom; the finished image is previewed in-app and saved with a timestamped name (so stitch/collage runs don’t overwrite each other).
   - **Open full image** / **Show output folder** open the result.

Long operations (camera scan, import, preview, delete, render) run in the background so the UI stays responsive.

## Render modes

### Automatic 360° seam stitch (`panono_stitcher/stitch.py`)
- Projection: `equirect` or `rectilinear`.
- Blend: `seam` (default; picks best camera per pixel and feathers only narrow seams to reduce parallax ghosting) or `multiband`.
- Options: width, max latitude (default 75° reduces pole stretching), exposure, rectilinear yaw/pitch/roll/FOV.

### Paper collage (no warping, no color matching)
All 36 frames are uniformly scaled, rotated, and layered as cutouts (original aspect ratio preserved). Layout strategies:

- **A. Rig geometry + auto/manual up direction** — exact relative placement/rotation from UPF `manifest.json` `rotationMatrix` (fixed rig geometry, identical across captures) plus one global orientation. Auto-estimates “up” from sky/blue-red balance, with manual yaw/pitch/roll override.
- **B. Rig geometry + content alignment** — starts from A, then refines each cutout’s offset/roll by correlating overlapping neighbors (slower).
- **C. Reuse manual GIMP/XCF layout template** — applies recorded offsets/angles/sizes/stacking from a hand-arranged layout JSON. Default template: `templates/51687eaf_xcf_guide.json` (recovered from `51687eaf_layout.xcf`).

Collage options include cutout scale, output resolution, and **Also export editable GIMP XCF (layers)**, which saves a `.xcf` next to the JPG containing a black background plus one RGBA layer per camera cutout (`camXX.jpg`) positioned/rotated for the chosen layout (for manual tweaking in GIMP). XCF is saved uncompressed for compatibility and can be large at full resolution.

### Use a tweaked XCF as a template
1. Render a collage with **Also export editable GIMP XCF (layers)** enabled.
2. Tweak layer positions/rotations in GIMP and save the XCF.
3. Select the same capture in the app and click **Use tweaked XCF as template...**.
4. The app recovers a layout JSON (offsets/sizes from the XCF, rotations recovered against that capture’s raw frames; exports frames if missing) and selects it as the active template.
5. Render with collage mode **C** to apply that layout (to the same or other UPFs).

## Camera/storage management

- **Preview selected UPF** shows camera time + thumbnails to identify shots. Use the 8 camera-ID selectors to pick which cameras to show, **Refresh preview** to reload with the chosen cameras, or **All 36** to inspect every frame.
- **Delete selected from camera...** deletes the selected UPF (MTP via `gio remove`, or local file) with confirmation; warns extra if the file is not marked already imported.
- **Delete checked...** bulk-deletes checked UPFs; warns about non-imported items and offers to delete only already-imported checked files.
- Panono MTP storage is “read only + object deletion”; deleting imported UPFs is how to free space when the camera fills up. Deletions are permanent.

## Camera clock

The Panono exposes no MTP device properties for time and the WiFi RPC API has no set-time command. Its `isoTime` is commonly stuck at `2001-06-10`, so the device clock can’t be set from the host. The app records the real import time in folder/`metadata.json` and can optionally rewrite the imported UPF copy’s `isoTime` to import time (this invalidates the embedded Panono signature, which this app does not use).

## Files / history

- `panono_stitcher/` — app + render/import/geometry code (`app.py`, `stitch.py`, `collage.py`, `geometry.py`, `importer.py`, `upf.py`, `xcfout.py`, `xcfguide.py`, `render_job.py`).
- `templates/51687eaf_xcf_guide.json` — recovered layout guide for the `51687eaf` XCF.
- `~/Work/Panono/work/` — analysis/recovery scripts used to derive geometry and the XCF guide (`parse_xcf.py`, `recover_xcf_guide.py`, `render_xcf_guide.py`, `stitch_panono_v4.py`, `collage_panono.py`, etc.).
