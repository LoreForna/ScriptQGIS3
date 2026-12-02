# -*- coding: utf-8 -*-
"""
draw_bbox_clip_dtm_v2.py
========================
Da incollare/eseguire nella Console Python di QGIS.
Apre una piccola finestra in cui si sceglie:
  - l'URL del DTM remoto (preset modificabili o URL libero, con pulsante "Verifica");
  - la cartella di output e il nome del file.
Premendo "Disegna rettangolo" si traccia una bbox sul canvas; al rilascio il
ritaglio parte in un QgsTask (QGIS resta utilizzabile, l'avanzamento compare
nella barra delle attivita' in basso a destra e si puo' annullare).
Il DTM viene letto via GDAL /vsicurl/: con un COG si scaricano solo i tile
che coprono l'area.
"""

import os

from qgis.core import (
    Qgis, QgsApplication, QgsTask, QgsSettings,
    QgsRectangle, QgsPointXY, QgsWkbTypes, QgsProject, QgsRasterLayer,
    QgsCoordinateReferenceSystem, QgsCoordinateTransform,
)
from qgis.gui import QgsMapTool, QgsRubberBand
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QFormLayout, QComboBox, QLineEdit,
    QPushButton, QToolButton, QCheckBox, QFileDialog, QLabel, QMessageBox,
)
from qgis.utils import iface
from osgeo import gdal

# ============================ CONFIGURAZIONE ============================
# Preset proposti nel menu a tendina (il campo resta comunque modificabile).
DTM_PRESETS = [
    ("HR-DTM 5 m – COG 2026-10-30 (Zenodo 24009736)",
     "https://zenodo.org/records/24009736/files/HRDM5m_20261030_cog.tif?download=1"),
    ("HR-DTM 5 m (Zenodo 18872933)",
     "https://zenodo.org/records/18872933/files/HRDTM5m"),
]
DEFAULT_OUT_DIR = os.path.expanduser("~/dtm_clip")
DEFAULT_FILENAME = "dtm_aoi.tif"
SETTINGS_PREFIX = "draw_bbox_clip_dtm/"   # i valori scelti vengono ricordati
TITLE = "Ritaglio DTM"
# =======================================================================

