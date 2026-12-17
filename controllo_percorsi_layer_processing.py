# -*- coding: utf-8 -*-
"""
CONTROLLO percorsi dei layer di un progetto QGIS rispetto a una cartella target.
Versione SCRIPT DI PROCESSING.

INSTALLAZIONE:
  Processing Toolbox -> icona Python -> "Aggiungi script all'ambiente..."
  Lo strumento appare in: Script > Controllo dati > Controllo percorsi layer

FLUSSO D'USO CONSIGLIATO:
  1. Esegui con "Correggi percorsi" DISATTIVATO -> ottieni il report.
  2. Sposta MANUALMENTE i file che vuoi dentro la cartella target.
  3. Riesegui con "Correggi percorsi" ATTIVATO -> lo script ricerca ogni file
     MANCANTE dentro il target e, SOLO se lo trova li', aggiorna il datasource.
     I file che NON hai spostato restano intatti.

Distingue i CSV/TXT CON geometria da quelli SENZA geometria.

CONTROLLI (solo segnalazioni):
  - raggruppamento per file fisico (es. un GeoPackage che alimenta N layer)
  - duplicati e conflitti di nome (rischio sovrascrittura se spostati a mano)
  - percorsi relativi vs assoluti nel progetto

CORREZIONE (opzionale, attivabile da checkbox):
  - aggiorna SOLO i percorsi dei file MANCANTI che vengono ritrovati DENTRO
    la cartella target (ricerca ricorsiva per nome file)
  - se un file compare piu' volte nel target (nome ambiguo) NON tocca nulla
    e lo segnala, per evitare di puntare al file sbagliato
  - preserva i parametri dell'URI (|layername=, ?delimiter=, ecc.)
  - la correzione avviene in postProcessAlgorithm (thread principale) usando la
    tecnica del plugin changeDataSource di E. Ferreguti: verifica del nuovo
    datasource con un "probe layer" (che restituisce l'URI normalizzato che QGIS
    accetta) e applicazione tramite riscrittura dell'XML del layer + reload,
    piu' affidabile di setDataSource() con URI ricostruito a mano
  - aggiorna i datasource NEL PROGETTO IN MEMORIA ma NON salva:
    il salvataggio del progetto resta a tuo carico (Progetto > Salva)

Output:
  - log a video (feedback)
  - report .csv principale (uno stato per layer, con esito correzione)
  - report .csv secondario coi conflitti di nome (se presenti)
"""

import os
import re
import csv
from collections import defaultdict
from qgis.PyQt.QtCore import QCoreApplication
from qgis.PyQt.QtXml import QDomDocument
from qgis.core import (QgsProject,
                       QgsProviderRegistry,
                       QgsMapLayer,
                       QgsVectorLayer,
                       QgsRasterLayer,
                       QgsReadWriteContext,
                       QgsWkbTypes,
                       QgsProcessing,
                       QgsProcessingAlgorithm,
                       QgsProcessingParameterFile,
                       QgsProcessingParameterBoolean,
                       QgsProcessingParameterFileDestination,
                       QgsProcessingOutputString)


PROVIDER_NON_FILE = {"postgres", "wms", "wfs", "wcs", "memory",
                     "arcgisfeatureserver", "arcgismapserver", "vectortile"}


def _normalizza(p):
    if not p:
        return ""
    return os.path.normcase(os.path.abspath(os.path.normpath(p)))


def _decodifica_percorso(layer):
    """Ritorna (percorso_file, provider, uri) usando il decoder del provider.
    Gestisce anche i layer NON VALIDI (broken/MANCANTI), dove dataProvider()
    puo' essere assente: in quel caso si ripiega su providerType()/source()."""
    prov = layer.dataProvider()
    if prov is not None:
        provider = prov.name()
    else:
        # layer non valido: il provider e' comunque noto via providerType()
        try:
            provider = layer.providerType()
        except Exception:
            provider = "n/d"

    # per i layer non validi source() puo' essere vuoto: usiamo publicSource()
    uri = layer.source() or ""
    if not uri:
        try:
            uri = layer.publicSource() or ""
        except Exception:
            uri = ""

    if provider in PROVIDER_NON_FILE:
        return None, provider, uri

    percorso = None
    try:
        parts = QgsProviderRegistry.instance().decodeUri(provider, uri)
        percorso = parts.get("path")
    except Exception:
        percorso = None

    if not percorso:
        p = uri
        if provider == "delimitedtext" and p.lower().startswith("file:"):
            p = p.split("?")[0]
            p = re.sub(r"^file:/{2,}", "", p)
            if re.match(r"^/[A-Za-z]:", p):   # Windows: /C:/... -> C:/...
                p = p[1:]
            percorso = p
        else:
            for sep in ("|", "?"):
                if sep in p:
                    p = p.split(sep)[0]
            percorso = p or None

    return percorso, provider, uri


