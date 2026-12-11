"""Interface Qt française ; les opérations disque passent toutes par JobDialog."""

import json
import os
import sys
import time
import uuid
from pathlib import Path

from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QLibraryInfo,
    QStandardPaths,
    QStorageInfo,
    Qt,
    QThread,
    QTimer,
    QTranslator,
    Signal,
    Slot,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import archive, mutations
from .browsers import DestinationPage, FileBrowser, ImportWizard
from .control import Control, Progress
from .errors import Cancelled, ColdVaultError
from .io import Tree, signature
from .manifest import DEFAULT_CATEGORIES, json_bytes, strict_json, validate_categories


def volume(size: int) -> str:
    for unit in ("o", "Kio", "Mio", "Gio", "Tio"):
        if size < 1024 or unit == "Tio":
            return f"{size:.1f} {unit}"
        size /= 1024
    return str(size)


def plain(text: str) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


class Catalog:
    """Cache local seulement. Aucune décision d'intégrité ne dépend de ce fichier."""

    def __init__(self, directory: Path):
        self.directory = directory
        self.path = directory / "catalog.json"

    def load(self) -> list[dict]:
        if not self.path.exists():
            return []
        value = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
            raise ColdVaultError("Catalogue local invalide ; les archives restent indépendantes")
        return value

    def save(self, records: list[dict]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.directory / f"cache-{uuid.uuid4().hex}.tmp"
        with temporary.open("xb") as stream:
            stream.write(json_bytes(records))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)  # Cache local modifiable, jamais du contenu archivé.

    def load_categories(self):
        path = self.directory / "preferences.json"
        if not path.exists():
            return DEFAULT_CATEGORIES
        value = strict_json(path.read_bytes())
        if not isinstance(value, dict) or not isinstance(value.get("categories"), list):
            raise ColdVaultError("Préférences de catégories invalides")
        categories = tuple(value["categories"])
        validate_categories(categories)
        return categories

    def save_categories(self, categories):
        validate_categories(tuple(categories))
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / "preferences.json"
        temporary = self.directory / f"preferences-{uuid.uuid4().hex}.tmp"
        with temporary.open("xb") as stream:
            stream.write(json_bytes({"categories": categories}))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)


class Worker(QThread):
    progress = Signal(object)

    def __init__(self, job, parent=None):
        super().__init__(parent)
        self.job = job
        self.value = None
        self.error = None
        self.last_progress = 0.0
        self.control = Control(self.emit_progress)

    def emit_progress(self, event: Progress):
        now = time.monotonic()
        if now - self.last_progress >= 0.1:
            self.progress.emit(event)
            self.last_progress = now

    def run(self):
        try:
            self.value = self.job(self.control)
        except Exception as exc:
            self.error = exc.with_traceback(None)


class JobDialog(QDialog):
    """Boucle modale Qt active ; aucun hash/copie dans le thread graphique."""

    def __init__(self, parent, title, job):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(600, 240)
        layout = QVBoxLayout(self)
        self.message = plain("Préparation en cours…")
        self.global_bar = QProgressBar()
        self.global_bar.setRange(0, 0)
        self.file_bar = QProgressBar()
        self.file_bar.setRange(0, 1000)
        self.stats = plain("Une E/S système peut retarder une pause ou une annulation.")
        for widget in (self.message, self.global_bar, self.file_bar, self.stats):
            layout.addWidget(widget)
        buttons = QHBoxLayout()
        self.pause = QPushButton("Pause")
        self.pause.setCheckable(True)
        self.pause.toggled.connect(self.toggle_pause)
        cancel = QPushButton("Annuler proprement")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(self.pause)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)
        self.worker = Worker(job, self)
        self.worker.progress.connect(self.on_progress)
        self.worker.finished.connect(self.on_finished)

    def execute(self):
        self.worker.start()
        self.exec()
        self.worker.wait()
        self.worker.progress.disconnect(self.on_progress)
        self.worker.finished.disconnect(self.on_finished)
        error, value = self.worker.error, self.worker.value
        # Rompt les cycles traceback → dialogue → worker. La destruction native est
        # programmée sur le thread Qt, jamais laissée au GC pendant un signal suivant.
        self.worker.error = None
        self.worker.job = None
        self.worker.control.callback = None
        self.deleteLater()
        if error:
            raise error.with_traceback(None)
        return value

    @Slot(bool)
    def toggle_pause(self, paused):
        if paused:
            self.worker.control.pause()
            self.pause.setText("Reprendre")
        else:
            self.worker.control.resume()
            self.pause.setText("Pause")

    @Slot(object)
    def on_progress(self, event):
        self.message.setText(f"{event.phase} · {event.path}")
        self.global_bar.setRange(0, 1000)
        self.global_bar.setValue(int(1000 * event.completed_bytes / max(event.total_bytes, 1)))
        self.file_bar.setValue(int(1000 * event.file_bytes / max(event.file_size, 1)))
        eta = f"{event.remaining_seconds:.0f} s" if event.remaining_seconds is not None else "…"
        self.stats.setText(
            f"{volume(event.completed_bytes)} / {volume(event.total_bytes)} · "
            f"{volume(event.bytes_per_second)}/s · restant estimé : {eta}"
        )

    @Slot()
    def on_finished(self):
        self.accept()

    def reject(self):
        if self.worker.isRunning():
            self.worker.control.cancel()
            self.message.setText("Annulation demandée ; attente de la fin de l'E/S en cours…")
            self.pause.setEnabled(False)
        else:
            super().reject()

    def closeEvent(self, event):
        if self.worker.isRunning():
            self.reject()
            event.ignore()
        else:
            event.accept()


