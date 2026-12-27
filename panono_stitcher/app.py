"""PySide6 desktop app for importing, stitching, and collaging Panono UPFs."""
import datetime
import json
import os
import subprocess
import sys
import traceback

from PySide6.QtCore import QObject, QSize, Qt, Signal
from PySide6.QtGui import QFont, QIcon, QImage, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMainWindow, QMessageBox, QProgressBar,
    QPushButton, QRadioButton, QScrollArea, QSplitter, QTableWidget,
    QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

from . import collage, importer
from .upf import export_raw_frames, manifest, short_id

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.dirname(PKG_DIR)
DEFAULT_TEMPLATE = os.path.join(APP_DIR, 'templates', '51687eaf_xcf_guide.json')
DEFAULT_ROOT = os.path.expanduser('~/Work/Panono')
SETTINGS_PATH = os.path.expanduser('~/.config/panono-stitcher/settings.json')
ICON_PATH = os.path.join(APP_DIR, 'assets', 'panono-stitcher.png')


def load_settings():
    try:
        with open(SETTINGS_PATH) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_settings(data):
    os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
    tmp = SETTINGS_PATH + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, SETTINGS_PATH)


def human_size(n):
    if n >= 1024 ** 3:
        return f'{n / 1024 ** 3:.2f} GB'
    if n >= 1024 ** 2:
        return f'{n / 1024 ** 2:.1f} MB'
    return f'{n / 1024:.0f} KB'


