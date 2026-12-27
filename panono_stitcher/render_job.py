"""CLI helper to run collage render in a subprocess (avoids GIL-freezing the UI)."""
import argparse, json, os, sys

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--config', required=True)
    args = ap.parse_args()
    cfg = json.load(open(args.config))
    # local import
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from panono_stitcher import collage
    from panono_stitcher.upf import manifest

    upf = cfg['upf']
    out_path = cfg['out_path']
    m = manifest(upf)
    mode = cfg['collage_mode']
    yaw = pitch = roll = 0.0
    if mode in ('geometry', 'align'):
        if cfg.get('auto_orient'):
            print('Estimating global "up" from blue/red sky balance...', flush=True)
            yaw, pitch, roll = collage.sky_orientation(upf, m)
            print(f'Auto orientation: yaw={yaw:.1f} pitch={pitch:.1f} roll={roll:.1f}', flush=True)
        else:
            yaw = cfg.get('yaw',0.0); pitch=cfg.get('pitch',0.0); roll=cfg.get('roll',0.0)
    layout, cw, ch, wrap = collage.build_layout(
        mode, upf, m, 4096, 2048,
        yaw=yaw, pitch=pitch, roll=roll,
        scale=cfg.get('cutout_scale',0.9),
        template_path=cfg.get('template_path'),
        progress=lambda s: print(s, flush=True))
    print(f'Layout: {cw}x{ch} canvas, {len(layout)} cutouts, render scale {cfg.get("render_scale",1.0)}', flush=True)
    def prog(cur, total):
        print(f'PROGRESS {cur}/{total}', flush=True)
    collage.render_collage(upf, layout, cw, ch, out_path,
        render_scale=cfg.get('render_scale',1.0), wrap_x=wrap, progress=prog)
    print('Placed all 36 cutouts.', flush=True)
    if cfg.get('export_xcf'):
        xcf_path = cfg.get('xcf_path') or os.path.splitext(out_path)[0] + '.xcf'
        print(f'Writing XCF: {xcf_path}', flush=True)
        from panono_stitcher.xcfout import write_collage_xcf
        write_collage_xcf(upf, layout, cw, ch, xcf_path,
            render_scale=cfg.get('render_scale',1.0), wrap_x=wrap,
            progress=lambda s: print(s, flush=True))
        print(f'XCF saved: {xcf_path}', flush=True)

if __name__ == '__main__':
    main()