class PlanDialog(QDialog):
    def __init__(self, parent, plan):
        super().__init__(parent)
        self.setWindowTitle("Prévisualisation de la copie")
        self.resize(780, 480)
        layout = QVBoxLayout(self)
        layout.addWidget(
            plain(
                f"{plan['total_files']} fichiers · {volume(plan['total_bytes'])} au total\n"
                f"À copier : {volume(plan['copy_bytes'])} · "
                f"Libre : {volume(plan['free_bytes'])} · "
                f"Marge : {volume(plan['reserve_bytes'])}\n"
                f"Support attendu : {plan['media_id']}"
            )
        )
        table = QTableWidget(len(plan["actions"]), 2)
        table.setHorizontalHeaderLabels(["Fichier", "Opération / anomalie"])
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.horizontalHeader().setStretchLastSection(True)
        labels = {
            "copy": "Copier",
            "reuse_after_hash": "Relu, conforme — conserver",
            "relocate": "Réutiliser le fichier déplacé sur ce support",
            "move_existing": "Déplacer le fichier existant",
            "trash_existing": "Conserver l'ancien fichier dans la corbeille",
            "source_unavailable": "Source inaccessible ou version historique absente",
            "source_changed": "Source différente de la référence",
            "hash_mismatch": "SHA-256 différent",
            "size_mismatch": "Taille différente",
            "io_error": "Erreur de lecture",
        }
        for row, action in enumerate(plan["actions"]):
            table.setItem(row, 0, QTableWidgetItem(action["path"]))
            table.setItem(row, 1, QTableWidgetItem(labels.get(action["action"], action["action"])))
        layout.addWidget(table)
        self.resume = QCheckBox(
            "Reprendre les opérations interrompues et conserver leurs temporaires"
        )
        self.resume.setVisible(bool(plan["incomplete_operations"]))
        layout.addWidget(self.resume)
        if plan["unexpected_files"]:
            layout.addWidget(
                plain("Fichiers supplémentaires :\n" + "\n".join(plan["unexpected_files"]))
            )
        layout.addWidget(
            plain(
                "Aucun existant ne sera écrasé. Le moteur refera les contrôles avant "
                "d'écrire. Une copie conforme devra encore être vérifiée après reconnexion."
            )
        )
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.execute_button = buttons.addButton(
            "Copier et vérifier", QDialogButtonBox.ButtonRole.AcceptRole
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        known_temps = {
            p for job in plan["incomplete_operations"] for p in job.get("temporaries", {}).values()
        }
        allowed = (
            plan["space_ok"]
            and not (set(plan["unexpected_files"]) - known_temps)
            and all(
                a["action"]
                in {"copy", "reuse_after_hash", "relocate", "move_existing", "trash_existing"}
                for a in plan["actions"]
            )
        )
        self.execute_button.setEnabled(allowed and not plan["incomplete_operations"])
        self.resume.toggled.connect(
            lambda checked: self.execute_button.setEnabled(allowed and checked)
        )


class CategoriesDialog(QDialog):
    def __init__(self, parent, categories, *, required=()):
        super().__init__(parent)
        self.required = tuple(required)
        self.setWindowTitle("Catégories de l'archive")
        self.resize(430, 340)
        layout = QVBoxLayout(self)
        layout.addWidget(
            plain("Un nom par ligne. Chaque catégorie devient un dossier dans Archives.")
        )
        if required:
            layout.addWidget(
                plain("Les catégories déjà créées sont conservées. Vous pouvez en ajouter.")
            )
        self.names = QPlainTextEdit("\n".join(categories))
        layout.addWidget(self.names)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self):
        return tuple(line.strip() for line in self.names.toPlainText().splitlines() if line.strip())

    def accept(self):
        try:
            validate_categories(self.values())
            if not set(self.required).issubset(self.values()):
                raise ColdVaultError("Conservez les noms des catégories existantes.")
        except ColdVaultError as exc:
            QMessageBox.warning(self, "Catégories invalides", str(exc))
            return
        super().accept()


def volume_name(destination):
    path = Path(destination).resolve()
    storage = QStorageInfo(str(path))
    if storage.isValid() and Path(storage.rootPath()).resolve() == path:
        return storage.name() or storage.displayName() or path.name or str(path)
    return path.name