class Worker(QObject):
    log = Signal(str)
    progress = Signal(int, int)
    ok = Signal(object)
    failed = Signal(str)

    def run_import(self, items, root, set_time=True):
        try:
            os.makedirs(root, exist_ok=True)
            created = []
            for i, item in enumerate(items):
                self.log.emit(f'Importing {item["name"]} ({i + 1}/{len(items)})...')
                folder = importer.organize_capture(
                    item['path'], root, set_time=set_time,
                    on_log=lambda s: self.log.emit('  ' + s))
                created.append(folder)
                self.progress.emit(i + 1, len(items))
            self.ok.emit({'kind': 'import', 'folders': created})
        except Exception as e:
            self.failed.emit(f'{e}\n{traceback.format_exc()}')

    def run_render(self, cfg):
        try:
            upf = cfg['upf']
            folder = cfg['folder']
            root = cfg['root']
            outputs_dir = cfg.get('output_dir') or (
                os.path.join(folder, 'outputs') if folder else os.path.join(root, short_id(upf) + '_outputs'))
            os.makedirs(outputs_dir, exist_ok=True)

            if cfg['export_frames']:
                if folder:
                    frames_dir = os.path.join(folder, 'frames')
                else:
                    frames_dir = os.path.join(outputs_dir, 'frames')
                self.log.emit('Exporting the 36 raw camera frames (no color matching)...')
                export_raw_frames(upf, frames_dir,
                                  progress=lambda i, n: self.progress.emit(i, n))
                self.log.emit(f'Frames -> {frames_dir}')

            stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
            if cfg['mode'] == 'stitch':
                out_path = os.path.join(outputs_dir, f'equirect_{cfg["blend"]}_{stamp}.jpg')
                command = self._stitch_command(cfg, out_path)
                self.log.emit('Running seam stitcher...')
                self._run_subprocess(command)
            else:
                tag = cfg['collage_mode']
                out_path = os.path.join(outputs_dir, f'collage_{tag}_{stamp}.jpg')
                xcf_path = os.path.splitext(out_path)[0] + '.xcf'
                job_cfg = dict(cfg)
                job_cfg['out_path'] = out_path
                job_cfg['xcf_path'] = xcf_path
                config_path = os.path.join(outputs_dir, f'.render_{stamp}.json')
                with open(config_path, 'w') as f:
                    json.dump(job_cfg, f)
                command = [sys.executable, os.path.join(PKG_DIR, 'render_job.py'), '--config', config_path]
                self.log.emit('Rendering collage...')
                self._run_subprocess(command)
                try: os.remove(config_path)
                except Exception: pass
            self.ok.emit({'kind': 'render', 'path': out_path, 'output_dir': outputs_dir})
        except Exception as e:
            self.failed.emit(f'{e}\n{traceback.format_exc()}')

    def _run_subprocess(self, command):
        proc = subprocess.Popen(command, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1)
        for line in proc.stdout:
            line = line.rstrip()
            if line.startswith('PROGRESS '):
                try:
                    a,b = line.split()[1].split('/')
                    self.progress.emit(int(a), int(b))
                    continue
                except Exception:
                    pass
            self.log.emit(line)
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f'Command failed with code {rc}: {" ".join(command[:3])} ...')

    def _stitch_command(self, cfg, out_path):
        cmd = [sys.executable, os.path.join(PKG_DIR, 'stitch.py'),
               cfg['upf'], os.path.dirname(out_path),
               '--output', os.path.basename(out_path),
               '--blend', cfg['blend'],
               '--width', str(cfg['stitch_width']),
               '--max-lat', str(cfg['max_lat']),
               '--exposure', str(cfg['exposure']),
               '--projection', cfg['projection']]
        if cfg['projection'] == 'rectilinear':
            cmd += ['--yaw', str(cfg['yaw']), '--pitch', str(cfg['pitch']),
                    '--roll', str(cfg['roll']), '--fov', str(cfg['fov'])]
        return cmd

    def _render_collage(self, cfg, upf, out_path):
        m = manifest(upf)
        mode = cfg['collage_mode']
        yaw = pitch = roll = 0.0
        if mode in ('geometry', 'align'):
            if cfg['auto_orient']:
                self.log.emit('Estimating global "up" from blue/red sky balance...')
                yaw, pitch, roll = collage.sky_orientation(upf, m)
                self.log.emit(f'Auto orientation: yaw={yaw:.1f} pitch={pitch:.1f} roll={roll:.1f}')
            else:
                yaw, pitch, roll = cfg['yaw'], cfg['pitch'], cfg['roll']
        layout, cw, ch, wrap = collage.build_layout(
            mode, upf, m, 4096, 2048,
            yaw=yaw, pitch=pitch, roll=roll,
            scale=cfg['cutout_scale'],
            template_path=cfg['template_path'],
            progress=lambda s: self.log.emit(s))
        self.log.emit(f'Layout: {cw}x{ch} canvas, {len(layout)} cutouts, render scale {cfg["render_scale"]}')
        collage.render_collage(
            upf, layout, cw, ch, out_path,
            render_scale=cfg['render_scale'], wrap_x=wrap,
            progress=lambda cur, total: self.progress.emit(cur, total))
        self.log.emit('Placed all 36 cutouts.')


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('Panono Stitcher')
        self.resize(1400, 960)
        self.settings = load_settings()
        self.root = self.settings.get('root', DEFAULT_ROOT)
        self.device_entries = []
        self.local_entries = []
        self.imports = []
        self.worker = None
        self._thread = None
        self.busy = False
        self.last_result = None
        self.output_custom = bool(self.settings.get('output_custom', False))
        self.preview_cache = {}

        self._build_ui()
        # Default: output follows selected capture (<root>/<shortid>/outputs).
        # A manually browsed folder is remembered but not locked across restarts.
        self.output_custom = False
        self.refresh_library()
        self.refresh_device(silent=True)

    def _build_ui(self):
        if os.path.exists(ICON_PATH):
            self.setWindowIcon(QIcon(ICON_PATH))
        splitter = QSplitter(Qt.Horizontal)
        self.setCentralWidget(splitter)
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(8, 8, 8, 8)
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(8, 8, 8, 8)
        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)

        # ---- Import group ----
        imp = QGroupBox('1. Import UPFs (camera over USB or local files)')
        il = QVBoxLayout(imp)
        row = QHBoxLayout()
        self.btn_refresh = QPushButton('Refresh camera')
        self.btn_refresh.clicked.connect(self.refresh_device)
        self.btn_local = QPushButton('Add local .upf...')
        self.btn_local.clicked.connect(self.add_local)
        row.addWidget(self.btn_refresh)
        row.addWidget(self.btn_local)
        il.addLayout(row)

        self.upf_table = QTableWidget(0, 4)
        self.upf_table.setHorizontalHeaderLabels(['Import', 'ID', 'Size', 'Status'])
        self.upf_table.horizontalHeader().setStretchLastSection(True)
        self.upf_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.upf_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.upf_table.verticalHeader().hide()
        self.upf_table.setColumnWidth(0, 52)
        self.upf_table.setColumnWidth(1, 92)
        self.upf_table.setColumnWidth(2, 82)
        self.upf_table.setMaximumHeight(200)
        self.upf_table.itemSelectionChanged.connect(self.on_upf_selection)
        il.addWidget(self.upf_table)

        prow = QHBoxLayout()
        self.btn_preview_upf = QPushButton('Preview selected UPF')
        self.btn_preview_upf.clicked.connect(self.preview_selected_upf)
        self.btn_delete_upf = QPushButton('Delete selected from camera...')
        self.btn_delete_upf.clicked.connect(self.delete_selected_upf)
        self.btn_delete_upf.setToolTip('Deletes the selected UPF file from the connected Panono (MTP). Use after import.')
        self.btn_delete_checked = QPushButton('Delete checked...')
        self.btn_delete_checked.clicked.connect(self.delete_checked_upfs)
        self.btn_delete_checked.setToolTip('Delete all checked UPFs (with confirmation). Recommended only after they are imported.')
        prow.addWidget(self.btn_preview_upf)
        prow.addWidget(self.btn_delete_upf)
        prow.addWidget(self.btn_delete_checked)
        prow.addStretch(1)
        il.addLayout(prow)

        camrow = QHBoxLayout()
        camrow.addWidget(QLabel('Preview cameras (1-36):'))
        self.preview_cam_edits = []
        default_cams = [1, 5, 9, 13, 19, 25, 31, 36]
        for i in range(8):
            sb = QComboBox()
            sb.addItems([str(n) for n in range(1, 37)])
            sb.setCurrentText(str(default_cams[i]))
            sb.setMaximumWidth(62)
            sb.setToolTip(f'Preview thumbnail slot {i+1}: camera ID to show')
            self.preview_cam_edits.append(sb)
            camrow.addWidget(sb)
        self.btn_preview_all = QPushButton('All 36')
        self.btn_preview_all.setToolTip('Preview all 36 camera frames for the selected UPF')
        self.btn_preview_all.clicked.connect(lambda: self.preview_selected_upf(force=True, all_cams=True))
        camrow.addWidget(self.btn_preview_all)
        self.btn_preview_refresh = QPushButton('Refresh preview')
        self.btn_preview_refresh.clicked.connect(lambda: self.preview_selected_upf(force=True))
        camrow.addWidget(self.btn_preview_refresh)
        camrow.addStretch(1)
        il.addLayout(camrow)
        self.upf_preview_info = QLabel("Select a UPF to see details/preview.\n(Filename is an opaque camera ID; camera previews are copied locally first.)")
        self.upf_preview_info.setWordWrap(True)
        self.upf_preview_info.setStyleSheet('color: #bbb; font-size: 11px;')
        il.addWidget(self.upf_preview_info)

        self.preview_strip = QWidget()
        self.preview_strip_layout = QHBoxLayout(self.preview_strip)
        self.preview_strip_layout.setContentsMargins(4, 4, 4, 4)
        self.preview_strip_layout.setSpacing(6)
        self.preview_strip_layout.addStretch(1)
        scroll_prev = QScrollArea()
        scroll_prev.setWidgetResizable(True)
        scroll_prev.setWidget(self.preview_strip)
        scroll_prev.setMinimumHeight(170)
        scroll_prev.setMaximumHeight(210)
        il.addWidget(scroll_prev)

        self.chk_set_time = QCheckBox('Set UPF capture time to import time')
        self.chk_set_time.setChecked(True)
        self.chk_set_time.setToolTip(
            "Rewrites manifest.json isoTime in the imported copy to the real import time.\n"
            "The Panono camera clock is unset (reports 2001) and cannot be set over USB/WiFi;\n"
            "this updates our copy, but invalidates the embedded Panono signature (not used by this app).")
        il.addWidget(self.chk_set_time)

        self.btn_import = QPushButton('Import checked UPFs')
        self.btn_import.clicked.connect(self.import_checked)
        il.addWidget(self.btn_import)
        self.lbl_clock = QLabel(
            'Camera clock is unset (2001) and cannot be changed on the device;\n'
            'import time is saved in folder/metadata, and optionally written into the UPF copy.')
        self.lbl_clock.setWordWrap(True)
        self.lbl_clock.setStyleSheet('color: #888; font-size: 11px;')
        il.addWidget(self.lbl_clock)
        lv.addWidget(imp)

        # ---- Library group ----
        lib = QGroupBox('2. Library & destination folder')
        ll = QVBoxLayout(lib)
        rootrow = QHBoxLayout()
        self.root_edit = QLineEdit(self.root)
        self.root_edit.editingFinished.connect(self.set_root)
        self.btn_root = QPushButton('Browse...')
        self.btn_root.clicked.connect(self.choose_root)
        rootrow.addWidget(self.root_edit, 1)
        rootrow.addWidget(self.btn_root)
        ll.addLayout(rootrow)
        self.library_list = QListWidget()
        self.library_list.currentRowChanged.connect(self.library_selected)
        ll.addWidget(self.library_list, 1)
        lv.addWidget(lib, 1)

        # ---- Mode selection ----
        modebox = QGroupBox('3. Output mode')
        ml = QVBoxLayout(modebox)
        self.radio_stitch = QRadioButton('Automatic 360° seam stitch (equirectangular / rectilinear)')
        self.radio_collage = QRadioButton('Paper collage (36 unscaled cutouts, no color matching)')
        self.radio_collage.setChecked(True)
        ml.addWidget(self.radio_stitch)
        ml.addWidget(self.radio_collage)

        self.options = QWidget()
        ol = QVBoxLayout(self.options)
        ol.setContentsMargins(8, 4, 0, 0)

        # Stitch options
        self.stitch_opts = QGroupBox('Seam stitch options')
        so = QFormLayout(self.stitch_opts)
        self.cmb_blend = QComboBox()
        self.cmb_blend.addItems(['seam', 'multiband'])
        self.cmb_projection = QComboBox()
        self.cmb_projection.addItems(['equirect', 'rectilinear'])
        self.spin_maxlat = QDoubleSpinBox()
        self.spin_maxlat.setRange(40, 90)
        self.spin_maxlat.setValue(75)
        self.spin_stitch_w = QComboBox()
        self.spin_stitch_w.addItems(['2048', '4096', '6144'])
        self.spin_stitch_w.setCurrentText('4096')
        self.spin_exposure = QDoubleSpinBox()
        self.spin_exposure.setRange(0.5, 4.0)
        self.spin_exposure.setSingleStep(0.1)
        self.spin_exposure.setValue(2.0)
        self.spin_fov = QDoubleSpinBox()
        self.spin_fov.setRange(50, 140)
        self.spin_fov.setValue(100)
        so.addRow('Blend:', self.cmb_blend)
        so.addRow('Projection:', self.cmb_projection)
        so.addRow('Max latitude (equirect):', self.spin_maxlat)
        so.addRow('Width (px):', self.spin_stitch_w)
        so.addRow('Exposure:', self.spin_exposure)
        so.addRow('FOV (rectilinear):', self.spin_fov)
        ol.addWidget(self.stitch_opts)

        # Collage options
        self.collage_opts = QGroupBox('Collage orientation / layout')
        co = QVBoxLayout(self.collage_opts)
        self.collage_group = QButtonGroup(self)
        for key, title, tip in [
            ('geometry', 'A. Rig geometry + auto/manual up direction',
             'Exact relative placement/rotation from the UPF manifest; fast, repeatable.'),
            ('align', 'B. Rig geometry + content alignment',
             'Starts from A, then refines each cutout against overlapping neighbours (slower).'),
            ('template', 'C. Reuse manual GIMP/XCF layout template',
             'Reuses saved offsets and angles from a hand-arranged collage (best for similar ball orientation).'),
        ]:
            rb = QRadioButton(title)
            rb.setToolTip(tip)
            rb.setProperty('mode_key', key)
            if key == 'geometry':
                rb.setChecked(True)
            self.collage_group.addButton(rb)
            co.addWidget(rb)
            setattr(self, 'rb_col_' + key, rb)
            rb.toggled.connect(lambda checked: self.collage_option_changed() if checked else None)

        co.addWidget(QLabel('Cutout size (% of equirectangular width):'))
        self.spin_scale = QDoubleSpinBox()
        self.spin_scale.setRange(0.4, 1.5)
        self.spin_scale.setSingleStep(0.05)
        self.spin_scale.setValue(0.9)
        co.addWidget(self.spin_scale)

        self.chk_auto = QCheckBox('Auto-detect "up" from sky/blue balance (A & B)')
        self.chk_auto.setChecked(True)
        co.addWidget(self.chk_auto)

        manual = QFormLayout()
        self.spin_yaw = QDoubleSpinBox()
        self.spin_pitch = QDoubleSpinBox()
        self.spin_roll = QDoubleSpinBox()
        for s in (self.spin_yaw, self.spin_pitch, self.spin_roll):
            s.setRange(-180, 180)
        manual.addRow('Yaw °:', self.spin_yaw)
        manual.addRow('Pitch °:', self.spin_pitch)
        manual.addRow('Roll °:', self.spin_roll)
        co.addLayout(manual)

        trow = QHBoxLayout()
        trow.addWidget(QLabel('Template:'))
        self.template_edit = QLineEdit(DEFAULT_TEMPLATE)
        trow.addWidget(self.template_edit, 1)
        btn_tpl = QPushButton('...')
        btn_tpl.clicked.connect(self.choose_template)
        trow.addWidget(btn_tpl)
        co.addLayout(trow)

        xrow = QHBoxLayout()
        self.btn_make_template = QPushButton('Use tweaked XCF as template...')
        self.btn_make_template.setToolTip('Read a hand-tweaked XCF (same 36 cam layers) and save a layout JSON for this capture. Select that JSON as the template to render this/other UPFs.')
        self.btn_make_template.clicked.connect(self.make_template_from_xcf)
        xrow.addWidget(self.btn_make_template)
        xrow.addStretch(1)
        co.addLayout(xrow)

        co.addWidget(QLabel('Output resolution:'))
        self.cmb_rscale = QComboBox()
        self.cmb_rscale.addItems(['25%', '50%', '100%'])
        self.cmb_rscale.setCurrentText('50%')
        co.addWidget(self.cmb_rscale)

        self.chk_xcf = QCheckBox('Also export editable GIMP XCF (layers)')
        self.chk_xcf.setChecked(False)
        self.chk_xcf.setToolTip('Saves a .xcf with one layer per camera cutout, positioned/rotated so you can tweak in GIMP.')
        co.addWidget(self.chk_xcf)
        ol.addWidget(self.collage_opts)
        ml.addWidget(self.options)
        rv.addWidget(modebox)

        self.radio_stitch.toggled.connect(self.mode_changed)

        # Output location + actions
        outbox = QGroupBox('Output location')
        ov = QVBoxLayout(outbox)
        orow = QHBoxLayout()
        self.output_edit = QLineEdit('')
        self.output_edit.setPlaceholderText('Choose where rendered images should be saved...')
        self.output_edit.textEdited.connect(self._mark_output_custom)
        self.btn_output = QPushButton('Browse...')
        self.btn_output.clicked.connect(self.choose_output_dir)
        self.btn_output_reset = QPushButton('Use selected capture folder')
        self.btn_output_reset.clicked.connect(self.reset_output_dir)
        orow.addWidget(self.output_edit, 1)
        orow.addWidget(self.btn_output)
        orow.addWidget(self.btn_output_reset)
        ov.addLayout(orow)
        self.lbl_output = QLabel('Default: <library>/<UPF-id>/outputs (follows selected capture). Browse to override.')
        self.lbl_output.setWordWrap(True)
        self.lbl_output.setStyleSheet('color: #888; font-size: 11px;')
        ov.addWidget(self.lbl_output)
        rv.addWidget(outbox)

        act = QHBoxLayout()
        self.chk_frames = QCheckBox('Also export 36 raw frames')
        self.chk_frames.setChecked(True)
        act.addWidget(self.chk_frames)
        act.addStretch(1)
        self.btn_render = QPushButton('Render selected capture')
        self.btn_render.clicked.connect(self.start_render)
        act.addWidget(self.btn_render)
        rv.addLayout(act)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        rv.addWidget(self.progress)

        self.log_edit = QTextEdit()
        self.log_edit.setReadOnly(True)
        self.log_edit.setMaximumHeight(110)
        self.log_edit.setFont(QFont('monospace', 10))
        rv.addWidget(self.log_edit)

        # Preview
        prev = QGroupBox('4. Final image')
        pv = QVBoxLayout(prev)
        self.preview = QLabel('Select a capture and click Render.')
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setMinimumHeight(260)
        self.preview.setStyleSheet('background: #181818; color: #999;')
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.preview)
        pv.addWidget(scroll, 1)
        prow = QHBoxLayout()
        self.btn_open = QPushButton('Open full image')
        self.btn_open.clicked.connect(self.open_last_result)
        self.btn_folder = QPushButton('Show output folder')
        self.btn_folder.clicked.connect(self.open_output_folder)
        prow.addWidget(self.btn_open)
        prow.addWidget(self.btn_folder)
        prow.addStretch(1)
        pv.addLayout(prow)
        rv.addWidget(prev, 1)

        self.mode_changed()
        self.collage_option_changed()

    # ---------------- UI helpers ----------------

    def log(self, text):
        self.log_edit.append(text)

    def mode_changed(self):
        st = self.radio_stitch.isChecked()
        self.stitch_opts.setVisible(st)
        self.collage_opts.setVisible(not st)

    def collage_option_changed(self):
        if self.rb_col_template.isChecked():
            self.chk_auto.setEnabled(False)
            self.cmb_rscale.setCurrentText('50%')
        else:
            self.chk_auto.setEnabled(True)
            self.cmb_rscale.setCurrentText('100%')

    def set_root(self):
        p = self.root_edit.text().strip()
        if p:
            p = os.path.abspath(os.path.expanduser(p))
            if os.path.isdir(p):
                self.root = p
                self.root_edit.setText(self.root)
                self.save_settings_now()
                self.refresh_library()

    def choose_root(self):
        p = QFileDialog.getExistingDirectory(self, 'Choose Panono library folder', self.root)
        if p:
            self.root_edit.setText(p)
            self.set_root()

    def _capture_dir(self, e=None):
        sid = (e.get('short_id') or short_id(e.get('upf',''))) if e else None
        if e and e.get('folder'):
            return e['folder']
        if sid:
            return os.path.join(self.root, sid)
        return self.root

    def default_output_dir(self, e=None):
        return os.path.join(self._capture_dir(e), 'outputs')

    def save_settings_now(self):
        self.settings['root'] = self.root
        self.settings['output_dir'] = self.output_edit.text().strip()
        self.settings['output_custom'] = self.output_custom
        save_settings(self.settings)

    def _mark_output_custom(self):
        self.output_custom = True
        self.save_settings_now()

    def reset_output_dir(self):
        row = self.library_list.currentRow()
        e = self.imports[row] if 0 <= row < len(self.imports) else None
        self.output_edit.setText(self.default_output_dir(e))
        self.output_custom = False
        self.save_settings_now()

    def choose_output_dir(self):
        start = self.output_edit.text().strip() or self.root
        p = QFileDialog.getExistingDirectory(self, 'Choose output folder', start)
        if p:
            self.output_edit.setText(p)
            self.output_custom = True
            self.save_settings_now()

    def choose_template(self):
        p, _ = QFileDialog.getOpenFileName(self, 'Choose layout JSON',
                                           os.path.dirname(self.template_edit.text() or self.root),
                                           'Layout JSON (*.json)')
        if p:
            self.template_edit.setText(p)

    def make_template_from_xcf(self):
        row = self.library_list.currentRow()
        e = self.imports[row] if 0 <= row < len(self.imports) else None
        if not e:
            QMessageBox.information(self, 'Template', 'Select a capture in the library first (the template is recovered against that capture\'s frames).')
            return
        start = self.default_output_dir(e)
        xcf_path, _ = QFileDialog.getOpenFileName(self, 'Pick tweaked XCF to use as template source',
                                                  start, 'GIMP XCF (*.xcf)')
        if not xcf_path:
            return
        capture_dir = self._capture_dir(e)
        frames_dir = os.path.join(capture_dir, 'frames')
        if not os.path.isdir(frames_dir):
            # export frames first (fast enough, also useful)
            os.makedirs(frames_dir, exist_ok=True)
        default_json = os.path.join(capture_dir, f'layout_from_xcf_{e.get("short_id","capture")}.json')
        out_json, _ = QFileDialog.getSaveFileName(self, 'Save recovered layout JSON as',
                                                  default_json, 'Layout JSON (*.json)')
        if not out_json:
            return
        self._start_worker(lambda w: self._run_recover_template(w, e, xcf_path, frames_dir, out_json))

    def _run_recover_template(self, w, e, xcf_path, frames_dir, out_json):
        try:
            upf = e['upf']
            if not os.path.isdir(frames_dir) or not any(n.startswith('cam') and n.endswith('.jpg') for n in os.listdir(frames_dir)):
                w.log.emit('Exporting raw frames needed to recover template...')
                export_raw_frames(upf, frames_dir, progress=lambda i,n: w.progress.emit(i,n))
            w.log.emit(f'Recovering layout from tweaked XCF: {xcf_path}')
            from .xcfguide import recover_from_xcf
            recover_from_xcf(xcf_path, frames_dir, out_json, progress=lambda s: w.log.emit('  '+s))
            w.ok.emit({'kind':'template', 'path': out_json, 'entry': e})
        except Exception as ex:
            w.failed.emit(f'{ex}\n{traceback.format_exc()}')

    def refresh_library(self, select_upf=None):
        selected_upf = select_upf
        if selected_upf is None:
            row = self.library_list.currentRow()
            if 0 <= row < len(self.imports):
                selected_upf = self.imports[row].get('upf')
        self.imports = importer.list_imports(self.root)
        self.library_list.blockSignals(True)
        self.library_list.clear()
        target_row = 0
        for i, e in enumerate(self.imports):
            dt = e['meta'].get('imported_at', '')
            dt = dt[:16].replace('T', ' ') if dt else ''
            camt = e['meta'].get('camera_iso_time', '') or ''
            label = f'{e["short_id"]}  ·  {dt or "flat file"}  ·  {len(e["outputs"])} outputs'
            if camt:
                label += f'  ·  camera {camt[:16]}'
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, e)
            self.library_list.addItem(item)
            if selected_upf and e.get('upf') == selected_upf:
                target_row = i
        self.library_list.blockSignals(False)
        if self.library_list.count():
            self.library_list.setCurrentRow(target_row)
        else:
            self.preview.setText('No captures in library yet. Import UPFs above.')

    def library_selected(self, row):
        if row < 0 or row >= len(self.imports):
            return
        e = self.imports[row]
        self.log(f'Selected capture {e["short_id"]}: {e["upf"]}')
        if not self.output_custom or not self.output_edit.text().strip():
            self.output_edit.setText(self.default_output_dir(e))
            self.output_custom = False
        if e['outputs']:
            self.show_preview(e['outputs'][-1])
        else:
            self.preview.setText(f'Capture {e["short_id"]}\n(No output yet)')

    def show_preview(self, path):
        if not path or not os.path.isfile(path):
            self.preview.setText(f'No image to preview:\n{path}')
            return
        # QImageReader caches file info; clear it and read fresh bytes so re-rendered
        # files with the same path (or rapid successive renders) show the new image.
        reader = QImageReader(path)
        reader.setAutoTransform(True)
        sz = reader.size()
        if sz.isValid() and (sz.width() > 1600 or sz.height() > 1000):
            sz.scale(QSize(1600, 1000), Qt.KeepAspectRatio)
            reader.setScaledSize(sz)
        img = reader.read()
        if img.isNull():
            pix = QPixmap(path)
            if pix.isNull():
                self.preview.setText(f'Could not preview {path}')
                return
            self.preview.setPixmap(pix)
        else:
            self.preview.setPixmap(QPixmap.fromImage(img))
        self.preview.setToolTip(path)
        self.log(f'Preview: {path}')

    def refresh_device(self, silent=False):
        # Scan in worker thread to avoid "not responding" UI freeze.
        self._start_worker(lambda w: self._run_scan(w, silent=silent))

    def add_local(self):
        paths, _ = QFileDialog.getOpenFileNames(self, 'Select Panono .upf files',
                                                self.root, 'Panono UPF (*.upf)')
        for p in paths:
            self.local_entries.append({
                'path': p, 'name': os.path.basename(p),
                'size': os.path.getsize(p), 'short_id': short_id(p),
                'source': 'local'})
        self._fill_table()

    def _fill_table(self):
        existing = importer.existing_upf_names(self.root)
        # preserve user's check states across refresh
        prev = {}
        for row in range(self.upf_table.rowCount()):
            it = self.upf_table.item(row, 0)
            if it:
                e = it.data(Qt.UserRole) or {}
                key = e.get('path') or e.get('name')
                if key:
                    prev[key] = (it.checkState() == Qt.Checked)
        entries = self.device_entries + self.local_entries
        self.upf_table.blockSignals(True)
        self.upf_table.setRowCount(0)
        for e in entries:
            row = self.upf_table.rowCount()
            self.upf_table.insertRow(row)
            c0 = QTableWidgetItem()
            c0.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            key = e.get('path') or e.get('name')
            if key in prev:
                checked = prev[key]
            else:
                checked = False  # default unchecked; user picks what to import
            c0.setCheckState(Qt.Checked if checked else Qt.Unchecked)
            self.upf_table.setItem(row, 0, c0)
            self.upf_table.setItem(row, 1, QTableWidgetItem(e['short_id']))
            self.upf_table.setItem(row, 2, QTableWidgetItem(human_size(e['size'])))
            already = e['name'] in existing
            self.upf_table.setItem(row, 3, QTableWidgetItem(
                ('Already in library' if already else 'New') + ' · ' + e['source']))
            for c in range(4):
                self.upf_table.item(row, c).setData(Qt.UserRole, e)
        self.upf_table.blockSignals(False)
        if self.upf_table.rowCount() and self.upf_table.currentRow() < 0:
            self.upf_table.selectRow(0)

    def selected_upf_entry(self):
        row = self.upf_table.currentRow()
        if row < 0:
            return None
        item = self.upf_table.item(row, 0)
        return item.data(Qt.UserRole) if item else None

    def on_upf_selection(self):
        e = self.selected_upf_entry()
        if not e:
            return
        cached = self.preview_cache.get(e.get('path'))
        if cached:
            self._set_upf_preview(e, cached)
            return
        cam = e.get('camera_iso_time')
        extra = f"  |  Camera time: {cam}" if cam else ""
        self.upf_preview_info.setText(
            f"{e.get('name','')}  |  {human_size(e.get('size',0))}  |  {e.get('source','')}{extra}\n"
            "Filename is an opaque camera ID (not capture time). Click 'Preview selected UPF' to load camera time and frame previews.")
        self._clear_preview_strip()
        lbl = QLabel("No preview loaded")
        lbl.setStyleSheet('color:#777;')
        self.preview_strip_layout.addWidget(lbl)
        self.preview_strip_layout.addStretch(1)

    def _clear_preview_strip(self):
        while self.preview_strip_layout.count():
            item = self.preview_strip_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

    def _preview_cam_ids(self, all_cams=False):
        if all_cams:
            return list(range(1, 37))
        ids = []
        for sb in self.preview_cam_edits:
            try:
                v = int(sb.currentText())
            except Exception:
                continue
            if 1 <= v <= 36 and v not in ids:
                ids.append(v)
        return ids or [1,5,9,13,19,25,31,36]



    def _set_upf_preview(self, e, data):
        text = (f"{e.get('name','')}  |  {human_size(e.get('size',0))}  |  {e.get('source','')}\n"
                f"Camera time (inside UPF): {data.get('camera_iso_time') or 'unknown'}  ·  {data.get('camera_count',36)} cameras")
        self.upf_preview_info.setText(text)
        self._clear_preview_strip()
        frames = data.get('frames') or []
        if not frames:
            lbl = QLabel('No frame preview available.')
            lbl.setStyleSheet('color:#888;')
            self.preview_strip_layout.addWidget(lbl)
            self.preview_strip_layout.addStretch(1)
            return
        for fr in frames:
            box = QWidget()
            vl = QVBoxLayout(box)
            vl.setContentsMargins(0,0,0,0)
            vl.setSpacing(2)
            img = QLabel()
            pix = fr.get('pixmap')
            if pix is not None and not pix.isNull():
                img.setPixmap(pix)
            img.setFixedSize(180, 135)
            img.setAlignment(Qt.AlignCenter)
            img.setStyleSheet('background:#111; border:1px solid #333;')
            cap = QLabel(fr.get('label',''))
            cap.setAlignment(Qt.AlignCenter)
            cap.setStyleSheet('color:#aaa; font-size:10px;')
            vl.addWidget(img)
            vl.addWidget(cap)
            self.preview_strip_layout.addWidget(box)
        self.preview_strip_layout.addStretch(1)

    def preview_selected_upf(self, force=False, all_cams=False):
        e = self.selected_upf_entry()
        if not e:
            QMessageBox.information(self, 'Preview', 'Select a UPF from the list first.')
            return
        cam_ids = self._preview_cam_ids(all_cams=all_cams)
        cache_key = (e.get('path'), tuple(cam_ids))
        cached = self.preview_cache.get(cache_key)
        if cached and not force:
            self._set_upf_preview(e, cached)
            return
        self._start_worker(lambda w: self._run_preview_upf(w, e, cam_ids))

    def delete_selected_upf(self):
        e = self.selected_upf_entry()
        if not e:
            QMessageBox.information(self, 'Delete', 'Select a UPF from the list first.')
            return
        path = e.get('path')
        name = e.get('name') or path
        src = e.get('source', '')
        existing = importer.existing_upf_names(self.root)
        already = e.get('name') in existing
        warn = ''
        if not already:
            warn = ('\n\nWARNING: this UPF does not appear to be imported into the library yet.\n'
                    'Deleting it from the camera will permanently remove it.')
        else:
            warn = '\n\nThis file appears to already exist in your library.'
        where = 'camera (MTP)' if (src == 'mtp' or '/gvfs/' in path) else 'local disk'
        msg = f"Delete this UPF from {where}?\n\n{name}\n{human_size(e.get('size',0))}{warn}"
        r = QMessageBox.warning(self, 'Confirm delete', msg,
                               QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r != QMessageBox.Yes:
            return
        # extra confirmation for non-imported camera files
        if not already and (src == 'mtp' or '/gvfs/' in path):
            r2 = QMessageBox.warning(self, 'Really delete?',
                f"Final confirmation: permanently delete {name} from the camera?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r2 != QMessageBox.Yes:
                return
        self._start_worker(lambda w: self._run_delete_upf(w, e))

    def _run_delete_upf(self, w, e):
        try:
            path = e['path']
            w.log.emit(f'Deleting {e.get("name","")} ...')
            importer.delete_upf(path)
            self.preview_cache.pop(path, None)
            w.ok.emit({'kind': 'delete', 'entry': e, 'names': [e.get('name','')]})
        except Exception as ex:
            w.failed.emit(f'{ex}\n{traceback.format_exc()}')

    def checked_upf_entries(self):
        out = []
        for row in range(self.upf_table.rowCount()):
            item = self.upf_table.item(row, 0)
            if item and item.checkState() == Qt.Checked:
                e = item.data(Qt.UserRole)
                if e:
                    out.append(e)
        return out

    def delete_checked_upfs(self):
        entries = self.checked_upf_entries()
        if not entries:
            QMessageBox.information(self, 'Delete', 'Check at least one UPF to delete.')
            return
        existing = importer.existing_upf_names(self.root)
        not_imported = [e for e in entries if e.get('name') not in existing]
        names = '\n'.join(f"- {e.get('name')} ({human_size(e.get('size',0))}, {e.get('source','')})" for e in entries[:12])
        more = '' if len(entries) <= 12 else f"\n... and {len(entries)-12} more"
        warn = ''
        if not_imported:
            warn = (f"\n\nWARNING: {len(not_imported)} checked file(s) are NOT marked as already imported. "
                    "Deleting them may permanently lose data.")
        msg = f"Delete {len(entries)} checked UPF(s)?\n\n{names}{more}{warn}"
        r = QMessageBox.warning(self, 'Confirm delete checked', msg,
                               QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r != QMessageBox.Yes:
            return
        if not_imported:
            r2 = QMessageBox.warning(self, 'Delete non-imported files?',
                f"{len(not_imported)} checked file(s) are not marked imported. Really delete all {len(entries)} checked file(s)?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r2 != QMessageBox.Yes:
                return
        only_imported = [e for e in entries if e.get('name') in existing]
        if not_imported and len(only_imported) != len(entries):
            # offer safer option
            r3 = QMessageBox.question(self, 'Skip non-imported?',
                f"Delete only the {len(only_imported)} checked file(s) that are already imported?",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel, QMessageBox.Yes)
            if r3 == QMessageBox.Cancel:
                return
            if r3 == QMessageBox.Yes:
                entries = only_imported
                if not entries:
                    QMessageBox.information(self, 'Delete', 'No checked files are marked as already imported.')
                    return
        self._start_worker(lambda w: self._run_delete_many(w, entries))

    def _run_delete_many(self, w, entries):
        try:
            deleted = []
            for i, e in enumerate(entries, 1):
                path = e['path']
                w.log.emit(f'Deleting {i}/{len(entries)}: {e.get("name","")} ...')
                importer.delete_upf(path)
                self.preview_cache.pop(path, None)
                deleted.append(e.get('name',''))
            w.ok.emit({'kind': 'delete', 'names': deleted})
        except Exception as ex:
            w.failed.emit(f'Deleted {len(locals().get("deleted",[]))} before error.\n{ex}\n{traceback.format_exc()}')

    def _run_scan(self, w, silent=False):
        try:
            mount = importer.mount_panono()
            entries = importer.list_mtp_upfs(mount) if mount else []
            w.ok.emit({'kind': 'scan', 'entries': entries, 'mount': mount, 'silent': silent})
        except Exception as ex:
            w.ok.emit({'kind': 'scan', 'entries': [], 'mount': None, 'silent': silent, 'error': str(ex)})

    def _run_preview_upf(self, w, e, cam_ids):
        try:
            src = e['path']
            w.log.emit(f'Reading UPF preview: {e.get("name","")} (copying/reading, may take a moment)...')
            local, temp = importer.stage_for_read(src)
            m = manifest(local)
            cam_time = (m.get('imageSets',[{}])[0].get('isoTime') or '').split(',')[0].strip()
            cams = m.get('imageSets',[{}])[0].get('cameras', [])
            frames = []
            try:
                import zipfile, numpy as np
                from .upf import demosaic_simple, load_planes
                by_id = {c.get('id'): c for c in cams}
                picked = []
                for wid in cam_ids:
                    c = by_id.get(wid)
                    if c and c not in picked:
                        picked.append(c)
                for c in cams:
                    if len(picked) >= len(cam_ids):
                        break
                    if c not in picked:
                        picked.append(c)
                picked = picked[:len(cam_ids)]
                black = cams[0].get('blackLevel', 64) if cams else 64
                with zipfile.ZipFile(local) as z:
                    for cam in picked:
                        try:
                            planes = load_planes(z, cam)
                            img = demosaic_simple(planes, black=black)
                            arr = (np.clip(img, 0, 1) * 255).astype(np.uint8)
                            h, w_, _ = arr.shape
                            qimg = QImage(arr.data, w_, h, 3*w_, QImage.Format_RGB888).copy()
                            pix = QPixmap.fromImage(qimg).scaled(QSize(180, 135), Qt.KeepAspectRatio, Qt.SmoothTransformation)
                            frames.append({'label': f"cam {cam.get('id'):02d}", 'pixmap': pix})
                            w.log.emit(f'  preview frame cam {cam.get("id")}')
                        except Exception as pe:
                            w.log.emit(f'  preview cam {cam.get("id")} failed: {pe}')
            except Exception as pe:
                w.log.emit(f'Preview images unavailable: {pe}')
            if temp:
                try: os.remove(local)
                except Exception: pass
            w.ok.emit({'kind':'upf_preview','entry':e,'camera_iso_time':cam_time,'camera_count':len(cams),'frames':frames,'cam_ids':cam_ids})
        except Exception as ex:
            w.failed.emit(f'{ex}\n{traceback.format_exc()}')

    def import_checked(self):
        entries = self.device_entries + self.local_entries
        chosen = []
        for row in range(self.upf_table.rowCount()):
            if self.upf_table.item(row, 0).checkState() == Qt.Checked:
                e = self.upf_table.item(row, 0).data(Qt.UserRole)
                if e:
                    chosen.append(e)
        if not chosen:
            QMessageBox.information(self, 'Import', 'Check at least one UPF to import.')
            return
        self._start_worker(self.worker_method_import(chosen))

    def worker_method_import(self, chosen):
        set_time = self.chk_set_time.isChecked()
        def fn(w):
            w.run_import(chosen, self.root, set_time=set_time)
        return fn

    # ---------------- Worker thread ----------------

    def _start_worker(self, fn):
        if self.busy:
            return
        self.busy = True
        self.btn_render.setEnabled(False)
        self.btn_import.setEnabled(False)
        self.btn_refresh.setEnabled(False)
        self.progress.show()
        self.progress.setRange(0, 0)
        import threading
        self.worker = Worker()
        # Qt signals are thread-safe; use a plain thread to avoid QThread affinity issues.
        self.worker.log.connect(self.log)
        self.worker.progress.connect(self.on_progress)
        self.worker.ok.connect(self.on_ok)
        self.worker.failed.connect(self.on_failed)
        self._thread = threading.Thread(target=lambda: fn(self.worker), daemon=True)
        self._thread.start()

    def on_progress(self, cur, total):
        if total > 0:
            self.progress.setRange(0, total)
            self.progress.setValue(cur)
        else:
            self.progress.setRange(0, 0)

    def _stop_worker(self):
        self._thread = None
        self.worker = None
        self.busy = False
        self.btn_render.setEnabled(True)
        self.btn_import.setEnabled(True)
        self.btn_refresh.setEnabled(True)
        self.progress.hide()

    def on_ok(self, result):
        self.last_result = result
        self._stop_worker()
        if result['kind'] == 'import':
            self.local_entries = []
            self.log(f'Imported {len(result["folders"])} capture(s).')
            self.refresh_library()
            self.refresh_device(silent=True)
        elif result['kind'] == 'upf_preview':
            e = result.get('entry', {})
            e['camera_iso_time'] = result.get('camera_iso_time')
            cache_key = (e.get('path'), tuple(result.get('cam_ids') or []))
            self.preview_cache[cache_key] = result
            # also store last as generic for selection text? keep simple
            self._set_upf_preview(e, result)
            self.log(f"Camera time: {result.get('camera_iso_time') or 'unknown'}")
        elif result['kind'] == 'delete':
            names = result.get('names') or [ (result.get('entry') or {}).get('name','') ]
            self.local_entries = [e for e in self.local_entries if e.get('name') not in set(names)]
            self._clear_preview_strip()
            self.upf_preview_info.setText(f'Deleted {len(names)} UPF(s).')
            self.log(f'Deleted {len(names)} UPF(s).')
            self.refresh_device(silent=True)
            QMessageBox.information(self, 'Deleted', 'Deleted:\n' + '\n'.join(names[:12]) + ('' if len(names)<=12 else f'\n... and {len(names)-12} more'))
        elif result['kind'] == 'scan':
            self.device_entries = result.get('entries', [])
            self._fill_table()
            if result.get('error'):
                self.log(f'Camera scan error: {result["error"]}')
            elif not result.get('silent'):
                if result.get('mount'):
                    self.log(f'Found {len(self.device_entries)} UPFs on camera.')
                else:
                    self.log('Panono not found over USB-MTP. You can still add local .upf files.')
        elif result['kind'] == 'template':
            path = result['path']
            self.template_edit.setText(path)
            self.log(f'Template JSON saved: {path}')
            QMessageBox.information(self, 'Template saved', f'Recovered layout JSON:\n{path}\n\nIt is now selected as the collage template.')
        else:
            self.show_preview(result['path'])
            # Keep showing the just-rendered image; refresh library list without reselecting old output.
            row = self.library_list.currentRow()
            selected_upf = self.imports[row].get('upf') if 0 <= row < len(self.imports) else None
            self.refresh_library(select_upf=selected_upf)
            self.show_preview(result['path'])
            QMessageBox.information(self, 'Done', f'Saved:\n{result["path"]}')

    def on_failed(self, msg):
        self.log('ERROR: ' + msg)
        self._stop_worker()
        QMessageBox.critical(self, 'Error', msg[:600])

    def start_render(self):
        row = self.library_list.currentRow()
        if row < 0 or row >= len(self.imports):
            QMessageBox.information(self, 'Render', 'Select a capture from the library first.')
            return
        e = self.imports[row]
        output_dir = self.output_edit.text().strip() or self.default_output_dir(e)
        cfg = dict(
            upf=e['upf'], folder=e['folder'], root=self.root,
            output_dir=output_dir,
            export_frames=self.chk_frames.isChecked(),
            mode='stitch' if self.radio_stitch.isChecked() else 'collage',
            blend=self.cmb_blend.currentText(),
            projection=self.cmb_projection.currentText(),
            max_lat=self.spin_maxlat.value(),
            stitch_width=int(self.spin_stitch_w.currentText()),
            exposure=self.spin_exposure.value(),
            fov=self.spin_fov.value(),
            yaw=self.spin_yaw.value(), pitch=self.spin_pitch.value(),
            roll=self.spin_roll.value(),
            auto_orient=self.chk_auto.isChecked(),
            cutout_scale=self.spin_scale.value(),
            render_scale=int(self.cmb_rscale.currentText().rstrip('%')) / 100.0,
            template_path=self.template_edit.text().strip(),
            export_xcf=bool(self.chk_xcf.isChecked()),
        )
        if cfg['mode'] == 'collage':
            cfg['collage_mode'] = self.collage_group.checkedButton().property('mode_key')
        if not os.path.isfile(cfg['upf']):
            QMessageBox.warning(self, 'Render', 'UPF file not found: ' + cfg['upf'])
            return
        self.log('=' * 60)
        self.log(f'Rendering {e["short_id"]} ({cfg["mode"]})')
        self._start_worker(lambda w: w.run_render(cfg))

    def open_last_result(self):
        row = self.library_list.currentRow()
        path = None
        if self.last_result and self.last_result.get('kind') == 'render':
            path = self.last_result['path']
        elif 0 <= row < len(self.imports) and self.imports[row]['outputs']:
            path = self.imports[row]['outputs'][-1]
        if path and os.path.isfile(path):
            subprocess.Popen(['xdg-open', path])
        else:
            QMessageBox.information(self, 'Open', 'Render an image first.')

    def open_output_folder(self):
        folder = self.output_edit.text().strip()
        if not folder:
            row = self.library_list.currentRow()
            e = self.imports[row] if 0 <= row < len(self.imports) else None
            folder = self.default_output_dir(e)
        os.makedirs(folder, exist_ok=True)
        subprocess.Popen(['xdg-open', folder])


def main():
    app = QApplication(sys.argv)
    app.setApplicationName('Panono Stitcher')
    app.setDesktopFileName('PanonoStitcher')
    if os.path.exists(ICON_PATH):
        app.setWindowIcon(QIcon(ICON_PATH))
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == '__main__':
    main()
