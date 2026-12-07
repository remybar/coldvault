"""Explorateurs Qt : sélection de sources, navigation de destination en lecture seule."""

from pathlib import Path

from PySide6.QtCore import QDir, QItemSelectionModel, QStorageInfo, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFileSystemModel,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QTreeView,
    QVBoxLayout,
    QWidget,
    QWizardPage,
)

from . import archive
from .errors import ColdVaultError


class FileBrowser(QWidget):
    selection_changed = Signal()

    def __init__(self, parent=None, *, directories_only=False, multiple=False, navigation=True):
        super().__init__(parent)
        self.boundary = None
        self.directory = None
        self.pending_folder = None
        self.selection_timer = QTimer(self)
        self.selection_timer.setSingleShot(True)
        self.selection_timer.timeout.connect(self.select_pending_folder)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.navigation = QWidget()
        bar = QHBoxLayout(self.navigation)
        bar.setContentsMargins(0, 0, 0, 0)
        self.locations = QComboBox()
        self.locations.addItem("Dossier personnel", QDir.homePath())
        for volume in QStorageInfo.mountedVolumes():
            if volume.isReady() and volume.rootPath() != "/":
                self.locations.addItem(volume.displayName() or volume.rootPath(), volume.rootPath())
        self.locations.addItem("Ordinateur", QDir.rootPath())
        self.locations.activated.connect(lambda i: self.navigate(self.locations.itemData(i)))
        bar.addWidget(self.locations)
        self.up = QPushButton("↑")
        self.up.setToolTip("Dossier parent")
        self.up.clicked.connect(self.go_up)
        bar.addWidget(self.up)
        self.address = QLineEdit()
        self.address.setPlaceholderText("Chemin d'un dossier")
        self.address.returnPressed.connect(lambda: self.navigate(self.address.text()))
        bar.addWidget(self.address, 1)
        layout.addWidget(self.navigation)
        self.navigation.setVisible(navigation)
        self.model = QFileSystemModel(self)
        self.model.setReadOnly(True)
        self.model.setResolveSymlinks(False)
        filters = QDir.Filter.AllDirs | QDir.Filter.NoDotAndDotDot | QDir.Filter.NoSymLinks
        if not directories_only:
            filters |= QDir.Filter.Files
        self.model.setFilter(filters)
        self.tree = QTreeView()
        self.tree.setModel(self.model)
        self.tree.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
            if multiple
            else QAbstractItemView.SelectionMode.SingleSelection
        )
        self.tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.tree.setColumnWidth(0, 360)
        self.tree.setAlternatingRowColors(True)
        if directories_only:
            for column in (1, 2, 3):
                self.tree.hideColumn(column)
        self.tree.selectionModel().selectionChanged.connect(
            lambda *_: self.selection_changed.emit()
        )
        self.model.directoryLoaded.connect(self.select_pending_folder)
        self.model.rowsInserted.connect(self.select_pending_folder)
        if navigation:
            self.tree.doubleClicked.connect(self.enter)
        layout.addWidget(self.tree, 1)
        self.empty = QLabel("Sélectionnez un disque pour voir son contenu.")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        layout.addWidget(self.empty)
        self.clear()

    def set_directory(self, directory, *, boundary=None):
        selected = Path(directory).absolute()
        if selected.is_symlink():
            raise ColdVaultError("Un explorateur d'archive ne peut pas suivre un lien")
        selected = selected.resolve(strict=True)
        if not selected.is_dir():
            raise ColdVaultError("Choisir un dossier existant")
        if boundary is not None:
            self.boundary = Path(boundary).resolve(strict=True)
        if self.boundary is not None and not selected.is_relative_to(self.boundary):
            raise ColdVaultError("La destination doit rester dans la catégorie choisie")
        self.directory = selected
        self.pending_folder = None
        self.tree.setVisible(True)
        self.empty.setVisible(False)
        self.tree.setRootIndex(self.model.setRootPath(str(selected)))
        self.tree.clearSelection()
        self.address.setReadOnly(self.boundary is not None)
        self.locations.setVisible(self.boundary is None)
        self.address.setText(
            str(selected)
            if self.boundary is None
            else (
                self.boundary.name
                + (
                    "/" + selected.relative_to(self.boundary).as_posix()
                    if selected != self.boundary
                    else ""
                )
            )
        )
        self.up.setEnabled(selected != self.boundary and selected.parent != selected)
        self.selection_changed.emit()

    def navigate(self, value):
        try:
            self.set_directory(Path(value).expanduser())
        except (OSError, ColdVaultError) as exc:
            QMessageBox.warning(self, "Dossier inaccessible", str(exc))

    def go_up(self):
        if self.directory is not None:
            self.navigate(self.directory.parent)

    def enter(self, index):
        if self.model.isDir(index):
            self.navigate(self.model.filePath(index))

    def selected_paths(self):
        return [Path(self.model.filePath(i)) for i in self.tree.selectionModel().selectedRows(0)]

    def selected_folder(self):
        selected = self.selected_paths()
        return selected[0] if selected and selected[0].is_dir() else self.directory

    def select_folder(self, directory):
        selected = Path(directory).resolve(strict=True)
        if self.boundary is not None and not selected.is_relative_to(self.boundary):
            raise ColdVaultError("La destination doit rester dans la catégorie choisie")
        self.pending_folder = selected
        self.select_pending_folder()
        self.selection_changed.emit()
        self.selection_timer.start(0)

    def select_pending_folder(self, *_):
        if self.pending_folder is None:
            return
        selected, self.pending_folder = self.pending_folder, None
        index = self.model.index(str(selected))
        if not index.isValid():
            self.pending_folder = selected
            return  # QFileSystemModel charge les nouveaux dossiers en arrière-plan.
        parents = []
        parent = index.parent()
        while parent.isValid() and parent != self.tree.rootIndex():
            parents.append(parent)
            parent = parent.parent()
        for parent in reversed(parents):
            self.tree.expand(parent)
        self.tree.selectionModel().setCurrentIndex(
            index,
            QItemSelectionModel.SelectionFlag.ClearAndSelect
            | QItemSelectionModel.SelectionFlag.Rows,
        )
        self.tree.scrollTo(index)
        self.tree.setFocus()
        self.pending_folder = None

    def clear(self, message="Sélectionnez un disque pour voir son contenu."):
        self.directory = None
        self.pending_folder = None
        self.tree.setVisible(False)
        self.empty.setText(message)
        self.empty.setVisible(True)