def _tipo_layer(layer):
    """Etichetta descrittiva, con distinzione geometria per CSV/TXT."""
    prov = layer.dataProvider().name() if layer.dataProvider() else ""
    if layer.type() == QgsMapLayer.RasterLayer:
        return "raster"
    if layer.type() != QgsMapLayer.VectorLayer:
        return layer.__class__.__name__

    ha_geom = layer.geometryType() != QgsWkbTypes.NullGeometry \
        and layer.wkbType() != QgsWkbTypes.NoGeometry

    ext = os.path.splitext(layer.source().split("|")[0].split("?")[0])[1].lower()
    is_delim = prov == "delimitedtext" or ext in (".csv", ".txt")

    if is_delim:
        return "CSV/TXT con geometria" if ha_geom else "CSV/TXT senza geometria (tabella)"
    return "vettoriale con geometria" if ha_geom else "tabella senza geometria"


def _nuovo_uri(provider, vecchio_uri, vecchio_path, nuovo_path):
    """
    Ricostruisce l'URI del layer col nuovo path, preservando i parametri
    (|layername=..., ?delimiter=..., ecc.).

    Strategia primaria: decodeUri -> sostituisci 'path' -> encodeUri.
    E' il metodo affidabile perche' non dipende da come il path e' scritto
    nella stringa URI (case, separatori). Fallback testuale se non disponibile.
    """
    reg = QgsProviderRegistry.instance()
    # 1) via decodeUri/encodeUri (robusto)
    try:
        parts = reg.decodeUri(provider, vecchio_uri)
        if isinstance(parts, dict) and parts.get("path") is not None:
            parts["path"] = nuovo_path
            nuovo = reg.encodeUri(provider, parts)
            if nuovo:
                return nuovo
    except Exception:
        pass

    # 2) fallback testuale: sostituzione diretta del path nell'URI
    if vecchio_path and vecchio_path in vecchio_uri:
        return vecchio_uri.replace(vecchio_path, nuovo_path)
    vp2 = vecchio_path.replace("\\", "/") if vecchio_path else ""
    np2 = nuovo_path.replace("\\", "/")
    if vp2 and vp2 in vecchio_uri:
        return vecchio_uri.replace(vp2, np2)

    # 3) delimitedtext: URI tipo file:///...?params
    if vecchio_uri.lower().startswith("file:"):
        m = re.match(r"^(file:/{2,})(.*?)(\?.*)?$", vecchio_uri)
        if m:
            prefix = m.group(1)
            params = m.group(3) or ""
            np_uri = nuovo_path.replace("\\", "/")
            if re.match(r"^[A-Za-z]:", np_uri):   # Windows: aggiungi lo slash: /C:/...
                np_uri = "/" + np_uri
            return f"{prefix}{np_uri}{params}"

    # 4) ultimo fallback: solo il path
    return nuovo_path


def _cerca_nel_target(basename, target_dir):
    """Ricerca ricorsiva per nome file dentro target_dir.
    Ritorna lista di percorsi trovati (per gestire ambiguita').
    NB: per molte ricerche usare _costruisci_indice_target (piu' veloce)."""
    trovati = []
    bl = basename.lower()
    for root, _dirs, files in os.walk(target_dir):
        for fn in files:
            if fn.lower() == bl:
                trovati.append(os.path.join(root, fn))
    return trovati


def _costruisci_indice_target(target_dir):
    """
    Scansiona UNA sola volta la cartella target e costruisce un indice
    {nome_file_minuscolo: [percorsi...]}. Molto piu' veloce di ripetere
    os.walk per ogni layer da ripuntare (es. 42 layer -> 1 scansione).
    """
    indice = defaultdict(list)
    for root, _dirs, files in os.walk(target_dir):
        for fn in files:
            indice[fn.lower()].append(os.path.join(root, fn))
    return indice


