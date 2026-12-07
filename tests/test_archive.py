"""Tous les supports de ces tests sont des dossiers de tmp_path, jamais des HDD."""

from dataclasses import replace

import pytest

from coldvault import archive
from coldvault.control import Control
from coldvault.engine import initialize_media
from coldvault.errors import Cancelled, ColdVaultError, Conflict, UnsafePath
from coldvault.io import Tree
from coldvault.manifest import Manifest


@pytest.fixture
def setup_archive(tmp_path):
    disk = tmp_path / "A"
    disk.mkdir()
    manifest, media = archive.initialize_archive(disk, "Famille", "FAMILLE_A")
    return disk, manifest, media["media_id"]


def add(tmp_path, disk, media_id, name="source", target="Archives/Famille", data=b"family"):
    source = tmp_path / name
    source.mkdir()
    (source / f"{name}.txt").write_bytes(data)
    plan = archive.plan_import(disk, media_id, source, target)
    return archive.import_files(disk, media_id, plan), source


def test_empty_initialization_and_distinct_identities(setup_archive):
    disk, manifest, media_id = setup_archive
    assert manifest.total_files == manifest.total_bytes == 0
    assert manifest.archive_id != media_id
    assert manifest.generation == 1
    assert (disk / archive.CURRENT).read_bytes() == manifest.to_bytes()
    assert (disk / archive.HISTORY / manifest.filename).read_bytes() == manifest.to_bytes()
    for category in archive.CATEGORIES:
        assert (disk / "Archives" / category).is_dir()
    assert archive.archive_status(disk, media_id)["state"] == "imports_verified_only"
    assert archive.verify_archive(disk, media_id).ok


def test_initialization_refuses_user_files_and_wrong_root(tmp_path):
    (tmp_path / "precious").write_bytes(b"never change")
    with pytest.raises(Conflict):
        archive.initialize_archive(tmp_path, "Archive", "A")
    assert not (tmp_path / ".coldvault").exists()
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(Conflict):
        archive.initialize_archive(empty, "Archive", "A", expected_root_id=(0, 0))
    assert not list(empty.iterdir())


def test_successive_imports_categories_history_without_old_hashes(
    setup_archive, tmp_path, monkeypatch
):
    disk, initial, media_id = setup_archive
    original_hash = archive.hash_file
    touched = []

    def hashing(tree, relative, *args, **kwargs):
        touched.append((tree.root, relative))
        return original_hash(tree, relative, *args, **kwargs)

    monkeypatch.setattr(archive, "hash_file", hashing)
    manifests = [initial]
    for i, category in enumerate(archive.CATEGORIES):
        touched.clear()
        manifest, source = add(tmp_path, disk, media_id, f"source{i}", f"Archives/{category}")
        assert all(root != disk for root, _ in touched)  # pas de rehash des anciens
        assert (source / f"source{i}.txt").read_bytes() == b"family"
        assert manifest.parent_sha256 == manifests[-1].digest
        manifests.append(manifest)
    assert manifest.total_files == 3
    assert len(list((disk / archive.HISTORY).glob("*.json"))) == 4
    assert archive.verify_archive(disk, media_id).ok
    for source in tmp_path.glob("source*"):
        source.rename(tmp_path / f"unavailable-{source.name}")
    assert archive.verify_archive(disk, media_id).ok


def test_duplicates_conflicts_and_unexpected_never_adopted(setup_archive, tmp_path):
    disk, _, media_id = setup_archive
    manifest, source = add(tmp_path, disk, media_id)
    plan = archive.plan_import(disk, media_id, source, "Archives/Famille")
    assert plan.identical == ("Archives/Famille/source.txt",)
    assert not plan.new and not plan.conflicts
    assert archive.import_files(disk, media_id, plan).digest == manifest.digest
    (source / "source.txt").write_bytes(b"changed")
    plan = archive.plan_import(disk, media_id, source, "Archives/Famille")
    assert plan.conflicts
    with pytest.raises(Conflict):
        archive.import_files(disk, media_id, plan)
    assert (disk / "Archives/Famille/source.txt").read_bytes() == b"family"
    (disk / "Archives/Remy/source.txt").write_bytes(b"changed")
    plan = archive.plan_import(disk, media_id, source, "Archives/Remy")
    assert plan.conflicts and not plan.new
    # Résoudre par autre destination, conservation de la structure relative.
    plan = archive.plan_import(disk, media_id, source, "Archives/Remy/Autre")
    assert archive.import_files(disk, media_id, plan).total_files == 2