class NewArchiveDialog(QDialog):
    def __init__(self, parent, categories):
        super().__init__(parent)
        self.categories = tuple(categories)
        self.setWindowTitle("Nouvelle archive")
        self.resize(620, 280)
        layout = QVBoxLayout(self)
        layout.addWidget(plain("Choisissez un disque ou un dossier vide pour votre archive."))
        row = QHBoxLayout()
        self.destination = QLineEdit()
        self.destination.setReadOnly(True)
        self.destination.setPlaceholderText("Aucune destination sélectionnée")
        self.destination.textChanged.connect(self.update_summary)
        row.addWidget(self.destination, 1)
        browse = QPushButton("Choisir…")
        browse.clicked.connect(self.browse)
        row.addWidget(browse)
        layout.addLayout(row)
        self.summary = plain("")
        layout.addWidget(self.summary)
        categories_button = QPushButton("Configurer les catégories…")
        categories_button.clicked.connect(self.configure)
        layout.addWidget(categories_button)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.create = buttons.addButton("Créer l'archive", QDialogButtonBox.ButtonRole.AcceptRole)
        self.create.setEnabled(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.update_summary()

    def browse(self):
        path = QFileDialog.getExistingDirectory(self, "Disque ou dossier de destination")
        if path:
            self.destination.setText(path)

    def update_summary(self):
        name = volume_name(self.destination.text()) if self.destination.text() else "—"
        self.summary.setText(f"Disque : {name}\nCatégories : " + ", ".join(self.categories))
        if hasattr(self, "create"):
            self.create.setEnabled(bool(self.destination.text()))

    def configure(self):
        dialog = CategoriesDialog(self, self.categories)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.categories = dialog.values()
            self.update_summary()


class ReportDialog(QDialog):
    def __init__(self, parent, report):
        super().__init__(parent)
        self.setWindowTitle("Archive conforme" if report.ok else "Différences détectées")
        self.resize(820, 500)
        layout = QVBoxLayout(self)
        verified = sum(r.status == "verified" for r in report.results)
        layout.addWidget(
            plain(
                f"{verified} fichiers vérifiés · "
                f"{len(report.results) - verified} différences ou erreurs\n"
                "Le rapport est conservé dans le dossier Rapports du disque."
            )
        )
        table = QTableWidget(len(report.results), 3)
        table.setHorizontalHeaderLabels(["Fichier", "Résultat", "Détail"])
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        labels = {
            "verified": "Vérifié",
            "missing": "Manquant",
            "hash_mismatch": "Contenu altéré",
            "size_mismatch": "Taille différente",
            "extra": "Non référencé",
            "temporary": "Temporaire",
            "io_error": "Illisible",
            "not_verified": "Non vérifié",
        }
        for row, item in enumerate(report.results):
            for col, value in enumerate(
                (
                    item.path.removeprefix("Archives/"),
                    labels.get(item.status, item.status),
                    item.detail,
                )
            ):
                table.setItem(row, col, QTableWidgetItem(value))
        table.setColumnWidth(0, 400)
        table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(table)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class MoveDialog(QDialog):
    def __init__(self, parent, record, task, *, restoring=False):
        super().__init__(parent)
        self.setWindowTitle("Restaurer vers un dossier" if restoring else "Déplacer la sélection")
        self.resize(780, 560)
        layout = QVBoxLayout(self)
        self.destination = DestinationPage(
            record["destination"], record["media_id"], record["categories"], task=task
        )
        layout.addWidget(self.destination)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("Annuler")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        self.move = QPushButton("Restaurer" if restoring else "Déplacer")
        self.move.setDefault(True)
        self.move.clicked.connect(self.accept)
        buttons.addWidget(self.move)
        layout.addLayout(buttons)
        self.destination.completeChanged.connect(
            lambda: self.move.setEnabled(self.destination.isComplete())
        )

    def target(self):
        return self.destination.target()


class TrashDialog(QDialog):
    def __init__(self, parent, items):
        super().__init__(parent)
        self.items, self.elsewhere = items, False
        self.setWindowTitle("Corbeille du disque")
        self.resize(840, 500)
        layout = QVBoxLayout(self)
        layout.addWidget(
            plain(
                "Les éléments restent sur ce disque et occupent encore de l'espace. "
                "Sélectionnez ceux à restaurer."
            )
        )
        self.table = QTableWidget(len(items), 4)
        self.table.setHorizontalHeaderLabels(
            ["Ancien emplacement", "Fichiers", "Taille", "Supprimé le"]
        )
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        for row, item in enumerate(items):
            for col, value in enumerate(
                (
                    item.path.removeprefix("Archives/"),
                    str(item.total_files),
                    volume(item.total_bytes),
                    item.deleted_utc,
                )
            ):
                self.table.setItem(row, col, QTableWidgetItem(value))
        self.table.setColumnWidth(0, 360)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table)
        buttons = QHBoxLayout()
        close = QPushButton("Fermer")
        close.clicked.connect(self.reject)
        buttons.addWidget(close)
        buttons.addStretch()
        self.restore_elsewhere = QPushButton("Restaurer vers…")
        self.restore_elsewhere.clicked.connect(self.choose_elsewhere)
        buttons.addWidget(self.restore_elsewhere)
        self.restore = QPushButton("Restaurer")
        self.restore.clicked.connect(self.accept)
        self.restore.setDefault(True)
        buttons.addWidget(self.restore)
        layout.addLayout(buttons)
        self.table.itemSelectionChanged.connect(self.update_buttons)
        self.update_buttons()

    def selected_items(self):
        return [self.items[index.row()] for index in self.table.selectionModel().selectedRows()]

    def update_buttons(self):
        enabled = bool(self.selected_items())
        self.restore.setEnabled(enabled)
        self.restore_elsewhere.setEnabled(enabled)

    def choose_elsewhere(self):
        self.elsewhere = True
        self.accept()