def _verifica_datasource(layer, new_uri):
    """
    Verifica il nuovo datasource creando un layer di prova (probe), come fa il
    plugin changeDataSource. Se valido, ritorna (True, uri_normalizzato); il
    probe restituisce l'URI nella forma ESATTA che QGIS si aspetta, cosa che
    setDataSource con URI ricostruito a mano spesso non accetta.
    Ritorna (False, motivo) se non valido.
    """
    provider = layer.dataProvider().name()
    if layer.type() == QgsMapLayer.VectorLayer:
        probe = QgsVectorLayer(new_uri, "probe", provider)
        if not probe.isValid():
            return False, "sorgente non valida"
        # coerenza tipo di geometria (evita di sostituire punti con poligoni)
        if probe.geometryType() != layer.geometryType():
            return False, "tipo di geometria non corrispondente"
        return True, probe.source()
    else:
        probe = QgsRasterLayer(new_uri, "probe", provider)
        if not probe.isValid():
            return False, "sorgente non valida"
        return True, probe.source()


def _applica_datasource_xml(layer, new_provider, new_datasource):
    """
    Applica il nuovo datasource riscrivendo l'XML del layer e ricaricandolo,
    tecnica del plugin changeDataSource: piu' robusta di setDataSource() perche'
    ricostruisce completamente la definizione del layer preservando stile,
    campi, join, ecc. Funziona in modo affidabile sul thread principale.
    """
    doc = QDomDocument("style")
    el = doc.createElement("maplayer")
    ctx = QgsReadWriteContext()
    layer.writeLayerXml(el, doc, ctx)
    el.firstChildElement("datasource").firstChild().setNodeValue(new_datasource)
    el.firstChildElement("provider").firstChild().setNodeValue(new_provider)
    layer.readLayerXml(el, ctx)
    layer.reload()