def test_interruption_preserves_reference_and_resume_rehashes(setup_archive, tmp_path):
    disk, initial, media_id = setup_archive
    source = tmp_path / "source"
    source.mkdir()
    (source / "a").write_bytes(b"a" * 100)
    (source / "b").write_bytes(b"b" * 100)
    plan = archive.plan_import(disk, media_id, source, "Archives/Famille")
    control = Control()
    control.callback = lambda event: control.cancel() if event.phase == "copie" else None
    with pytest.raises(Cancelled):
        archive.import_files(disk, media_id, plan, control=control)
    assert (disk / archive.CURRENT).read_bytes() == initial.to_bytes()
    assert not archive.verify_archive(disk, media_id).ok
    with pytest.raises(Conflict, match="interrompu"):
        archive.plan_import(disk, media_id, source, "Archives/Famille")
    result = archive.import_files(disk, media_id, resume_source=source)
    assert result.total_files == 2
    assert archive.verify_archive(disk, media_id).ok
    assert list((disk / ".coldvault/residuals").iterdir())
    with Tree(disk) as tree:
        assert not archive.pending_operations(tree)


def test_failure_after_first_final_and_after_history_publication(
    setup_archive, tmp_path, monkeypatch
):
    disk, initial, media_id = setup_archive
    source = tmp_path / "source"
    source.mkdir()
    (source / "a").write_bytes(b"a")
    (source / "b").write_bytes(b"b")
    plan = archive.plan_import(disk, media_id, source, "Archives/Famille")
    original = Tree.replace_current
    monkeypatch.setattr(Tree, "replace_current", lambda *a: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        archive.import_files(disk, media_id, plan)
    assert (disk / archive.CURRENT).read_bytes() == initial.to_bytes()
    assert (disk / archive.HISTORY / plan.candidate.filename).exists()
    monkeypatch.setattr(Tree, "replace_current", original)
    assert (
        archive.import_files(disk, media_id, resume_source=source).digest == plan.candidate.digest
    )
    assert archive.verify_archive(disk, media_id).ok


def test_manual_changes_detected_without_adoption(setup_archive, tmp_path):
    disk, _, media_id = setup_archive
    manifest, _ = add(tmp_path, disk, media_id)
    archive.verify_archive(disk, media_id)
    path = disk / manifest.files[0].path
    path.write_bytes(b"FAMILY")  # même taille
    extra = disk / "Archives/Famille/extra"
    extra.write_bytes(b"unexpected")
    report = archive.verify_archive(disk, media_id, reference=manifest)
    assert {r.status for r in report.results} == {"hash_mismatch", "extra"}
    path.rename(path.with_name("moved"))
    report = archive.verify_archive(disk, media_id, reference=manifest)
    assert "missing" in {r.status for r in report.results}
    assert (disk / archive.CURRENT).read_bytes() == manifest.to_bytes()
    assert archive.archive_status(disk, media_id)["state"] != "fully_verified"


def test_replicate_update_and_verify_independent_media(setup_archive, tmp_path, monkeypatch):
    disk, _, media_id = setup_archive
    manifest, _ = add(tmp_path, disk, media_id)
    b = tmp_path / "B"
    b.mkdir()
    with pytest.raises(Conflict, match="entièrement"):
        archive.replicate_archive(disk, media_id, b)
    assert not list(b.iterdir())
    assert archive.verify_archive(disk, media_id).ok
    copied, physical_b, report = archive.replicate_archive(disk, media_id, b)
    assert copied.to_bytes() == manifest.to_bytes()
    assert physical_b["media_id"] != media_id
    assert physical_b["archive_id"] == manifest.archive_id
    assert report.ok and report.media_id == physical_b["media_id"]
    assert archive.verify_archive(b, physical_b["media_id"], reference=manifest).ok
    assert {p.name for p in (b / archive.HISTORY).iterdir()} == {
        p.name for p in (disk / archive.HISTORY).iterdir()
    }
    new, _ = add(tmp_path, disk, media_id, name="new")
    assert archive.archive_status(disk, media_id)["state"] == "changed_since_verification"
    archive.verify_archive(disk, media_id)
    transferred = []
    original = archive._transfer

    def transfer(*args, **kwargs):
        transferred.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(archive, "_transfer", transfer)
    copied, _, report = archive.replicate_archive(disk, media_id, b, physical_b["media_id"])
    assert transferred == ["Archives/Famille/new.txt"]
    assert report.ok and copied.digest == new.digest
    assert (b / archive.CURRENT).read_bytes() == (disk / archive.CURRENT).read_bytes()


def test_replication_corruption_and_incomplete_B(setup_archive, tmp_path):
    disk, _, media_id = setup_archive
    manifest, _ = add(tmp_path, disk, media_id)
    archive.verify_archive(disk, media_id)
    b = tmp_path / "B"
    b.mkdir()
    identity = initialize_media(b, manifest, "B")
    (b / "Archives/Famille").mkdir(parents=True)
    path = b / manifest.files[0].path
    path.write_bytes(b"broken")
    with pytest.raises(Conflict, match="altérée"):
        archive.replicate_archive(disk, media_id, b, identity["media_id"])
    assert path.read_bytes() == b"broken"
    assert not (b / archive.CURRENT).exists()


def test_replication_interrupted_resume(setup_archive, tmp_path):
    disk, _, media_id = setup_archive
    manifest, _ = add(tmp_path, disk, media_id)
    archive.verify_archive(disk, media_id)
    b = tmp_path / "B"
    b.mkdir()
    identity = initialize_media(b, manifest, "B")
    control = Control()
    control.callback = lambda event: control.cancel()
    with pytest.raises(Cancelled):
        archive.replicate_archive(disk, media_id, b, identity["media_id"], control=control)
    assert not (b / archive.CURRENT).exists()
    result, _, report = archive.replicate_archive(
        disk, media_id, b, identity["media_id"], resume=True
    )
    assert report.ok and result.digest == manifest.digest


def test_wrong_identity_paths_case_links_and_plan_staleness(setup_archive, tmp_path):
    disk, _, media_id = setup_archive
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"safe")
    for target in ("../outside", "Archives/Other", "Archives/Famille/../../outside"):
        with pytest.raises(UnsafePath):
            archive.plan_import(disk, media_id, source, target)
    with pytest.raises(ColdVaultError):
        archive.plan_import(disk, "wrong", source, "Archives/Famille")
    plan = archive.plan_import(disk, media_id, source, "Archives/Famille")
    add(tmp_path, disk, media_id, "other")
    with pytest.raises(Conflict, match="périmé"):
        archive.import_files(disk, media_id, plan)
    fresh = archive.plan_import(disk, media_id, source, "Archives/Famille")
    archive.import_files(disk, media_id, fresh)
    different = tmp_path / "different"
    different.mkdir()
    (different / "FILE").write_bytes(b"collision")
    with pytest.raises(UnsafePath):
        archive.plan_import(disk, media_id, different, "Archives/Famille")
    assert Manifest.from_bytes(plan.candidate.to_bytes()).format_version == 2
    with pytest.raises(ColdVaultError):
        replace(plan.candidate, roots=("Other",)).validate()