class SourcePage(QWizardPage):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("1. Sélectionner les fichiers et dossiers")
        self.setSubTitle(
            "Sélection multiple avec ⌘/Ctrl ou Maj. Les dossiers conserveront leur nom."
        )
        layout = QVBoxLayout(self)
        self.browser = FileBrowser(multiple=True)
        self.browser.set_directory(QDir.homePath())
        self.browser.selection_changed.connect(self.completeChanged)
        layout.addWidget(self.browser, 3)
        actions = QHBoxLayout()
        keep = QPushButton("Garder cette sélection et parcourir un autre dossier")
        keep.clicked.connect(self.keep_selection)
        actions.addWidget(keep)
        remove = QPushButton("Retirer de la sélection")
        remove.clicked.connect(self.remove_selection)
        actions.addWidget(remove)
        layout.addLayout(actions)
        self.basket = QListWidget()
        self.basket.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.basket.setMaximumHeight(100)
        layout.addWidget(self.basket)
        self.summary = QLabel()
        layout.addWidget(self.summary)
        self.browser.selection_changed.connect(self.update_summary)
        self.update_summary()

    def paths(self):
        values = [
            self.basket.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.basket.count())
        ]
        return list(dict.fromkeys(values + [str(p) for p in self.browser.selected_paths()]))

    def isComplete(self):
        return bool(self.paths())

    def keep_selection(self):
        existing = {
            self.basket.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.basket.count())
        }
        for path in self.browser.selected_paths():
            if str(path) not in existing:
                item = QListWidgetItem(str(path))
                item.setData(Qt.ItemDataRole.UserRole, str(path))
                self.basket.addItem(item)
        self.browser.tree.clearSelection()
        self.update_summary()

    def remove_selection(self):
        for item in self.basket.selectedItems():
            self.basket.takeItem(self.basket.row(item))
        self.browser.tree.clearSelection()
        self.update_summary()

    def update_summary(self):
        self.summary.setText(f"{len(self.paths())} fichier(s) ou dossier(s) sélectionné(s)")
        self.completeChanged.emit()


