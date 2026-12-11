import os
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QCoreApplication, QEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from coldvault.gui import Catalog, JobDialog, PlanDialog, Window  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def isolate_local_explorers(tmp_path, monkeypatch):
    from PySide6.QtCore import QDir, QStorageInfo

    monkeypatch.setattr(QStorageInfo, "mountedVolumes", lambda: [])
    monkeypatch.setattr(QDir, "homePath", lambda: str(tmp_path))


@pytest.fixture(autouse=True)
def release_widgets_before_application(app):
    yield
    for widget in app.topLevelWidgets():
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_job_runs_off_main_thread_and_propagates_result(app):
    main_thread = threading.get_ident()
    dialog = JobDialog(None, "Test", lambda control: (threading.get_ident(), 42))
    worker_thread, result = dialog.execute()
    assert worker_thread != main_thread
    assert result == 42
    assert not dialog.worker.isRunning()


def test_job_propagates_failure_without_losing_worker(app):
    def fail(control):
        raise OSError("Disque disparu")

    dialog = JobDialog(None, "Test", fail)
    with pytest.raises(OSError, match="Disque disparu"):
        dialog.execute()
    assert not dialog.worker.isRunning()


def test_failed_job_followed_by_progress(app):
    from coldvault.control import Progress

    def failed(control):
        raise OSError("Failure before next worker")

    with pytest.raises(OSError):
        JobDialog(None, "First", failed).execute()

    def following(control):
        control.callback(Progress("vérification", "photo", 10, 10, 10, 10, 1.0, 0))
        return "finished"

    assert JobDialog(None, "Second", following).execute() == "finished"


def test_application_starts_and_exits_cleanly_without_user_data():
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "coldvault.gui", "--smoke-test"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_plan_blocks_unknown_extras_and_requires_resume(app):
    base = {
        "total_files": 1,
        "total_bytes": 3,
        "copy_bytes": 3,
        "free_bytes": 99999999,
        "reserve_bytes": 16 * 1024 * 1024,
        "media_id": "TEST",
        "space_ok": True,
        "actions": [{"path": "data/file", "action": "copy"}],
        "unexpected_files": [],
        "incomplete_operations": [],
    }
    assert PlanDialog(None, base).execute_button.isEnabled()
    assert not PlanDialog(None, {**base, "space_ok": False}).execute_button.isEnabled()
    assert not PlanDialog(
        None, {**base, "unexpected_files": ["unknown"]}
    ).execute_button.isEnabled()
    resumed = PlanDialog(
        None,
        {
            **base,
            "incomplete_operations": [{"temporaries": {"data/file": "temp"}}],
            "unexpected_files": ["temp"],
        },
    )
    assert not resumed.execute_button.isEnabled()
    resumed.resume.setChecked(True)
    assert resumed.execute_button.isEnabled()


def select_paths(app, browser, paths):
    from PySide6.QtCore import QItemSelectionModel
    from PySide6.QtTest import QTest

    for _ in range(100):
        app.processEvents()
        if all(browser.model.index(str(p)).isValid() for p in paths):
            break
        QTest.qWait(10)
    browser.tree.clearSelection()
    for path in paths:
        index = browser.model.index(str(path))
        assert index.isValid(), path
        browser.tree.selectionModel().select(
            index, QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        )
    app.processEvents()


def test_source_explorer_mixed_selection_and_basket_across_directories(app, tmp_path):
    from coldvault.browsers import SourcePage

    folder = tmp_path / "Photos"
    folder.mkdir()
    file = tmp_path / "document.txt"
    file.write_bytes(b"document")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    other = elsewhere / "other.txt"
    other.write_bytes(b"other")
    page = SourcePage()
    page.browser.set_directory(tmp_path)
    assert not page.isComplete()
    select_paths(app, page.browser, [folder, file])
    assert set(page.paths()) == {str(folder), str(file)}
    assert page.isComplete()
    page.keep_selection()
    page.browser.set_directory(elsewhere)
    select_paths(app, page.browser, [other])
    assert set(page.paths()) == {str(folder), str(file), str(other)}
    page.basket.item(0).setSelected(True)
    page.remove_selection()
    assert len(page.paths()) == 1