def test_source_deletion_never_deletes_archive_and_export_is_independent(setup_archive, tmp_path):
    disk, _, media_id = setup_archive
    manifest, source = add(tmp_path, disk, media_id)
    (source / "source.txt").unlink()  # La source temporaire du test uniquement.
    plan = archive.plan_import(disk, media_id, source, "Archives/Famille")
    assert archive.import_files(disk, media_id, plan).digest == manifest.digest
    assert (disk / manifest.files[0].path).read_bytes() == b"family"
    archive.verify_archive(disk, media_id)
    output = tmp_path / "exports"
    output.mkdir()
    count = archive.export_archive(disk, media_id, output)
    assert count == len(list(output.iterdir()))
    assert (output / manifest.filename).read_bytes() == manifest.to_bytes()
    assert (output / f"{manifest.filename}.sha256").read_text().startswith(manifest.digest)
    with pytest.raises(Conflict):
        archive.export_archive(disk, media_id, output)
    with pytest.raises(UnsafePath):
        archive.export_archive(disk, media_id, disk / "Rapports")


def test_space_identity_and_symlinks_fail_without_writes(setup_archive, tmp_path, monkeypatch):
    import shutil

    disk, manifest, media_id = setup_archive
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"data")
    before = sorted(p.relative_to(disk) for p in disk.rglob("*"))
    with pytest.raises(ColdVaultError):
        archive.import_files(disk, "wrong")
    assert sorted(p.relative_to(disk) for p in disk.rglob("*")) == before
    monkeypatch.setattr(
        archive.shutil, "disk_usage", lambda root: shutil._ntuple_diskusage(1, 1, 0)
    )
    with pytest.raises(ColdVaultError, match="insuffisant"):
        archive.plan_import(disk, media_id, source, "Archives/Famille")
    assert (disk / archive.CURRENT).read_bytes() == manifest.to_bytes()
    try:
        (source / "link").symlink_to(source / "file")
    except OSError:
        pytest.skip("Création de liens non autorisée sur cet OS")
    with pytest.raises(UnsafePath):
        archive.plan_import(disk, media_id, source, "Archives/Famille")