# Opzioni di rete per /vsicurl/
gdal.SetConfigOption("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
gdal.SetConfigOption("GDAL_HTTP_MULTIPLEX", "YES")
gdal.SetConfigOption("GDAL_HTTP_MERGE_CONSECUTIVE_RANGES", "YES")
gdal.SetConfigOption("GDAL_HTTP_MAX_RETRY", "3")      # Zenodo puo' rispondere 429
gdal.SetConfigOption("GDAL_HTTP_RETRY_DELAY", "2")
gdal.SetConfigOption("VSI_CACHE", "TRUE")


# --------------------------------------------------------------------------
# Task di ritaglio (gira in un thread separato)
# --------------------------------------------------------------------------
class ClipDtmTask(QgsTask):

    def __init__(self, url, rect_canvas, canvas_crs, transform_context,
                 out_path, on_done=None):
        super().__init__("Ritaglio DTM → " + os.path.basename(out_path),
                         QgsTask.CanCancel)
        self.vsi_path = "/vsicurl/" + url
        self.rect_canvas = QgsRectangle(rect_canvas)
        self.canvas_crs = QgsCoordinateReferenceSystem(canvas_crs)
        self.transform_context = transform_context
        self.out_path = out_path
        self.on_done = on_done
        self.error = None
        self.size_mb = 0.0

    def _gdal_progress(self, complete, message, data):
        self.setProgress(complete * 100.0)
        return 0 if self.isCanceled() else 1   # 0 = GDAL interrompe

    def _remove_partial(self):
        try:
            if os.path.exists(self.out_path):
                os.remove(self.out_path)
        except OSError:
            pass

    def run(self):
        try:
            # 1. Header del raster remoto: CRS, estensione, tipo di dato
            ds = gdal.Open(self.vsi_path)
            if ds is None:
                raise RuntimeError("impossibile aprire il raster remoto ({})".format(
                    gdal.GetLastErrorMsg() or "nessun dettaglio"))
            raster_crs = QgsCoordinateReferenceSystem.fromWkt(ds.GetProjection())
            gt = ds.GetGeoTransform()
            raster_extent = QgsRectangle(
                gt[0], gt[3] + gt[5] * ds.RasterYSize,
                gt[0] + gt[1] * ds.RasterXSize, gt[3])
            raster_extent.normalize()
            dtype = gdal.GetDataTypeName(ds.GetRasterBand(1).DataType).lower()
            ds = None
            if not raster_crs.isValid():
                raise RuntimeError("il raster remoto non ha un CRS valido")

            # 2. Bbox nel CRS del raster, limitata all'estensione del DTM
            if self.canvas_crs != raster_crs:
                xform = QgsCoordinateTransform(self.canvas_crs, raster_crs,
                                               self.transform_context)
                rect = xform.transformBoundingBox(self.rect_canvas)
            else:
                rect = QgsRectangle(self.rect_canvas)
            rect = rect.intersect(raster_extent)
            if rect.isEmpty():
                raise RuntimeError("il rettangolo disegnato non interseca il DTM")

            if self.isCanceled():
                return False

            # 3. Ritaglio
            os.makedirs(os.path.dirname(self.out_path), exist_ok=True)
            if os.path.exists(self.out_path):
                os.remove(self.out_path)
            predictor = "3" if dtype.startswith("float") else "2"
            out = gdal.Translate(
                self.out_path, self.vsi_path,
                projWin=[rect.xMinimum(), rect.yMaximum(),
                         rect.xMaximum(), rect.yMinimum()],
                creationOptions=["COMPRESS=DEFLATE", "PREDICTOR=" + predictor,
                                 "TILED=YES", "BIGTIFF=IF_SAFER"],
                callback=self._gdal_progress,
            )
            if self.isCanceled():
                out = None
                self._remove_partial()
                return False
            if out is None:
                raise RuntimeError(gdal.GetLastErrorMsg() or "gdal.Translate ha fallito")
            out = None   # chiude e scrive su disco

            self.size_mb = os.path.getsize(self.out_path) / 1e6
            return True

        except Exception as e:
            self.error = str(e)
            self._remove_partial()
            return False

    def finished(self, result):
        # Eseguito nel thread principale: qui si puo' toccare progetto e interfaccia
        bar = iface.messageBar()
        if result:
            name = os.path.splitext(os.path.basename(self.out_path))[0]
            layer = QgsRasterLayer(self.out_path, name)
            if layer.isValid():
                QgsProject.instance().addMapLayer(layer)
                msg = "Fatto: {} ({:.1f} MB)".format(self.out_path, self.size_mb)
                bar.pushMessage(TITLE, msg, Qgis.Success, 8)
            else:
                msg = "Il file creato non e' un layer valido: " + self.out_path
                bar.pushMessage(TITLE, msg, Qgis.Critical, 0)
        elif self.isCanceled():
            msg = "Ritaglio annullato."
            bar.pushMessage(TITLE, msg, Qgis.Info, 5)
        else:
            msg = "Errore: " + (self.error or "sconosciuto")
            bar.pushMessage(TITLE, msg, Qgis.Critical, 0)
        print("[{}] {}".format(TITLE, msg))
        if self.on_done:
            self.on_done(msg)


# --------------------------------------------------------------------------
# Verifica dell'URL (anche questa in background)
# --------------------------------------------------------------------------
def _probe_url(task, url):
    ds = gdal.Open("/vsicurl/" + url)
    if ds is None:
        raise RuntimeError(gdal.GetLastErrorMsg() or "impossibile aprire il file")
    band = ds.GetRasterBand(1)
    srs = ds.GetSpatialRef()
    epsg = srs.GetAuthorityCode(None) if srs else None
    bx, by = band.GetBlockSize()
    layout = ds.GetMetadataItem("LAYOUT", "IMAGE_STRUCTURE")
    info = ("OK – {}×{} px, pixel {:g}, {}, {}, blocchi {}×{}, overview: {}, COG: {}".format(
        ds.RasterXSize, ds.RasterYSize, abs(ds.GetGeoTransform()[1]),
        "EPSG:" + epsg if epsg else "CRS senza codice EPSG",
        gdal.GetDataTypeName(band.DataType), bx, by,
        band.GetOverviewCount(),
        "sì" if layout == "COG" else "non dichiarato"))
    ds = None
    return info


# --------------------------------------------------------------------------
# Strumento di disegno del rettangolo
# --------------------------------------------------------------------------
class RectangleTool(QgsMapTool):

    def __init__(self, canvas, on_rectangle, on_cancel):
        super().__init__(canvas)
        self.canvas = canvas
        self.on_rectangle = on_rectangle
        self.on_cancel = on_cancel
        self.rubber = QgsRubberBand(canvas, QgsWkbTypes.PolygonGeometry)
        self.rubber.setColor(QColor(193, 36, 24, 60))
        self.rubber.setStrokeColor(QColor(193, 36, 24))
        self.rubber.setWidth(2)
        self.start_point = None
        self.dragging = False

    def _draw_rect(self, p1, p2):
        r = QgsRectangle(p1, p2)
        self.rubber.reset(QgsWkbTypes.PolygonGeometry)
        corners = [QgsPointXY(r.xMinimum(), r.yMinimum()),
                   QgsPointXY(r.xMaximum(), r.yMinimum()),
                   QgsPointXY(r.xMaximum(), r.yMaximum()),
                   QgsPointXY(r.xMinimum(), r.yMaximum())]
        for i, pt in enumerate(corners):
            self.rubber.addPoint(pt, i == len(corners) - 1)
        self.rubber.show()

    def canvasPressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        self.start_point = self.toMapCoordinates(event.pos())
        self.dragging = True

    def canvasMoveEvent(self, event):
        if self.dragging and self.start_point is not None:
            self._draw_rect(self.start_point, self.toMapCoordinates(event.pos()))

    def canvasReleaseEvent(self, event):
        if not self.dragging or event.button() != Qt.LeftButton:
            return
        self.dragging = False
        rect = QgsRectangle(self.start_point, self.toMapCoordinates(event.pos()))
        rect.normalize()
        self.rubber.reset(QgsWkbTypes.PolygonGeometry)
        if rect.width() == 0 or rect.height() == 0:
            print("[{}] Rettangolo nullo: riprova trascinando il mouse.".format(TITLE))
            return
        self.on_rectangle(rect, self.canvas.mapSettings().destinationCrs())

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.dragging = False
            self.rubber.reset(QgsWkbTypes.PolygonGeometry)
            self.on_cancel()

    def deactivate(self):
        self.dragging = False
        self.rubber.reset(QgsWkbTypes.PolygonGeometry)
        super().deactivate()


# --------------------------------------------------------------------------
# Finestra di configurazione
# --------------------------------------------------------------------------
class ClipDtmDialog(QDialog):

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(TITLE + " da bbox")
        self.setMinimumWidth(600)
        self.canvas = iface.mapCanvas()
        self.tool = RectangleTool(self.canvas, self._on_rectangle, self._on_cancel)
        self.prev_tool = None
        s = QgsSettings()

        # URL
        self.url_combo = QComboBox()
        self.url_combo.setEditable(True)
        self.url_combo.setInsertPolicy(QComboBox.NoInsert)
        for i, (label, url) in enumerate(DTM_PRESETS):
            self.url_combo.addItem(url)
            self.url_combo.setItemData(i, label, Qt.ToolTipRole)
        self.url_combo.setEditText(s.value(SETTINGS_PREFIX + "url", DTM_PRESETS[0][1]))
        self.btn_probe = QPushButton("Verifica")
        self.btn_probe.clicked.connect(self._probe)
        url_row = QHBoxLayout()
        url_row.addWidget(self.url_combo, 1)
        url_row.addWidget(self.btn_probe)

        # Cartella di output
        self.dir_edit = QLineEdit(s.value(SETTINGS_PREFIX + "out_dir", DEFAULT_OUT_DIR))
        btn_browse = QToolButton()
        btn_browse.setText("…")
        btn_browse.clicked.connect(self._browse_dir)
        dir_row = QHBoxLayout()
        dir_row.addWidget(self.dir_edit, 1)
        dir_row.addWidget(btn_browse)

        # Nome file
        self.name_edit = QLineEdit(s.value(SETTINGS_PREFIX + "filename", DEFAULT_FILENAME))
        self.chk_overwrite = QCheckBox(
            "Sovrascrivi se il file esiste (altrimenti aggiunge _1, _2, …)")
        self.chk_overwrite.setChecked(
            s.value(SETTINGS_PREFIX + "overwrite", False, type=bool))

        form = QFormLayout()
        form.addRow("URL del DTM:", url_row)
        form.addRow("Cartella di output:", dir_row)
        form.addRow("Nome file:", self.name_edit)
        form.addRow("", self.chk_overwrite)

        self.status = QLabel("Imposta i parametri e premi «Disegna rettangolo».")
        self.status.setWordWrap(True)

        self.btn_draw = QPushButton("Disegna rettangolo")
        self.btn_draw.setDefault(True)
        self.btn_draw.clicked.connect(self._start_drawing)
        btn_close = QPushButton("Chiudi")
        btn_close.clicked.connect(self.close)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.btn_draw)
        buttons.addWidget(btn_close)

        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(self.status)
        lay.addLayout(buttons)

    # ---- utilita' ----
    def _url(self):
        return self.url_combo.currentText().strip()

    def _save_settings(self):
        s = QgsSettings()
        s.setValue(SETTINGS_PREFIX + "url", self._url())
        s.setValue(SETTINGS_PREFIX + "out_dir", self.dir_edit.text().strip())
        s.setValue(SETTINGS_PREFIX + "filename", self.name_edit.text().strip())
        s.setValue(SETTINGS_PREFIX + "overwrite", self.chk_overwrite.isChecked())

    def _resolve_out_path(self):
        folder = os.path.expanduser(self.dir_edit.text().strip() or DEFAULT_OUT_DIR)
        name = self.name_edit.text().strip() or DEFAULT_FILENAME
        if not name.lower().endswith((".tif", ".tiff")):
            name += ".tif"
        path = os.path.abspath(os.path.join(folder, name))
        if not self.chk_overwrite.isChecked():
            base, ext = os.path.splitext(path)
            i = 1
            while os.path.exists(path):
                path = "{}_{}{}".format(base, i, ext)
                i += 1
        return path

    def _unload_layers_using(self, path):
        """Rimuove dal progetto i layer che puntano al file da sovrascrivere."""
        target = os.path.normcase(os.path.abspath(path))
        project = QgsProject.instance()
        for lyr in list(project.mapLayers().values()):
            src = lyr.source().split("|")[0]
            if os.path.normcase(os.path.abspath(src)) == target:
                project.removeMapLayer(lyr.id())

    def _restore_tool(self):
        if self.canvas.mapTool() is self.tool:
            try:
                if self.prev_tool is not None:
                    self.canvas.setMapTool(self.prev_tool)
                else:
                    self.canvas.unsetMapTool(self.tool)
            except RuntimeError:   # lo strumento precedente non esiste piu'
                self.canvas.unsetMapTool(self.tool)

    # ---- azioni ----
    def _browse_dir(self):
        d = QFileDialog.getExistingDirectory(
            self, "Cartella di output",
            os.path.expanduser(self.dir_edit.text().strip() or DEFAULT_OUT_DIR))
        if d:
            self.dir_edit.setText(d)

    def _probe(self):
        url = self._url()
        if not url:
            return
        self.btn_probe.setEnabled(False)
        self.status.setText("Verifica dell'URL in corso…")

        def done(exception, result=None):
            self.btn_probe.setEnabled(True)
            if exception is None and result:
                self.status.setText(result)
            else:
                self.status.setText("URL non valido: {}".format(exception))

        task = QgsTask.fromFunction("Verifica URL DTM", _probe_url,
                                    on_finished=done, url=url)
        _dtm_tasks.append(task)
        QgsApplication.taskManager().addTask(task)

    def _start_drawing(self):
        if not self._url():
            QMessageBox.warning(self, TITLE, "Inserisci l'URL del DTM.")
            return
        self._save_settings()
        if self.canvas.mapTool() is not self.tool:
            self.prev_tool = self.canvas.mapTool()
        self.canvas.setMapTool(self.tool)
        self.canvas.setFocus()
        self.status.setText("Trascina un rettangolo sul canvas (Esc per annullare).")

    def _on_cancel(self):
        self._restore_tool()
        self.status.setText("Disegno annullato.")

    def _on_rectangle(self, rect, canvas_crs):
        self._restore_tool()
        out_path = self._resolve_out_path()
        if self.chk_overwrite.isChecked():
            self._unload_layers_using(out_path)
        task = ClipDtmTask(self._url(), rect, canvas_crs,
                           QgsProject.instance().transformContext(),
                           out_path, on_done=self.status.setText)
        _dtm_tasks.append(task)
        QgsApplication.taskManager().addTask(task)
        self.status.setText("Ritaglio avviato → {}\nAvanzamento nella barra delle "
                            "attività in basso a destra.".format(out_path))

    def closeEvent(self, event):
        self._save_settings()
        self._restore_tool()
        super().closeEvent(event)


# --------------------------------------------------------------------------
# Avvio. I riferimenti globali evitano che Python distrugga finestra e task.
# --------------------------------------------------------------------------
_dtm_tasks = globals().get("_dtm_tasks", [])
try:
    _dtm_dialog.close()
    _dtm_dialog.deleteLater()
except (NameError, RuntimeError):
    pass
_dtm_dialog = ClipDtmDialog(iface.mainWindow())
_dtm_dialog.show()