def test_destination_explorer_category_boundary_and_safe_new_folder(app, tmp_path, monkeypatch):
    from coldvault.archive import initialize_archive
    from coldvault.browsers import ImportWizard, QInputDialog
    from coldvault.errors import ColdVaultError

    disk = tmp_path / "A"
    disk.mkdir()
    _, media = initialize_archive(disk, "A", "A", categories=("Famille", "Enfants"))
    folder = disk / "Archives/Enfants/Photos"
    folder.mkdir()
    wizard = ImportWizard(
        None, disk, media["media_id"], ("Famille", "Enfants"), task=lambda title, job: job(None)
    )
    page = wizard.destination
    page.category.setCurrentText("Enfants")
    assert page.target() == "Archives/Enfants"
    select_paths(app, page.browser, [folder])
    assert wizard.target() == "Archives/Enfants/Photos"
    with pytest.raises(ColdVaultError):
        page.browser.set_directory(disk)
    monkeypatch.setattr(QInputDialog, "getText", lambda *a: ("2027", True))
    page.new_folder()
    assert wizard.target() == "Archives/Enfants/Photos/2027"
    assert (folder / "2027").is_dir()
    assert page.browser.directory == (disk / "Archives/Enfants").resolve()
    assert page.browser.selected_paths() == [folder / "2027"]
    root_index = page.browser.model.index(str(disk / "Archives/Enfants"))
    assert page.browser.tree.rootIndex() == root_index
    assert page.browser.tree.isExpanded(page.browser.model.index(str(folder)))
    assert page.browser.address.isReadOnly()
    assert page.browser.model.isReadOnly()


def test_home_shows_only_volume_summary_and_readonly_archive_tree(app, tmp_path):
    from PySide6.QtWidgets import QPushButton

    from coldvault import archive
    from coldvault.gui import Catalog, Window

    disk = tmp_path / "FAMILLE_A"
    disk.mkdir()
    _, media = archive.initialize_archive(disk, "Hidden logical name", "Hidden physical label")
    window = Window(Catalog(tmp_path / "cache"))
    window.records = [Window.disk_record(disk, media["media_id"])]
    window.refresh()
    text = window.list.item(0).text()
    assert text == "FAMILLE_A · 0 fichiers · 0.0 o"
    assert "génération" not in text and media["media_id"] not in text
    assert window.browser.model.isReadOnly()
    assert window.browser.directory == (disk / "Archives").resolve()
    buttons = {b.text() for b in window.findChildren(QPushButton)}
    assert {"Nouvelle archive", "Ajouter des fichiers", "Vérifier l'archive"}.issubset(buttons)
    assert not {"Ouvrir un disque", "Exporter", "Afficher les outils des archives V1"} & buttons
    assert not hasattr(window, "details")
    selected = window.browser.model.index(str(disk / "Archives/Famille"))
    window.browser.tree.expand(selected)
    window.refresh(media["media_id"])
    assert window.browser.tree.isExpanded(selected)  # La découverte ne replie pas l'arbre.
    window.close()