class DestinationPage(QWizardPage):
    def __init__(self, destination, media_id, categories, *, task, configure=None):
        super().__init__()
        self.destination, self.media_id = Path(destination).resolve(), media_id
        self.task, self.configure = task, configure
        self.setTitle("2. Choisir le dossier de destination")
        self.setSubTitle("Choisissez une catégorie, puis un dossier existant ou créez-en un.")
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Catégorie"))
        self.category = QComboBox()
        self.category.addItems(categories)
        self.category.currentTextChanged.connect(self.change_category)
        bar.addWidget(self.category, 1)
        configure_button = QPushButton("Catégories…")
        configure_button.setVisible(configure is not None)
        configure_button.clicked.connect(self.configure_categories)
        bar.addWidget(configure_button)
        new = QPushButton("Nouveau dossier…")
        new.clicked.connect(self.new_folder)
        bar.addWidget(new)
        layout.addLayout(bar)
        self.browser = FileBrowser(directories_only=True, navigation=False)
        self.browser.selection_changed.connect(self.update_target)
        layout.addWidget(self.browser, 1)
        self.chosen = QLabel()
        self.chosen.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.chosen)
        self.change_category(self.category.currentText())

    def change_category(self, category):
        if category:
            root = self.destination / "Archives" / category
            self.browser.boundary = None
            self.browser.set_directory(root, boundary=root)
            self.update_target()

    def target(self):
        folder = self.browser.selected_folder()
        return folder.relative_to(self.destination).as_posix() if folder else ""

    def update_target(self):
        if hasattr(self, "chosen"):
            self.chosen.setText("Destination : " + self.target())
        self.completeChanged.emit()

    def isComplete(self):
        return bool(self.target()) and self.browser.pending_folder is None

    def new_folder(self):
        name, ok = QInputDialog.getText(self, "Nouveau dossier", "Nom du nouveau dossier")
        if not ok or not name:
            return
        relative = self.target() + "/" + name
        result = self.task(
            "Créer le dossier",
            lambda _: (archive.create_folder(self.destination, self.media_id, relative), True)[1],
        )
        if result:
            self.browser.select_folder(self.destination / relative)
            self.update_target()

    def configure_categories(self):
        if self.configure:
            categories = self.configure()
            if categories:
                selected = self.category.currentText()
                self.category.blockSignals(True)
                self.category.clear()
                self.category.addItems(categories)
                self.category.setCurrentText(selected)
                self.category.blockSignals(False)
                self.change_category(self.category.currentText())


class ImportWizard(QDialog):
    """Assistant à deux explorateurs ; navigation explicite, indépendante du style natif."""

    def __init__(self, parent, destination, media_id, categories, *, task, configure=None):
        super().__init__(parent)
        self.setWindowTitle("Ajouter des fichiers")
        self.resize(880, 660)
        layout = QVBoxLayout(self)
        self.heading = QLabel()
        self.heading.setStyleSheet("font-size: 19px; font-weight: 600")
        self.subtitle = QLabel()
        self.subtitle.setWordWrap(True)
        layout.addWidget(self.heading)
        layout.addWidget(self.subtitle)
        self.sources = SourcePage()
        self.destination = DestinationPage(
            destination, media_id, categories, task=task, configure=configure
        )
        self.pages = QStackedWidget()
        self.pages.addWidget(self.sources)
        self.pages.addWidget(self.destination)
        layout.addWidget(self.pages, 1)
        buttons = QHBoxLayout()
        self.back = QPushButton("Précédent")
        self.cancel = QPushButton("Annuler")
        self.forward = QPushButton("Suivant")
        self.back.setAutoDefault(False)
        self.cancel.setAutoDefault(False)
        self.forward.setDefault(True)
        buttons.addWidget(self.back)
        buttons.addStretch(1)
        buttons.addWidget(self.cancel)
        buttons.addWidget(self.forward)
        self.back.clicked.connect(self.previous)
        self.forward.clicked.connect(self.next)
        self.cancel.clicked.connect(self.reject)
        layout.addLayout(buttons)
        self.sources.completeChanged.connect(self.update_page)
        self.destination.completeChanged.connect(self.update_page)
        self.update_page()

    def update_page(self):
        page = self.pages.currentWidget()
        self.heading.setText(page.title())
        self.subtitle.setText(page.subTitle())
        self.back.setVisible(self.pages.currentIndex() > 0)
        self.forward.setText("Suivant" if self.pages.currentIndex() == 0 else "Importer")
        self.forward.setEnabled(page.isComplete())

    def next(self):
        if not self.pages.currentWidget().isComplete():
            return
        if self.pages.currentIndex() == 0:
            self.pages.setCurrentIndex(1)
            self.update_page()
        else:
            self.accept()

    def previous(self):
        self.pages.setCurrentIndex(0)
        self.update_page()

    def selections(self):
        return self.sources.paths()

    def target(self):
        return self.destination.target()