def test_source_corruption_during_replication_never_publishes_B(setup_archive, tmp_path):
    disk, manifest, media_id = setup_archive
    manifest, _ = add(tmp_path, disk, media_id)
    archive.verify_archive(disk, media_id)
    (disk / manifest.files[0].path).write_bytes(b"BROKEN")
    b = tmp_path / "B"
    b.mkdir()
    with pytest.raises(ColdVaultError):
        archive.replicate_archive(disk, media_id, b)
    assert not (b / archive.CURRENT).exists()
    assert not (b / manifest.files[0].path).exists()


def test_init_publication_failure_can_resume(tmp_path, monkeypatch):
    original = Tree.replace_current
    monkeypatch.setattr(Tree, "replace_current", lambda *a: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        archive.initialize_archive(tmp_path, "Famille", "A")
    with Tree(tmp_path) as tree:
        job = archive.pending_operations(tree)[0]
    monkeypatch.setattr(Tree, "replace_current", original)
    manifest = archive.resume_initialization(tmp_path, job["media_id"])
    assert manifest.generation == 1 and not manifest.files
    assert archive.verify_archive(tmp_path, job["media_id"]).ok


def test_verification_reads_full_file_even_with_wrong_size(setup_archive, tmp_path, monkeypatch):
    from coldvault import engine

    disk, _, media_id = setup_archive
    manifest, _ = add(tmp_path, disk, media_id)
    (disk / manifest.files[0].path).write_bytes(b"a completely different length")
    touched = []
    original = engine.hash_file

    def hashing(tree, relative, *args, **kwargs):
        touched.append(relative)
        return original(tree, relative, *args, **kwargs)

    monkeypatch.setattr(engine, "hash_file", hashing)
    report = archive.verify_archive(disk, media_id)
    assert touched == [manifest.files[0].path]
    assert report.results[0].status == "size_mismatch"


def test_racing_unexpected_file_is_not_adopted(setup_archive, tmp_path):
    disk, initial, media_id = setup_archive
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"same content")
    plan = archive.plan_import(disk, media_id, source, "Archives/Famille")
    (disk / "Archives/Famille/file").write_bytes(b"same content")
    with pytest.raises(Conflict, match="apparu"):
        archive.import_files(disk, media_id, plan)
    assert (disk / archive.CURRENT).read_bytes() == initial.to_bytes()