def test_graphical_creation_multiselect_custom_category_verification_and_restart(
    app, tmp_path, monkeypatch
):
    from coldvault import archive, gui

    disk = tmp_path / "FAMILLE_A"
    disk.mkdir()
    folder = tmp_path / "Photos"
    folder.mkdir()
    (folder / "photo.txt").write_bytes(b"photo")
    file = tmp_path / "note.txt"
    file.write_bytes(b"note")
    failures = []
    monkeypatch.setattr(gui.QMessageBox, "critical", lambda *a: failures.append(a[2]))
    monkeypatch.setattr(gui.QMessageBox, "information", lambda *a: None)
    monkeypatch.setattr(
        gui.QMessageBox,
        "question",
        lambda *a: pytest.fail("Aucune confirmation supplémentaire attendue"),
    )
    create_type, wizard_type = gui.NewArchiveDialog, gui.ImportWizard

    def new(parent, categories):
        dialog = create_type(parent, categories)
        dialog.destination.setText(str(disk))
        dialog.categories = ("Famille", "Enfants")
        dialog.exec = lambda: QDialog.DialogCode.Accepted
        return dialog

    def wizard(parent, destination, media_id, categories, **kwargs):
        dialog = wizard_type(parent, destination, media_id, categories, **kwargs)
        dialog.sources.browser.set_directory(tmp_path)
        select_paths(app, dialog.sources.browser, [folder, file])
        dialog.destination.category.setCurrentText("Enfants")
        dialog.exec = lambda: QDialog.DialogCode.Accepted
        return dialog

    original_exec = gui.QDialog.exec
    monkeypatch.setattr(
        gui.QDialog,
        "exec",
        lambda dialog: (
            QDialog.DialogCode.Accepted
            if dialog.windowTitle()
            in {"Vérifier l'archive", "Archive conforme", "Différences détectées"}
            else original_exec(dialog)
        ),
    )
    monkeypatch.setattr(gui, "NewArchiveDialog", new)
    monkeypatch.setattr(gui, "ImportWizard", wizard)
    window = Window(Catalog(tmp_path / "cache"))
    window.initialize_progressive()
    assert not failures
    assert window.records[0]["name"] == "FAMILLE_A"
    assert window.catalog.load_categories() == ("Famille", "Enfants")
    window.add_files()
    assert not failures
    assert (disk / "Archives/Enfants/Photos/photo.txt").read_bytes() == b"photo"
    assert (disk / "Archives/Enfants/note.txt").read_bytes() == b"note"
    assert window.records[0]["total_files"] == 2
    window.check_progressive()
    assert not failures
    assert window.records[0]["state"] == "fully_verified"
    assert "Conforme" in window.state.text()
    assert list((disk / "Rapports").glob("*.json"))
    window.close()
    reopened = Window(Catalog(tmp_path / "cache"))
    reopened.startup()
    assert len(reopened.records) == 1
    assert reopened.records[0]["name"] == "FAMILLE_A"
    assert reopened.records[0]["connected"]
    assert archive.verify_archive(disk, reopened.records[0]["media_id"]).ok
    reopened.close()


def test_catalog_categories_and_disconnected_archive(app, tmp_path):
    from coldvault import archive

    disk = tmp_path / "A"
    disk.mkdir()
    _, media = archive.initialize_archive(disk, "A", "A")
    record = Window.disk_record(disk, media["media_id"])
    catalog = Catalog(tmp_path / "cache")
    catalog.save([record])
    catalog.save_categories(("Famille", "Projets"))
    assert catalog.load()[0]["media_id"] == media["media_id"]
    assert catalog.load_categories() == ("Famille", "Projets")
    disk.rename(tmp_path / "disconnected")
    from coldvault.control import Control

    records = Window.scan(catalog.load(), Control())
    assert not records[0]["connected"]
    window = Window(catalog)
    window.records = records
    window.refresh()
    assert not window.actions[1].isEnabled()
    assert not window.actions[2].isEnabled()
    assert "Reconnectez" in window.state.text()
    window.close()


def test_wizard_displays_both_explorers_and_keeps_selection(app, tmp_path):
    from coldvault.archive import initialize_archive
    from coldvault.browsers import ImportWizard

    disk = tmp_path / "A"
    disk.mkdir()
    _, media = initialize_archive(disk, "A", "A")
    source = tmp_path / "source.txt"
    source.write_bytes(b"selected")
    wizard = ImportWizard(
        None,
        disk,
        media["media_id"],
        ("Famille", "Remy", "Angelique"),
        task=lambda title, job: job(None),
    )
    wizard.sources.browser.set_directory(tmp_path)
    wizard.show()
    app.processEvents()
    assert not wizard.forward.isEnabled()
    assert wizard.forward.text() == "Suivant"
    assert wizard.cancel.text() == "Annuler"
    assert wizard.cancel.geometry().right() < wizard.forward.geometry().left()
    assert wizard.forward.geometry().right() >= wizard.width() - 25
    assert not wizard.back.isVisible()
    select_paths(app, wizard.sources.browser, [source])
    assert wizard.forward.isEnabled()
    wizard.next()
    app.processEvents()
    assert wizard.pages.currentWidget() is wizard.destination
    assert wizard.forward.text() == "Importer"
    assert wizard.back.isVisible()
    assert wizard.back.geometry().left() < 25
    assert wizard.cancel.geometry().right() < wizard.forward.geometry().left()
    assert wizard.forward.geometry().right() >= wizard.width() - 25
    assert wizard.target() == "Archives/Famille"
    wizard.previous()
    assert wizard.selections() == [str(source)]
    wizard.close()