class Window(QMainWindow):
    def __init__(self, catalog):
        super().__init__()
        self.catalog, self.records = catalog, []
        self.busy, self.discovery = False, None
        self.trash_action = None
        self.revision = 0
        self.setWindowTitle("ColdVault")
        self.resize(980, 720)
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        header = QHBoxLayout()
        title = plain("ColdVault")
        title.setStyleSheet("font-size: 26px; font-weight: 600; padding: 8px 0;")
        header.addWidget(title, 1)
        self.actions = []
        for label, action in (
            ("Nouvelle archive", self.initialize_progressive),
            ("Ajouter des fichiers", self.add_files),
            ("Vérifier l'archive", self.check_progressive),
        ):
            button = QPushButton(label)
            button.clicked.connect(action)
            header.addWidget(button)
            self.actions.append(button)
        layout.addLayout(header)
        layout.addWidget(plain("Mes disques d'archive"))
        self.list = QListWidget()
        self.list.setMaximumHeight(130)
        self.list.setSpacing(6)
        self.list.currentRowChanged.connect(self.show_volume)
        layout.addWidget(self.list)
        content_header = QHBoxLayout()
        content_header.addWidget(plain("Contenu de l'archive"), 1)
        self.move_button = QPushButton("Déplacer…")
        self.move_button.clicked.connect(self.move_selected)
        content_header.addWidget(self.move_button)
        self.delete_button = QPushButton("Supprimer…")
        self.delete_button.clicked.connect(self.delete_selected)
        content_header.addWidget(self.delete_button)
        self.trash_button = QPushButton("Corbeille…")
        self.trash_button.clicked.connect(self.open_trash)
        content_header.addWidget(self.trash_button)
        self.resume_edit_button = QPushButton("Reprendre l'opération")
        self.resume_edit_button.clicked.connect(self.resume_archive_mutation)
        content_header.addWidget(self.resume_edit_button)
        self.categories_button = QPushButton("Catégories…")
        self.categories_button.clicked.connect(self.configure_selected_categories)
        content_header.addWidget(self.categories_button)
        layout.addLayout(content_header)
        self.browser = FileBrowser(navigation=False, multiple=True)
        self.browser.selection_changed.connect(self.update_mutation_actions)
        self.browser.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.browser.tree.customContextMenuRequested.connect(self.archive_context_menu)
        layout.addWidget(self.browser, 1)
        self.state = plain(
            "Créez une archive pour commencer. Les disques connus sont retrouvés automatiquement."
        )
        layout.addWidget(self.state)
        menu = self.menuBar().addMenu("Archive")
        self.replication_action = menu.addAction("Créer / actualiser une copie…")
        self.replication_action.triggered.connect(self.replicate_progressive)
        self.trash_action = menu.addAction("Corbeille du disque…")
        self.trash_action.triggered.connect(self.open_trash)
        self.refresh()
        self.timer = QTimer(self)
        self.timer.setInterval(5000)
        self.timer.timeout.connect(self.discover)

    def task(self, title, job):
        self.revision += 1
        self.busy = True
        try:
            return JobDialog(self, title, job).execute()
        except Cancelled:
            QMessageBox.information(
                self,
                "Opération interrompue",
                "La dernière référence est conservée. Relancez l'action pour reprendre.",
            )
        except Exception as exc:
            QMessageBox.critical(self, "Opération non terminée", str(exc))
        finally:
            self.busy = False
        return None

    @staticmethod
    def flatten(records):
        """L'ancien catalogue groupait les supports ; l'écran liste maintenant les disques."""
        rows = []
        for record in records:
            if "media" in record:
                for medium in record["media"]:
                    rows.append(
                        {
                            **{k: v for k, v in record.items() if k != "media"},
                            **medium,
                            "name": medium["label"],
                            "connected": False,
                        }
                    )
            elif "media_id" in record:
                rows.append({**record, "connected": False})
        return rows

    @staticmethod
    def metadata_stamp(tree):
        reports = signature(tree.stat("Rapports")) if tree.exists("Rapports") else (0,) * 5
        jobs = signature(tree.stat(archive.JOBS)) if tree.exists(archive.JOBS) else (0,) * 5
        return list(signature(tree.stat(archive.CURRENT))) + list(reports) + list(jobs)

    @staticmethod
    def disk_record(destination, expected_id=None):
        with Tree(destination) as tree:
            manifest = archive.current_manifest(tree)
            media = archive.read_media(tree, manifest, expected_id)
            stamp = Window.metadata_stamp(tree)
        status = archive.archive_status(destination, media["media_id"])
        return {
            "name": volume_name(destination),
            "destination": str(Path(destination).resolve()),
            "archive_id": manifest.archive_id,
            "media_id": media["media_id"],
            "manifest": str(Path(destination) / archive.CURRENT),
            "manifest_sha256": manifest.digest,
            "generation": manifest.generation,
            "total_files": manifest.total_files,
            "total_bytes": manifest.total_bytes,
            "categories": manifest.archive_categories,
            "state": status["state"],
            "last_check": status["last_full_check"],
            "pending": status["pending"],
            "connected": True,
            "metadata_stamp": stamp,
            "identity": media,
        }

    @classmethod
    def scan(cls, records, control):
        roots = {r["destination"] for r in records}
        roots.update(v.rootPath() for v in QStorageInfo.mountedVolumes() if v.isReady())
        by_id = {r["media_id"]: {**r, "connected": False} for r in records}
        by_root = {str(Path(r["destination"]).resolve()): r for r in records}
        seen = {}
        for root in sorted(roots):
            control.checkpoint()
            try:
                with Tree(root) as tree:
                    if not tree.exists(archive.CURRENT):
                        continue
                    cached = by_root.get(str(tree.root))
                    unchanged = bool(
                        cached
                        and cached.get("identity")
                        and cls.metadata_stamp(tree) == cached.get("metadata_stamp")
                        and tree.read(archive.MARKER) == json_bytes(cached["identity"])
                    )
                # Ces métadonnées évitent de recharger un gros manifeste toutes les 5 s.
                # Elles ne constituent jamais une nouvelle preuve d'intégrité des données.
                record = (
                    {**cached, "connected": True, "name": volume_name(root)}
                    if unchanged
                    else cls.disk_record(root)
                )
                identity = record["media_id"]
                previous = by_id.get(identity)
                if identity in seen and seen[identity] != record["destination"]:
                    by_id[identity] = {
                        **record,
                        "connected": False,
                        "issue": "Deux supports portent la même identité.",
                    }
                    continue
                seen[identity] = record["destination"]
                if previous and previous.get("manifest_sha256"):
                    changed = record["manifest_sha256"] != previous["manifest_sha256"]
                    if changed:
                        if record["generation"] <= previous["generation"]:
                            by_id[identity] = {
                                **previous,
                                "connected": False,
                                "issue": "La référence de ce disque a changé de façon inattendue.",
                            }
                            continue
                        with Tree(root) as tree:
                            chain = archive._history(tree, archive.current_manifest(tree))
                        if previous["manifest_sha256"] not in {m.digest for m in chain}:
                            by_id[identity] = {
                                **previous,
                                "connected": False,
                                "issue": "L'historique du disque diverge de la référence connue.",
                            }
                            continue
                by_id[record["media_id"]] = record
            except (OSError, ColdVaultError, ValueError):
                continue
        return list(by_id.values())

    def startup(self):
        def job(control):
            records = self.scan(self.flatten(self.catalog.load()), control)
            self.catalog.save(records)
            return records

        records = self.task("Retrouver les disques d'archive", job)
        if records is not None:
            self.records = records
            self.refresh()
        self.timer.start()

    def discover(self):
        if self.busy or self.discovery is not None or QApplication.activeModalWidget():
            return
        snapshot = json.loads(json.dumps(self.records))
        self.discovery = Worker(lambda c: self.scan(snapshot, c), self)
        self.discovery.snapshot_revision = self.revision
        self.discovery.finished.connect(self.discovered)
        self.discovery.start()

    def discovered(self):
        worker = self.discovery
        if worker is None:
            return
        if not self.busy and worker.error is None and worker.snapshot_revision == self.revision:
            current = self.selected()
            self.records = worker.value
            self.refresh(current["media_id"] if current else None)
        worker.error, worker.job, worker.control.callback = None, None, None
        worker.deleteLater()
        self.discovery = None

    def selected(self):
        row = self.list.currentRow()
        return self.records[row] if 0 <= row < len(self.records) else None

    def refresh(self, media_id=None):
        self.list.blockSignals(True)
        self.list.clear()
        for record in self.records:
            self.list.addItem(
                f"{record['name']} · {record['total_files']} fichiers · "
                f"{volume(record['total_bytes'])}"
            )
        row = next((i for i, r in enumerate(self.records) if r["media_id"] == media_id), 0)
        if self.records:
            self.list.setCurrentRow(row)
        self.list.blockSignals(False)
        self.show_volume(row if self.records else -1)

    def show_volume(self, row):
        record = self.records[row] if 0 <= row < len(self.records) else None
        available = bool(record and record.get("connected"))
        for button in self.actions[1:]:
            button.setEnabled(available)
        self.categories_button.setEnabled(available)
        self.replication_action.setEnabled(available)
        self.update_mutation_actions()
        if not available:
            self.browser.clear(
                "Ce disque est déconnecté." if record else "Aucune archive sélectionnée."
            )
            self.state.setText(
                "Reconnectez ce disque pour continuer."
                if record
                else "Créez une archive pour commencer."
            )
            if record and record.get("issue"):
                self.state.setText(record["issue"])
            return
        try:
            with Tree(record["destination"]) as tree:
                tree.stat("Archives")  # Refuse un lien à la racine affichée.
            root = Path(record["destination"]) / "Archives"
            if self.browser.directory != root.resolve():
                self.browser.boundary = None
                self.browser.set_directory(root, boundary=root)
                self.browser.tree.expandToDepth(0)
            labels = {
                "fully_verified": "Conforme au dernier contrôle complet",
                "changed_since_verification": "Modifiée ou non conforme depuis le dernier contrôle",
                "imports_verified_only": "Opérations vérifiées · vérification complète à effectuer",
            }
            text = (
                "Opération interrompue · reprise nécessaire"
                if record.get("pending")
                else labels[record["state"]]
            )
            if any(
                r["archive_id"] == record["archive_id"] and r["generation"] > record["generation"]
                for r in self.records
            ):
                text = "Copie en retard · actualisation disponible dans le menu Archive"
            self.state.setText(text)
        except (OSError, ColdVaultError):
            self.browser.clear("Disque indisponible ou arborescence inaccessible.")
            self.state.setText("Reconnectez le disque pour continuer.")
            for button in self.actions[1:]:
                button.setEnabled(False)
            self.categories_button.setEnabled(False)
            self.replication_action.setEnabled(False)
            self.move_button.setEnabled(False)
            self.delete_button.setEnabled(False)
            self.trash_button.setEnabled(False)

    def selected_archive_paths(self):
        record = self.selected()
        if record is None:
            return []
        root = Path(record["destination"]).resolve()
        result = []
        for path in self.browser.selected_paths():
            try:
                relative = path.relative_to(root).as_posix()
            except ValueError:
                return []
            parts = relative.split("/")
            if len(parts) < 3 or parts[0] != "Archives" or parts[1] not in record["categories"]:
                return []
            result.append(relative)
        return result

    def update_mutation_actions(self):
        record = self.selected()
        connected = bool(record and record.get("connected"))
        pending = record.get("pending", []) if record else []
        behind = bool(
            record
            and any(
                r["archive_id"] == record["archive_id"] and r["generation"] > record["generation"]
                for r in self.records
            )
        )
        editable = connected and not pending and not behind
        selected = bool(self.selected_archive_paths())
        self.move_button.setEnabled(editable and selected)
        self.delete_button.setEnabled(editable and selected)
        self.trash_button.setEnabled(editable)
        if self.trash_action is not None:
            self.trash_action.setEnabled(editable)
        self.categories_button.setEnabled(connected and not pending)
        interrupted = bool(pending and pending[0].get("kind") == "edit")
        self.resume_edit_button.setVisible(interrupted)
        self.resume_edit_button.setEnabled(connected and interrupted)
        if interrupted:
            self.actions[1].setEnabled(False)
            self.actions[2].setEnabled(False)

    def archive_context_menu(self, point):
        from PySide6.QtCore import QItemSelectionModel

        view = self.browser.tree
        index = view.indexAt(point)
        if index.isValid():
            if not view.selectionModel().isSelected(index):
                view.selectionModel().setCurrentIndex(
                    index.siblingAtColumn(0),
                    QItemSelectionModel.SelectionFlag.ClearAndSelect
                    | QItemSelectionModel.SelectionFlag.Rows,
                )
        else:
            view.clearSelection()
        self.update_mutation_actions()
        menu = QMenu(self)
        for button, callback in (
            (self.move_button, self.move_selected),
            (self.delete_button, self.delete_selected),
            (self.trash_button, self.open_trash),
        ):
            action = menu.addAction(button.text())
            action.setEnabled(button.isEnabled())
            action.triggered.connect(callback)
        if self.resume_edit_button.isVisible():
            menu.addAction("Reprendre l'opération").triggered.connect(self.resume_archive_mutation)
        menu.exec(view.viewport().mapToGlobal(point))

    def _after_mutation(self, record, manifest):
        self.apply_disk(record["destination"], record["media_id"])
        if manifest is not None:
            self.browser.tree.clearSelection()
            for change in manifest.changes:
                if change.destination:
                    self.browser.select_folder(Path(record["destination"]) / change.destination)
                    break

    def move_selected(self):
        record, paths = self.selected(), self.selected_archive_paths()
        if not record or not paths:
            return
        dialog = MoveDialog(self, record, self.task)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        target = dialog.target()

        def job(control):
            plan = mutations.plan_move(
                record["destination"],
                record["media_id"],
                paths,
                target,
                expected_sha256=record["manifest_sha256"],
                control=control,
            )
            return mutations.execute(
                record["destination"], record["media_id"], plan, control=control
            )

        result = self.task("Déplacer et mettre à jour le manifeste", job)
        self._after_mutation(record, result)

    def delete_selected(self):
        record, paths = self.selected(), self.selected_archive_paths()
        if not record or not paths:
            return
        plan = self.task(
            "Préparer la suppression",
            lambda c: mutations.plan_delete(
                record["destination"],
                record["media_id"],
                paths,
                expected_sha256=record["manifest_sha256"],
                control=c,
            ),
        )
        if plan is None:
            return
        names = "\n".join(c.path.removeprefix("Archives/") for c in plan.candidate.changes)
        if (
            QMessageBox.question(
                self,
                "Déplacer dans la corbeille du disque",
                f"{plan.total_files} fichiers · {volume(plan.total_bytes)}\n\n{names}\n\n"
                "Ces éléments seront retirés de l'archive et de son manifeste courant. "
                "Ils resteront récupérables dans la corbeille de ce disque.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        result = self.task(
            "Mettre dans la corbeille et mettre à jour le manifeste",
            lambda c: mutations.execute(record["destination"], record["media_id"], plan, control=c),
        )
        self._after_mutation(record, result)

    def open_trash(self):
        record = self.selected()
        if record is None:
            return
        items = self.task(
            "Lire la corbeille",
            lambda _: mutations.trash_items(record["destination"], record["media_id"]),
        )
        if items is None:
            return
        if not items:
            QMessageBox.information(self, "Corbeille", "La corbeille de ce disque est vide.")
            return
        dialog = TrashDialog(self, items)
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.selected_items():
            return
        selected = dialog.selected_items()
        target = None
        if dialog.elsewhere:
            folder = MoveDialog(self, record, self.task, restoring=True)
            if folder.exec() != QDialog.DialogCode.Accepted:
                return
            target = folder.target()

        def job(control):
            plan = mutations.plan_restore(
                record["destination"],
                record["media_id"],
                selected,
                target_folder=target,
                expected_sha256=record["manifest_sha256"],
                control=control,
            )
            return mutations.execute(
                record["destination"], record["media_id"], plan, control=control
            )

        result = self.task("Restaurer et mettre à jour le manifeste", job)
        self._after_mutation(record, result)

    def resume_archive_mutation(self):
        record = self.selected()
        if record is not None:
            result = self.task(
                "Reprendre la modification interrompue",
                lambda c: mutations.execute(
                    record["destination"], record["media_id"], resume=True, control=c
                ),
            )
            self._after_mutation(record, result)

    def remember_disk(self, destination, media_id):
        record = self.disk_record(destination, media_id)
        records = [r for r in self.records if r["media_id"] != media_id] + [record]
        self.catalog.save(records)
        return records

    def apply_disk(self, destination, media_id):
        records = self.task(
            "Actualiser le disque", lambda _: self.remember_disk(destination, media_id)
        )
        if records is not None:
            self.records = records
            self.refresh(media_id)

    def initialize_progressive(self):
        defaults = self.task("Lire les catégories", lambda _: self.catalog.load_categories())
        if defaults is None:
            return
        dialog = NewArchiveDialog(self, defaults)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        destination, categories = dialog.destination.text(), dialog.categories

        def inspect(_):
            with Tree(destination) as tree:
                if tree.exists(archive.CURRENT):
                    manifest = archive.current_manifest(tree)
                    return tree.root_id, archive.read_media(tree, manifest)["media_id"], []
                return tree.root_id, None, archive.pending_operations(tree)

        inspection = self.task("Identifier la destination", inspect)
        if inspection is None:
            return
        root_id, existing, pending = inspection
        if existing:
            self.apply_disk(destination, existing)
            return

        def job(_):
            if pending and pending[0]["kind"] == "initialize":
                identity = pending[0]["media_id"]
                archive.resume_initialization(destination, identity)
            else:
                _, media = archive.initialize_archive(
                    destination,
                    volume_name(destination),
                    volume_name(destination),
                    expected_root_id=root_id,
                    categories=categories,
                )
                identity = media["media_id"]
            self.catalog.save_categories(categories)
            return identity, self.remember_disk(destination, identity)

        result = self.task("Créer l'archive", job)
        if result:
            media_id, self.records = result
            self.refresh(media_id)

    def configure_selected_categories(self):
        record = self.selected()
        if not record:
            return None
        dialog = CategoriesDialog(self, record["categories"], required=record["categories"])
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        categories = dialog.values()

        def job(_):
            archive.configure_categories(record["destination"], record["media_id"], categories)
            self.catalog.save_categories(categories)
            return self.remember_disk(record["destination"], record["media_id"])

        records = self.task("Configurer les catégories", job)
        if records is not None:
            self.records = records
            self.refresh(record["media_id"])
            return categories
        return None

    @staticmethod
    def import_message(imported, identical):
        total = imported + identical
        return (
            f"{imported} / {total} fichiers importés\n"
            f"{identical} / {total} fichiers identiques (ignorés)"
        )

    def add_files(self):
        record = self.selected()
        if not record:
            return
        destination, media_id = record["destination"], record["media_id"]
        state = self.task("Lire l'archive", lambda _: archive.archive_status(destination, media_id))
        if state is None:
            return
        pending = state["pending"]
        message = None
        if pending:
            if pending[0]["kind"] == "edit":
                self.resume_archive_mutation()
                return
            if pending[0]["kind"] == "categories":
                result = self.task(
                    "Reprendre les catégories",
                    lambda _: archive.resume_categories(destination, media_id),
                )
                message = "Les catégories ont été mises à jour."
            elif pending[0]["kind"] == "import":
                replacement = None
                if pending[0].get("sources") is None:
                    replacement = QFileDialog.getExistingDirectory(
                        self, "Retrouver le dossier source de cet ancien import"
                    )
                    if not replacement:
                        return
                result = self.task(
                    "Reprendre l'ajout de fichiers",
                    lambda c: archive.import_files(
                        destination, media_id, resume=True, resume_source=replacement, control=c
                    ),
                )
                if result is not None:
                    message = self.import_message(
                        len(pending[0]["temporaries"]), pending[0].get("identical_files", 0)
                    )
            else:
                QMessageBox.information(
                    self, "Copie interrompue", "Reprenez la copie depuis le menu Archive."
                )
                return
        else:
            wizard = ImportWizard(
                self,
                destination,
                media_id,
                state["manifest"].archive_categories,
                task=self.task,
                configure=self.configure_selected_categories,
            )
            if wizard.exec() != QDialog.DialogCode.Accepted:
                return
            selections, target = wizard.selections(), wizard.target()

            def execute(control):
                plan = archive.plan_selection(
                    destination, media_id, selections, target, control=control
                )
                if plan.conflicts:
                    raise ColdVaultError(
                        "Conflits : aucun fichier n'a été écrasé. "
                        "Choisissez un autre dossier de destination.\n\n"
                        + "\n".join(plan.conflicts)
                    )
                manifest = archive.import_files(destination, media_id, plan, control=control)
                message = self.import_message(len(plan.new), len(plan.identical))
                if not plan.new and not plan.identical:
                    message = f"{len(plan.directories)} dossiers créés, aucun fichier à importer."
                return manifest, message

            outcome = self.task("Importer les fichiers", execute)
            if outcome is None:
                return
            result, message = outcome
        if result is not None:
            self.apply_disk(destination, media_id)
            QMessageBox.information(self, "Ajout terminé", message)

    def check_progressive(self):
        record = self.selected()
        if not record:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Vérifier l'archive")
        layout = QVBoxLayout(dialog)
        layout.addWidget(
            plain(
                f"Tous les fichiers de {record['name']} seront relus "
                "et comparés à la référence enregistrée."
            )
        )
        reconnected = QCheckBox("J'ai éjecté puis reconnecté ce disque depuis sa dernière écriture")
        layout.addWidget(reconnected)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.addButton("Lancer la vérification", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        declared = reconnected.isChecked()

        def job(control):
            with Tree(record["destination"]) as tree:
                manifest = archive.current_manifest(tree)
            if manifest.digest != record["manifest_sha256"]:
                raise ColdVaultError(
                    "L'archive a changé. Attendez son actualisation avant de vérifier."
                )
            return archive.verify_archive(
                record["destination"],
                record["media_id"],
                reference=manifest,
                reconnected=declared,
                control=control,
            )

        report = self.task("Vérification complète", job)
        if report is not None:
            self.apply_disk(record["destination"], record["media_id"])
            ReportDialog(self, report).exec()

    def replicate_progressive(self):
        record = self.selected()
        if not record:
            return
        destination = QFileDialog.getExistingDirectory(self, "Disque de destination de la copie")
        if not destination:
            return

        def planning(control):
            identity = None
            with Tree(destination) as tree:
                if tree.exists(archive.MARKER):
                    with Tree(record["destination"]) as incoming:
                        manifest = archive.current_manifest(incoming)
                    identity = archive.read_media(tree, manifest)["media_id"]
            return identity, archive.plan_replication(
                record["destination"], record["media_id"], destination, identity, control=control
            )

        result = self.task("Préparer la copie", planning)
        if result is None:
            return
        identity, plan = result
        preview = PlanDialog(self, plan)
        if preview.exec() != QDialog.DialogCode.Accepted:
            return
        resume = preview.resume.isChecked()

        def job(control):
            _, media, _ = archive.replicate_archive(
                record["destination"],
                record["media_id"],
                destination,
                identity,
                label=volume_name(destination),
                resume=resume,
                control=control,
                expected_destination_root_id=plan["destination_root_id"],
                expected_manifest_sha256=plan["manifest_sha256"],
            )
            return media["media_id"], self.remember_disk(destination, media["media_id"])

        result = self.task("Copier et vérifier", job)
        if result:
            media_id, self.records = result
            self.refresh(media_id)

    def closeEvent(self, event):
        self.timer.stop()
        if self.discovery is not None:
            self.discovery.control.cancel()
            self.discovery.wait()
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("ColdVault")
    app.setOrganizationName("ColdVault")
    translator = QTranslator(app)
    if translator.load("qtbase_fr", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(translator)
    directory = Path(
        QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
    )
    window = Window(Catalog(directory))
    window.show()
    if "--smoke-test" in sys.argv:
        # Contrôle du bundle, sans lecture du profil ni accès à un support utilisateur.
        QTimer.singleShot(100, app.quit)
    else:
        window.startup()
    result = app.exec()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