def test_replication_resume_after_A_advances(setup_archive, tmp_path):
    disk, _, media_id = setup_archive
    old, _ = add(tmp_path, disk, media_id)
    archive.verify_archive(disk, media_id)
    b = tmp_path / "B"
    b.mkdir()
    identity = initialize_media(b, old, "B")
    control = Control()
    control.callback = lambda event: control.cancel()
    with pytest.raises(Cancelled):
        archive.replicate_archive(disk, media_id, b, identity["media_id"], control=control)
    current, _ = add(tmp_path, disk, media_id, "later")
    archive.verify_archive(disk, media_id)
    plan = archive.plan_replication(disk, media_id, b, identity["media_id"])
    assert plan["generation"] == old.generation
    assert plan["source_generation"] == current.generation
    result, _, report = archive.replicate_archive(
        disk,
        media_id,
        b,
        identity["media_id"],
        resume=True,
        expected_manifest_sha256=plan["manifest_sha256"],
    )
    assert result.digest == old.digest and report.ok
    result, _, report = archive.replicate_archive(disk, media_id, b, identity["media_id"])
    assert result.digest == current.digest and report.ok


def test_cloned_physical_marker_refused_before_destination_write(setup_archive, tmp_path):
    disk, _, media_id = setup_archive
    add(tmp_path, disk, media_id)
    archive.verify_archive(disk, media_id)
    b = tmp_path / "B"
    (b / ".coldvault").mkdir(parents=True)
    (b / archive.MARKER).write_bytes((disk / archive.MARKER).read_bytes())
    before = sorted(p.relative_to(b) for p in b.rglob("*"))
    with pytest.raises(Conflict, match="identifiant physique"):
        archive.replicate_archive(disk, media_id, b, media_id)
    assert sorted(p.relative_to(b) for p in b.rglob("*")) == before


def test_configurable_categories_preserve_old_references(tmp_path):
    disk = tmp_path / "disk"
    disk.mkdir()
    initial, media = archive.initialize_archive(
        disk, "disk", "disk", categories=("Famille", "Enfants")
    )
    assert (disk / "Archives/Enfants").is_dir()
    assert not (disk / "Archives/Remy").exists()
    manifest, _ = add(tmp_path, disk, media["media_id"], target="Archives/Enfants")
    archive.verify_archive(disk, media["media_id"])
    changed = archive.configure_categories(
        disk, media["media_id"], ("Famille", "Enfants", "Projets")
    )
    assert changed.files == manifest.files
    assert changed.parent_sha256 == manifest.digest
    assert (disk / "Archives/Projets").is_dir()
    assert (disk / archive.HISTORY / initial.filename).read_bytes() == initial.to_bytes()
    assert archive.archive_status(disk, media["media_id"])["state"] == "changed_since_verification"
    with pytest.raises(Conflict):
        archive.configure_categories(disk, media["media_id"], ("Famille",))
    for names in (("Enfants", "enfants"), ("../escape",), ("NUL",), ()):
        with pytest.raises(ColdVaultError):
            archive.configure_categories(disk, media["media_id"], names)
    archive.verify_archive(disk, media["media_id"])
    b = tmp_path / "B"
    b.mkdir()
    copied, physical, report = archive.replicate_archive(disk, media["media_id"], b)
    assert copied.digest == changed.digest and report.ok
    assert (b / "Archives/Projets").is_dir()
    assert archive.verify_archive(b, physical["media_id"]).ok


def test_mixed_selection_names_subtrees_empty_directories_and_duplicates(setup_archive, tmp_path):
    disk, _, media_id = setup_archive
    folder = tmp_path / "Photos"
    (folder / "nested").mkdir(parents=True)
    (folder / "empty").mkdir()
    (folder / "nested/a.jpg").write_bytes(b"photo")
    file = tmp_path / "loose.txt"
    file.write_bytes(b"note")
    plan = archive.plan_selection(
        disk, media_id, [folder, file, folder / "nested/a.jpg", file], "Archives/Famille"
    )
    assert set(plan.new) == {"Archives/Famille/Photos/nested/a.jpg", "Archives/Famille/loose.txt"}
    result = archive.import_files(disk, media_id, plan)
    assert result.total_files == 2
    assert (disk / "Archives/Famille/Photos/empty").is_dir()
    assert file.read_bytes() == b"note"
    duplicate = archive.plan_selection(disk, media_id, [folder, file], "Archives/Famille")
    assert len(duplicate.identical) == 2 and not duplicate.new and not duplicate.directories
    assert archive.import_files(disk, media_id, duplicate).digest == result.digest
    assert archive.verify_archive(disk, media_id).ok