def test_discovery_does_not_adopt_changed_reference(app, tmp_path):
    from dataclasses import replace

    from coldvault import archive
    from coldvault.control import Control

    disk = tmp_path / "A"
    disk.mkdir()
    original, media = archive.initialize_archive(disk, "A", "A")
    record = Window.disk_record(disk, media["media_id"])
    modified = replace(original, name="Changed externally")
    (disk / archive.HISTORY / modified.filename).write_bytes(modified.to_bytes())
    (disk / archive.CURRENT).write_bytes(modified.to_bytes())
    found = Window.scan([record], Control())
    assert found[0]["manifest_sha256"] == original.digest
    assert not found[0]["connected"]
    assert "inattendue" in found[0]["issue"]


def test_discovery_avoids_reloading_unchanged_manifest_and_detects_new_jobs(
    app, tmp_path, monkeypatch
):
    from coldvault import archive
    from coldvault.control import Control

    disk = tmp_path / "A"
    disk.mkdir()
    _, media = archive.initialize_archive(disk, "A", "A")
    record = Window.disk_record(disk, media["media_id"])
    original = Window.disk_record
    calls = []

    def loaded(*args):
        calls.append(args[0])
        return original(*args)

    monkeypatch.setattr(Window, "disk_record", staticmethod(loaded))
    assert Window.scan([record], Control())[0]["connected"]
    assert not calls
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"interrupted")
    plan = archive.plan_selection(disk, media["media_id"], [source], "Archives/Famille")
    control = Control()
    control.callback = lambda event: control.cancel()
    from coldvault.errors import Cancelled

    with pytest.raises(Cancelled):
        archive.import_files(disk, media["media_id"], plan, control=control)
    record = Window.scan([record], Control())[0]
    assert calls and record["pending"]


def test_direct_import_summary_counts_identical_files_and_blocks_conflicts(
    app, tmp_path, monkeypatch
):
    from coldvault import archive, gui

    disk = tmp_path / "A"
    disk.mkdir()
    _, media = archive.initialize_archive(disk, "A", "A")
    sources = tmp_path / "sources"
    sources.mkdir()
    files = [sources / f"file-{i}.txt" for i in range(8)]
    for i, file in enumerate(files):
        file.write_text(f"content {i}")
    initial = archive.plan_selection(disk, media["media_id"], files[:3], "Archives/Famille")
    archive.import_files(disk, media["media_id"], initial)
    wizard_type = gui.ImportWizard
    messages, failures = [], []
    monkeypatch.setattr(gui.QMessageBox, "information", lambda *a: messages.append(a[2]))
    monkeypatch.setattr(gui.QMessageBox, "critical", lambda *a: failures.append(a[2]))
    monkeypatch.setattr(gui.QMessageBox, "question", lambda *a: pytest.fail("Pas de confirmation"))

    def wizard(parent, destination, media_id, categories, **kwargs):
        dialog = wizard_type(parent, destination, media_id, categories, **kwargs)
        dialog.sources.browser.set_directory(sources)
        select_paths(app, dialog.sources.browser, files)
        dialog.exec = lambda: QDialog.DialogCode.Accepted
        return dialog

    monkeypatch.setattr(gui, "ImportWizard", wizard)
    window = Window(Catalog(tmp_path / "cache"))
    window.records = [Window.disk_record(disk, media["media_id"])]
    window.refresh()
    window.add_files()
    assert not failures
    assert messages[-1] == "5 / 8 fichiers importés\n3 / 8 fichiers identiques (ignorés)"
    assert window.records[0]["total_files"] == 8
    window.add_files()
    assert messages[-1] == "0 / 8 fichiers importés\n8 / 8 fichiers identiques (ignorés)"
    before = (disk / archive.CURRENT).read_bytes()
    files[0].write_text("different")
    messages.clear()
    window.add_files()
    assert failures and "file-0.txt" in failures[-1]
    assert not messages
    assert (disk / archive.CURRENT).read_bytes() == before
    assert (disk / "Archives/Famille/file-0.txt").read_text() == "content 0"
    window.close()