class ControlloPercorsiLayer(QgsProcessingAlgorithm):

    CARTELLA_TARGET = "CARTELLA_TARGET"
    CORREGGI = "CORREGGI"
    REPORT_CSV = "REPORT_CSV"
    REPORT_CONFLITTI = "REPORT_CONFLITTI"
    REPORT_CORREZIONE = "REPORT_CORREZIONE"

    def tr(self, string):
        return QCoreApplication.translate("ControlloPercorsiLayer", string)

    def createInstance(self):
        return ControlloPercorsiLayer()

    # NB: NON usiamo FlagNoThreading. L'analisi gira in un thread in background
    # (QGIS resta reattivo). La modifica dei layer viene fatta SOLO in
    # postProcessAlgorithm(), che QGIS chiama comunque sul thread principale a
    # fine esecuzione: e' quindi sicura senza forzare tutto sul main thread,
    # che era la causa del forte rallentamento con molti layer.

    def name(self):
        return "controllo_percorsi_layer"

    def displayName(self):
        return self.tr("Controllo percorsi layer")

    def group(self):
        return self.tr("Controllo dati")

    def groupId(self):
        return "controllo_dati"

    def shortHelpString(self):
        return self.tr(
            "Controlla il percorso di tutti i layer del progetto corrente rispetto "
            "a una cartella target (ricorsiva) e li classifica in DENTRO / FUORI / "
            "MANCANTE / NON_FILE. Distingue i CSV/TXT con e senza geometria.\n\n"
            "Controlli aggiuntivi (solo segnalazioni): raggruppamento per file fisico, "
            "duplicati/conflitti di nome, percorsi relativi vs assoluti.\n\n"
            "OPZIONE 'Correggi percorsi': dopo aver spostato MANUALMENTE i file nel "
            "target, riesegui con questa opzione attiva. Lo script cerca ogni file "
            "MANCANTE dentro il target e aggiorna il datasource SOLO se lo trova li'. "
            "I file non spostati restano intatti. Se un nome e' ambiguo (piu' copie nel "
            "target) non tocca nulla e lo segnala. Le modifiche restano nel progetto in "
            "memoria: il salvataggio resta a tuo carico (Progetto > Salva)."
        )

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterFile(
                self.CARTELLA_TARGET,
                self.tr("Cartella target (deve contenere tutti i dati)"),
                behavior=QgsProcessingParameterFile.Folder
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.CORREGGI,
                self.tr("Ripunta i layer FUORI a file gia' presenti nella cartella target "
                        "(NON copia/sposta file; salvi tu il progetto)"),
                defaultValue=False
            )
        )
        self.addParameter(
            QgsProcessingParameterFileDestination(
                self.REPORT_CSV,
                self.tr("Report CSV (stato per layer)"),
                fileFilter="CSV files (*.csv)",
                optional=True,
                createByDefault=True
            )
        )
        self.addParameter(
            QgsProcessingParameterFileDestination(
                self.REPORT_CONFLITTI,
                self.tr("Report CSV conflitti di nome (sempre generato; "
                        "solo intestazione se non ci sono conflitti)"),
                fileFilter="CSV files (*.csv)",
                optional=True,
                createByDefault=True
            )
        )
        self.addParameter(
            QgsProcessingParameterFileDestination(
                self.REPORT_CORREZIONE,
                self.tr("Report CSV esito correzione (generato solo se la correzione "
                        "e' attiva)"),
                fileFilter="CSV files (*.csv)",
                optional=True,
                createByDefault=True
            )
        )
        self.addOutput(
            QgsProcessingOutputString("RIEPILOGO", self.tr("Riepilogo"))
        )

    def processAlgorithm(self, parameters, context, feedback):
        cartella_target = self.parameterAsFile(parameters, self.CARTELLA_TARGET, context)
        correggi = self.parameterAsBool(parameters, self.CORREGGI, context)
        out_csv = self.parameterAsFileOutput(parameters, self.REPORT_CSV, context)
        out_conflitti = self.parameterAsFileOutput(parameters, self.REPORT_CONFLITTI, context)
        self._out_correzione = self.parameterAsFileOutput(parameters, self.REPORT_CORREZIONE, context)

        target_norm = _normalizza(cartella_target)
        # IMPORTANTE: per poter MODIFICARE i layer visibili in QGIS occorre operare
        # sul progetto REALE (QgsProject.instance()), non su un'eventuale copia che
        # il framework di Processing puo' fornire tramite context.project().
        project = QgsProject.instance()

        # LOG BUFFERIZZATO: con FlagNoThreading ogni pushInfo blocca e ridisegna
        # l'interfaccia; con molti layer diventa lentissimo. Accumuliamo le righe
        # in una lista e le stampiamo in pochi blocchi (flush) invece che una a una.
        _buf = []
        def log(msg=""):
            _buf.append(msg)
        def flush():
            if _buf:
                feedback.pushInfo("\n".join(_buf))
                _buf.clear()

        # righe: [stato, nome, provider, tipo, percorso, percorso_norm, layer, esito_correzione]
        righe = []
        per_file = defaultdict(list)
        per_basename = defaultdict(set)

        diagnostica = feedback.pushInfo  # per diagnostica immediata
        for layer in project.mapLayers().values():
            if feedback.isCanceled():
                break
            nome = layer.name()
            percorso, provider, uri = _decodifica_percorso(layer)
            tipo = _tipo_layer(layer)

            if percorso is None:
                righe.append(["NON_FILE", nome, provider, tipo, uri, None, layer, ""])
                continue

            p_norm = _normalizza(percorso)
            esiste = os.path.exists(percorso)
            valido = layer.isValid()

            # Un layer e' MANCANTE se il file non esiste OPPURE se il layer non e'
            # valido (QGIS non riesce a caricarlo dal percorso salvato). Questo
            # copre i casi in cui il file e' stato spostato/rinominato.
            if not esiste or not valido:
                stato = "MANCANTE"
            elif p_norm == target_norm or p_norm.startswith(target_norm + os.sep):
                stato = "DENTRO"
            else:
                stato = "FUORI"

            # diagnostica per capire eventuali classificazioni inattese
            diagnostica(f"[{stato}] {nome} | provider={provider} | "
                       f"valido={valido} esiste_file={esiste}")
            diagnostica(f"        percorso: {percorso}")

            righe.append([stato, nome, provider, tipo, percorso, p_norm, layer, ""])
            per_file[p_norm].append(nome)
            per_basename[os.path.basename(p_norm)].add(p_norm)

        # ================== CORREZIONE (opzionale) ==================
        # La modifica dei layer va fatta nel thread principale, in
        # postProcessAlgorithm(). Qui raccogliamo solo i dati dei layer da
        # ripuntare: quelli FUORI dalla cartella target (e i MANCANTI). In
        # postProcess si cerca lo stesso file DENTRO il target e, se presente,
        # si ripunta il layer. Nessun file viene copiato o spostato.
        self._correggi = correggi
        self._cartella_target = cartella_target
        self._da_ripuntare = []   # (layer_id, percorso_originale, nome, provider, stato)
        if correggi:
            for r in righe:
                if r[0] in ("FUORI", "MANCANTE"):
                    layer = r[6]
                    # r[2] = provider (risolto anche per layer invalidi)
                    self._da_ripuntare.append((layer.id(), r[4], r[1], r[2], r[0]))
            log("\n" + "#" * 72)
            log("CORREZIONE PERCORSI (ripuntamento a file gia' presenti nel target)")
            log("#" * 72)
            if self._da_ripuntare:
                log(f"  {len(self._da_ripuntare)} layer FUORI/MANCANTI da tentare. "
                    f"Ricerca del file nel target e ripuntamento a fine esecuzione.")
                log("  ! Il progetto NON verra' salvato: salvalo tu (Ctrl+S).")
            else:
                log("  Nessun layer FUORI o MANCANTE: niente da ripuntare.")

        flush()   # feedback progressivo

        # ================== Log classificazione principale ==================
        etich = {
            "DENTRO":   "LAYER DENTRO LA CARTELLA (OK)",
            "FUORI":    "LAYER FUORI DALLA CARTELLA (da sistemare)",
            "MANCANTE": "LAYER CON FILE MANCANTE (percorso rotto)",
            "NON_FILE": "LAYER SENZA FILE (DB / servizi / memoria)",
        }
        log("\n" + "=" * 72)
        log(f"Cartella target: {cartella_target}")
        for stato in ("DENTRO", "FUORI", "MANCANTE", "NON_FILE"):
            sel = [r for r in righe if r[0] == stato]
            log("\n" + "=" * 72)
            log(f"{etich[stato]}  ({len(sel)})")
            log("=" * 72)
            for r in sel:
                st, nome, provider, tipo, perc = r[0], r[1], r[2], r[3], r[4]
                suff = f"   <{r[7]}>" if r[7] else ""
                log(f"  [{provider}] {tipo} — {nome}{suff}")
                log(f"        {perc}")

        # ================== Percorsi relativi vs assoluti ==================
        rel, _ok = project.readEntry("Paths", "/Absolute")
        assoluti = (rel == "true")
        log("\n" + "=" * 72)
        log("PERCORSI DEL PROGETTO")
        log("=" * 72)
        if assoluti:
            log("  ! Il progetto salva i datasource con percorsi ASSOLUTI.")
            log("    Per un archivio portabile conviene RELATIVO: "
                             "Proprieta' progetto > Generale >")
            log("    'Salva percorsi' = Relativo (poi risalva il progetto).")
        else:
            log("  OK: il progetto salva i datasource con percorsi RELATIVI.")

        # ================== Raggruppamento per file fisico ==================
        # ricalcolo aggiornato dopo l'eventuale correzione
        per_file2 = defaultdict(list)
        for r in righe:
            if r[5]:
                per_file2[r[5]].append(r[1])
        condivisi = {p: names for p, names in per_file2.items() if len(names) > 1}
        log("\n" + "=" * 72)
        log(f"FILE FISICI CONDIVISI DA PIU' LAYER  ({len(condivisi)})")
        log("=" * 72)
        if condivisi:
            log("  Spostandone UNO solo sistemi tutti i layer elencati.")
            for p_norm, names in sorted(condivisi.items()):
                log(f"  {os.path.basename(p_norm)} — alimenta {len(names)} layer:")
                log(f"        {p_norm}")
                log(f"        layer: {', '.join(names)}")
        else:
            log("  Nessun file condiviso da piu' layer.")

        # ================== Duplicati e conflitti di nome ==================
        per_basename2 = defaultdict(set)
        for r in righe:
            if r[5]:
                per_basename2[os.path.basename(r[5])].add(r[5])
        conflitti_rows = []
        multi = {b: paths for b, paths in per_basename2.items() if len(paths) > 1}

        dentro_basenames = defaultdict(list)
        for r in righe:
            if r[0] == "DENTRO" and r[5]:
                dentro_basenames[os.path.basename(r[5])].append(r[5])
        rischio = []
        for r in righe:
            if r[0] == "FUORI" and r[5]:
                b = os.path.basename(r[5])
                if b in dentro_basenames:
                    rischio.append((b, r[5], dentro_basenames[b]))

        log("\n" + "=" * 72)
        log("DUPLICATI E CONFLITTI DI NOME")
        log("=" * 72)
        if multi:
            log(f"  Stesso nome file in cartelle diverse ({len(multi)}):")
            for b, paths in sorted(multi.items()):
                log(f"    {b}")
                for p in sorted(paths):
                    log(f"        {p}")
                    conflitti_rows.append(("nome_duplicato", b, p))
        else:
            log("  Nessun nome file duplicato in cartelle diverse.")

        if rischio:
            log(f"\n  ! Rischio sovrascrittura spostando a mano ({len(rischio)}):")
            log("    (un file FUORI ha lo stesso nome di uno gia' DENTRO il target)")
            for b, p_fuori, dentro_list in rischio:
                log(f"    {b}")
                log(f"        FUORI:  {p_fuori}")
                for d in dentro_list:
                    log(f"        DENTRO: {d}")
                conflitti_rows.append(("rischio_sovrascrittura", b, p_fuori))
        else:
            log("\n  Nessun file FUORI in conflitto con nomi gia' dentro il target.")

        # ================== Report CSV principale ==================
        if out_csv:
            os.makedirs(os.path.dirname(out_csv), exist_ok=True)
            with open(out_csv, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["stato", "nome_layer", "provider", "tipo", "percorso",
                           "n_layer_su_stesso_file", "esito_correzione"])
                for r in righe:
                    n_cond = len(per_file2.get(r[5], [])) if r[5] else ""
                    esito = r[7]
                    if not esito and correggi and r[0] == "MANCANTE":
                        esito = "correzione_tentata_vedi_log"
                    w.writerow([r[0], r[1], r[2], r[3], r[4], n_cond, esito])

        # ================== Report CSV conflitti ==================
        # Ora e' un output di default: lo scriviamo sempre. Se non ci sono
        # conflitti conterra' solo l'intestazione.
        if out_conflitti:
            os.makedirs(os.path.dirname(out_conflitti), exist_ok=True)
            with open(out_conflitti, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["tipo_conflitto", "nome_file", "percorso"])
                for r in conflitti_rows:
                    w.writerow(r)

        # ================== Riepilogo ==================
        n = {s: sum(1 for r in righe if r[0] == s)
             for s in ("DENTRO", "FUORI", "MANCANTE", "NON_FILE")}
        totale = len(righe)
        log("\n" + "#" * 72)
        log("# RIEPILOGO ANALISI")
        log("#" * 72)
        log(f"  Layer totali nel progetto: {totale}")
        log(f"  Dentro la cartella target: {n['DENTRO']}")
        log(f"  Fuori dalla cartella:      {n['FUORI']}   <-- da sistemare")
        log(f"  Con file mancante:         {n['MANCANTE']}")
        log(f"  Senza file (DB/servizi):   {n['NON_FILE']}")
        log(f"  ----")
        log(f"  File condivisi da piu' layer: {len(condivisi)}")
        log(f"  Nomi file duplicati:          {len(multi)}")
        log(f"  Rischio sovrascrittura:       {len(rischio)}")
        log(f"  Percorsi del progetto:        {'ASSOLUTI (meglio relativi)' if assoluti else 'relativi (ok)'}")
        if correggi:
            log(f"  ----")
            log(f"  Correzione attiva: {len(self._da_ripuntare)} layer FUORI/MANCANTI "
                f"verranno elaborati (esito nel report piu' sotto).")
        log("")
        if out_csv:
            log(f"  Report analisi (CSV):    {out_csv}")
        if out_conflitti:
            log(f"  Report conflitti (CSV):  {out_conflitti} ({len(conflitti_rows)} conflitti)")
        log("#" * 72)

        # stringa compatta per l'output RIEPILOGO dell'algoritmo
        riepilogo = (f"totale={totale} dentro={n['DENTRO']} fuori={n['FUORI']} "
                     f"mancanti={n['MANCANTE']} non_file={n['NON_FILE']} | "
                     f"percorsi={'ASSOLUTI' if assoluti else 'relativi'}")

        risultati = {self.REPORT_CSV: out_csv, "RIEPILOGO": riepilogo}
        if out_conflitti:
            risultati[self.REPORT_CONFLITTI] = out_conflitti
        flush()   # stampa tutto il log accumulato in un colpo solo
        return risultati

    def postProcessAlgorithm(self, context, feedback):
        """
        Ripuntamento dei layer FUORI a file gia' presenti nel target.
        Gira sul thread PRINCIPALE a fine esecuzione: unico punto sicuro per
        modificare i layer del progetto reale. Produce un log raggruppato per
        esito e un CSV di dettaglio.
        """
        if not getattr(self, "_correggi", False):
            return {}
        da_ripuntare = getattr(self, "_da_ripuntare", [])
        out_correzione = getattr(self, "_out_correzione", None)
        if not da_ripuntare:
            feedback.pushInfo("\nCORREZIONE: nessun layer FUORI o MANCANTE da ripuntare.")
            return {}

        cartella_target = getattr(self, "_cartella_target", "")
        target_norm = _normalizza(cartella_target)
        project = QgsProject.instance()

        feedback.pushInfo("\n" + "#" * 72)
        feedback.pushInfo("# CORREZIONE PERCORSI — ripuntamento a file gia' presenti nel target")
        feedback.pushInfo("#" * 72)
        feedback.pushInfo("Costruzione indice dei file nella cartella target...")
        indice = _costruisci_indice_target(cartella_target)

        # Raccolgo gli esiti in modo strutturato: esito -> lista di dettagli
        # esiti possibili: RIPUNTATO, GIA_OK, DA_SPOSTARE, AMBIGUO, ERRORE
        esiti = []   # (esito, nome, provider, percorso_orig, percorso_nuovo, dettaglio)
        file_da_spostare = set()

        for layer_id, percorso_orig, nome, prov_name, stato in da_ripuntare:
            if feedback.isCanceled():
                break
            layer = project.mapLayer(layer_id)
            if layer is None:
                esiti.append(("ERRORE", nome, prov_name, percorso_orig, "",
                             "layer non piu' presente nel progetto"))
                continue

            basename = os.path.basename(percorso_orig)
            trovati = [t for t in indice.get(basename.lower(), [])
                       if _normalizza(t).startswith(target_norm + os.sep)]

            if len(trovati) == 0:
                file_da_spostare.add(percorso_orig)
                esiti.append(("DA_SPOSTARE", nome, prov_name, percorso_orig, "",
                             f"'{basename}' non ancora presente nel target"))
                continue
            if len(trovati) > 1:
                esiti.append(("AMBIGUO", nome, prov_name, percorso_orig, "",
                             f"'{basename}' presente in {len(trovati)} posizioni: "
                             + " | ".join(trovati)))
                continue

            nuovo_path = trovati[0]
            old_uri = layer.source()
            new_uri = _nuovo_uri(prov_name, old_uri, percorso_orig, nuovo_path)

            if _normalizza(new_uri.split("|")[0].split("?")[0]) == \
               _normalizza(old_uri.split("|")[0].split("?")[0]):
                esiti.append(("GIA_OK", nome, prov_name, old_uri, new_uri,
                             "gia' puntato al file nel target"))
                continue

            try:
                _applica_datasource_xml(layer, prov_name, new_uri)
            except Exception as e:
                esiti.append(("ERRORE", nome, prov_name, old_uri, new_uri,
                             f"errore applicando il datasource: {e}"))
                continue

            if layer.isValid():
                layer.triggerRepaint()
                esiti.append(("RIPUNTATO", nome, prov_name, old_uri, new_uri,
                             "ripuntato correttamente"))
            else:
                esiti.append(("ERRORE", nome, prov_name, old_uri, new_uri,
                             "layer non valido dopo il ripuntamento"))

        # ---------- LOG RAGGRUPPATO PER ESITO ----------
        titoli = {
            "RIPUNTATO":   "LAYER RIPUNTATI CON SUCCESSO",
            "GIA_OK":      "LAYER GIA' CORRETTI (nessuna modifica necessaria)",
            "DA_SPOSTARE": "LAYER NON RIPUNTATI — file non ancora nel target (SPOSTA A MANO)",
            "AMBIGUO":     "LAYER NON RIPUNTATI — nome ambiguo (piu' copie nel target)",
            "ERRORE":      "LAYER NON RIPUNTATI — errore",
        }
        for esito in ("RIPUNTATO", "GIA_OK", "DA_SPOSTARE", "AMBIGUO", "ERRORE"):
            sel = [e for e in esiti if e[0] == esito]
            feedback.pushInfo("\n" + "=" * 72)
            feedback.pushInfo(f"{titoli[esito]}  ({len(sel)})")
            feedback.pushInfo("=" * 72)
            for _es, nome, prov, p_orig, p_new, det in sel:
                if esito == "RIPUNTATO":
                    feedback.pushInfo(f"  {nome}  [{prov}]")
                    feedback.pushInfo(f"      da:  {p_orig}")
                    feedback.pushInfo(f"      a:   {p_new}")
                elif esito == "GIA_OK":
                    feedback.pushInfo(f"  {nome}  [{prov}]  ({p_orig})")
                elif esito == "DA_SPOSTARE":
                    feedback.pushInfo(f"  {nome}  [{prov}]")
                    feedback.pushInfo(f"      manca nel target: {p_orig}")
                else:
                    feedback.pushInfo(f"  {nome}  [{prov}]  — {det}")
                    feedback.pushInfo(f"      {p_orig}")

        # ---------- FILE FISICI DA SPOSTARE (distinti) ----------
        if file_da_spostare:
            feedback.pushInfo("\n" + "=" * 72)
            feedback.pushInfo(f"FILE FISICI DISTINTI DA SPOSTARE A MANO NEL TARGET  "
                             f"({len(file_da_spostare)})")
            feedback.pushInfo("=" * 72)
            feedback.pushInfo("Spostando un solo file sistemi tutti i layer che vi puntano.")
            for f in sorted(file_da_spostare):
                feedback.pushInfo(f"  {f}")

        # ---------- CSV ESITO CORREZIONE ----------
        if out_correzione:
            try:
                os.makedirs(os.path.dirname(out_correzione), exist_ok=True)
                with open(out_correzione, "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.writer(f, delimiter=";")
                    w.writerow(["esito", "nome_layer", "provider",
                               "percorso_precedente", "percorso_nuovo", "dettaglio"])
                    for e in esiti:
                        w.writerow(e)
            except Exception as e:
                feedback.pushInfo(f"\n! Impossibile scrivere il report correzione: {e}")

        # ---------- RIEPILOGO FINALE ----------
        conta = {k: sum(1 for e in esiti if e[0] == k)
                 for k in ("RIPUNTATO", "GIA_OK", "DA_SPOSTARE", "AMBIGUO", "ERRORE")}
        feedback.pushInfo("\n" + "#" * 72)
        feedback.pushInfo("# RIEPILOGO CORREZIONE")
        feedback.pushInfo("#" * 72)
        feedback.pushInfo(f"  Layer elaborati:        {len(esiti)}")
        feedback.pushInfo(f"  Ripuntati con successo: {conta['RIPUNTATO']}")
        feedback.pushInfo(f"  Gia' corretti:          {conta['GIA_OK']}")
        feedback.pushInfo(f"  Da spostare a mano:     {conta['DA_SPOSTARE']}"
                         f"  ({len(file_da_spostare)} file fisici distinti)")
        feedback.pushInfo(f"  Ambigui (non toccati):  {conta['AMBIGUO']}")
        feedback.pushInfo(f"  Errori:                 {conta['ERRORE']}")
        if conta["RIPUNTATO"] > 0:
            feedback.pushInfo("\n  >>> RICORDA: salva il progetto (Ctrl+S) per rendere "
                             "permanenti le modifiche. <<<")
        if conta["DA_SPOSTARE"] > 0:
            feedback.pushInfo("  >>> Sposta a mano i file elencati sopra, poi rilancia "
                             "lo strumento. <<<")
        if out_correzione:
            feedback.pushInfo(f"\n  Report dettagliato: {out_correzione}")
        feedback.pushInfo("#" * 72)

        risultati = {}
        if out_correzione:
            risultati[self.REPORT_CORREZIONE] = out_correzione
        return risultati