def test_selection_ambiguous_names_and_archive_sources_rejected(setup_archive, tmp_path):
    disk, initial, media_id = setup_archive
    files = []
    for name in ("one", "two"):
        folder = tmp_path / name
        folder.mkdir()
        file = folder / "same.txt"
        file.write_bytes(name.encode())
        files.append(file)
    with pytest.raises(UnsafePath):
        archive.plan_selection(disk, media_id, files, "Archives/Famille")
    with pytest.raises(UnsafePath):
        archive.plan_selection(disk, media_id, [disk / archive.CURRENT], "Archives/Famille")
    with pytest.raises(UnsafePath):
        archive.plan_selection(disk, media_id, [tmp_path], "Archives/Famille")
    assert (disk / archive.CURRENT).read_bytes() == initial.to_bytes()


def test_selection_resume_restores_mapping_for_multiple_roots(setup_archive, tmp_path):
    disk, initial, media_id = setup_archive
    folder = tmp_path / "Images"
    folder.mkdir()
    (folder / "a").write_bytes(b"a" * 100)
    loose = tmp_path / "loose"
    loose.write_bytes(b"b" * 100)
    plan = archive.plan_selection(disk, media_id, [folder, loose], "Archives/Remy")
    control = Control()
    control.callback = lambda event: control.cancel() if event.phase == "copie" else None
    with pytest.raises(Cancelled):
        archive.import_files(disk, media_id, plan, control=control)
    assert (disk / archive.CURRENT).read_bytes() == initial.to_bytes()
    result = archive.import_files(disk, media_id, resume=True)
    assert result.total_files == 2
    assert (disk / "Archives/Remy/Images/a").read_bytes() == b"a" * 100
    assert (disk / "Archives/Remy/loose").read_bytes() == b"b" * 100
    assert archive.verify_archive(disk, media_id).ok


def test_explicit_folder_creation_cannot_escape_or_overwrite(setup_archive, tmp_path):
    disk, initial, media_id = setup_archive
    archive.create_folder(disk, media_id, "Archives/Angelique/Voyages/2027")
    assert (disk / "Archives/Angelique/Voyages/2027").is_dir()
    assert (disk / archive.CURRENT).read_bytes() == initial.to_bytes()
    with pytest.raises(Conflict):
        archive.create_folder(disk, media_id, "Archives/Angelique/Voyages/2027")
    for path in ("Archives/Other", "Archives/Angelique/../outside", "Manifestes/new"):
        with pytest.raises(UnsafePath):
            archive.create_folder(disk, media_id, path)
    with pytest.raises(UnsafePath):
        archive.create_folder(disk, media_id, "Archives/Angelique/voyages/new")


def test_category_configuration_resumes_after_publication_failure(setup_archive, monkeypatch):
    disk, previous, media_id = setup_archive
    original = Tree.replace_current
    monkeypatch.setattr(Tree, "replace_current", lambda *a: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        archive.configure_categories(disk, media_id, (*archive.CATEGORIES, "Enfants"))
    assert (disk / archive.CURRENT).read_bytes() == previous.to_bytes()
    monkeypatch.setattr(Tree, "replace_current", original)
    result = archive.resume_categories(disk, media_id)
    assert "Enfants" in result.archive_categories
    assert archive.verify_archive(disk, media_id).ok


def test_resume_preserves_ignored_file_count_for_the_import_summary(setup_archive, tmp_path):
    disk, _, media_id = setup_archive
    source = tmp_path / "sources"
    source.mkdir()
    first, second = source / "first", source / "second"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    plan = archive.plan_selection(disk, media_id, [first], "Archives/Famille")
    archive.import_files(disk, media_id, plan)
    plan = archive.plan_selection(disk, media_id, [first, second], "Archives/Famille")
    control = Control()
    control.callback = lambda event: control.cancel()
    with pytest.raises(Cancelled):
        archive.import_files(disk, media_id, plan, control=control)
    with Tree(disk) as tree:
        job = archive.pending_operations(tree)[0]
    assert job["identical_files"] == 1
    assert len(job["temporaries"]) == 1
    archive.import_files(disk, media_id, resume=True)
    assert archive.verify_archive(disk, media_id).ok