def test_archive_tree_move_delete_and_restore_update_manifest(app, tmp_path, monkeypatch):
    from coldvault import archive, gui

    disk, source = tmp_path / "A", tmp_path / "source"
    disk.mkdir()
    (source / "Photos").mkdir(parents=True)
    (source / "Photos/photo").write_bytes(b"picture")
    _, media = archive.initialize_archive(disk, "A", "A")
    archive.import_files(
        disk,
        media["media_id"],
        archive.plan_import(disk, media["media_id"], source, "Archives/Famille"),
    )
    window = Window(Catalog(tmp_path / "cache"))
    window.records = [Window.disk_record(disk, media["media_id"])]
    window.refresh()
    failures, confirmations = [], []
    monkeypatch.setattr(gui.QMessageBox, "critical", lambda *a: failures.append(a[2]))
    monkeypatch.setattr(gui.QMessageBox, "information", lambda *a: None)
    monkeypatch.setattr(
        gui.QMessageBox,
        "question",
        lambda *a: (confirmations.append(a[2]), gui.QMessageBox.StandardButton.Yes)[1],
    )
    move_type, trash_type = gui.MoveDialog, gui.TrashDialog

    def move(parent, record, task, **kwargs):
        dialog = move_type(parent, record, task, **kwargs)
        dialog.destination.category.setCurrentText("Remy")
        dialog.exec = lambda: QDialog.DialogCode.Accepted
        return dialog

    def trash(parent, items):
        dialog = trash_type(parent, items)
        assert not dialog.restore.isEnabled()
        dialog.table.selectRow(0)
        assert dialog.restore.isEnabled()
        dialog.exec = lambda: QDialog.DialogCode.Accepted
        return dialog

    monkeypatch.setattr(gui, "MoveDialog", move)
    monkeypatch.setattr(gui, "TrashDialog", trash)
    select_paths(app, window.browser, [disk / "Archives/Famille"])
    assert not window.move_button.isEnabled() and not window.delete_button.isEnabled()
    select_paths(app, window.browser, [disk / "Archives/Famille/Photos"])
    assert window.move_button.isEnabled() and window.delete_button.isEnabled()
    window.move_selected()
    assert not failures
    assert (disk / "Archives/Remy/Photos/photo").read_bytes() == b"picture"
    assert window.records[0]["generation"] == 3
    select_paths(app, window.browser, [disk / "Archives/Remy/Photos"])
    window.delete_selected()
    assert not failures and confirmations
    assert "récupérables" in confirmations[-1]
    assert not (disk / "Archives/Remy/Photos").exists()
    assert window.records[0]["total_files"] == 0
    window.open_trash()
    assert not failures
    assert (disk / "Archives/Remy/Photos/photo").read_bytes() == b"picture"
    assert window.records[0]["total_files"] == 1
    assert window.records[0]["generation"] == 5
    assert archive.verify_archive(disk, media["media_id"]).ok
    window.close()


def test_delete_cancel_and_resume_interrupted_edit(app, tmp_path, monkeypatch):
    from coldvault import archive, gui, mutations
    from coldvault.control import Control
    from coldvault.errors import Cancelled

    disk = tmp_path / "A"
    disk.mkdir()
    source = tmp_path / "note"
    source.write_bytes(b"note")
    _, media = archive.initialize_archive(disk, "A", "A")
    archive.import_files(
        disk,
        media["media_id"],
        archive.plan_selection(disk, media["media_id"], [source], "Archives/Famille"),
    )
    before = (disk / archive.CURRENT).read_bytes()
    window = Window(Catalog(tmp_path / "cache"))
    window.records = [Window.disk_record(disk, media["media_id"])]
    window.refresh()
    monkeypatch.setattr(gui.QMessageBox, "question", lambda *a: gui.QMessageBox.StandardButton.No)
    select_paths(app, window.browser, [disk / "Archives/Famille/note"])
    window.delete_selected()
    assert (disk / archive.CURRENT).read_bytes() == before
    plan = mutations.plan_delete(disk, media["media_id"], ["Archives/Famille/note"])
    control = Control()
    control.callback = lambda event: control.cancel() if event.phase == "déplacement" else None
    with pytest.raises(Cancelled):
        mutations.execute(disk, media["media_id"], plan, control=control)
    window.apply_disk(disk, media["media_id"])
    assert not window.resume_edit_button.isHidden()
    assert not window.actions[1].isEnabled() and not window.actions[2].isEnabled()
    assert not window.delete_button.isEnabled()
    window.resume_archive_mutation()
    assert window.records[0]["total_files"] == 0
    assert window.resume_edit_button.isHidden()
    assert archive.verify_archive(disk, media["media_id"]).ok
    window.close()
