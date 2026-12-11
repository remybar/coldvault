"""Toutes les données éditées ici sont créées dans tmp_path, jamais sur les HDD."""

from dataclasses import replace

import pytest

from coldvault import archive, mutations
from coldvault.control import Control
from coldvault.errors import Cancelled, ColdVaultError, Conflict, UnsafePath
from coldvault.io import Tree
from coldvault.manifest import Change, Manifest


@pytest.fixture
def dataset(tmp_path):
    disk, source = tmp_path / "A", tmp_path / "source"
    disk.mkdir()
    (source / "Photos/empty").mkdir(parents=True)
    (source / "Photos/a").write_bytes(b"photo")
    (source / "note").write_bytes(b"note")
    _, media = archive.initialize_archive(disk, "A", "A")
    plan = archive.plan_import(disk, media["media_id"], source, "Archives/Famille")
    manifest = archive.import_files(disk, media["media_id"], plan)
    archive.verify_archive(disk, media["media_id"])
    return disk, media["media_id"], manifest


def test_move_directory_and_file_updates_reference_and_keeps_history(dataset):
    disk, media_id, old = dataset
    plan = mutations.plan_move(
        disk, media_id, ["Archives/Famille/Photos", "Archives/Famille/note"], "Archives/Remy"
    )
    result = mutations.execute(disk, media_id, plan)
    assert result.generation == old.generation + 1 and result.parent_sha256 == old.digest
    assert {e.path for e in result.files} == {"Archives/Remy/Photos/a", "Archives/Remy/note"}
    assert not (disk / "Archives/Famille/Photos").exists()
    assert (disk / "Archives/Remy/Photos/empty").is_dir()
    assert result.files[0].sha256 == old.files[0].sha256
    assert (disk / archive.HISTORY / old.filename).read_bytes() == old.to_bytes()
    assert archive.archive_status(disk, media_id)["state"] == "changed_since_verification"
    assert archive.verify_archive(disk, media_id).ok
    with Tree(disk) as tree:
        assert len(archive._history(tree, result)) == result.generation
    assert Manifest.from_bytes(result.to_bytes()) == result


def test_delete_restore_and_reimport_after_mutations(dataset, tmp_path):
    disk, media_id, old = dataset
    plan = mutations.plan_delete(
        disk, media_id, ["Archives/Famille/Photos", "Archives/Famille/Photos/a"]
    )
    deleted = mutations.execute(disk, media_id, plan)
    assert deleted.total_files == 1
    assert not (disk / "Archives/Famille/Photos").exists()
    items = mutations.trash_items(disk, media_id)
    assert len(items) == 1 and items[0].total_files == 1
    stored = disk / mutations.trash_path(items[0].operation_id, items[0].path) / "a"
    assert stored.read_bytes() == b"photo"
    assert archive.verify_archive(disk, media_id).ok
    plan = mutations.plan_restore(disk, media_id, items)
    restored = mutations.execute(disk, media_id, plan)
    assert restored.files == old.files
    assert (disk / "Archives/Famille/Photos/empty").is_dir()
    assert not mutations.trash_items(disk, media_id)
    fresh = tmp_path / "new"
    fresh.write_bytes(b"new")
    plan = archive.plan_selection(disk, media_id, [fresh], "Archives/Famille")
    final = archive.import_files(disk, media_id, plan)
    assert not final.changes
    assert archive.verify_archive(disk, media_id).ok
    with Tree(disk) as tree:
        archive._history(tree, final)


def test_conflicts_protected_roots_and_unexpected_files(dataset):
    disk, media_id, old = dataset
    for paths in (["Archives"], ["Archives/Famille"], ["../escape"], ["Manifestes/manifeste.json"]):
        with pytest.raises(UnsafePath):
            mutations.plan_delete(disk, media_id, paths)
    with pytest.raises(ColdVaultError):
        mutations.plan_move(
            disk, media_id, ["Archives/Famille/Photos"], "Archives/Famille/Photos/empty"
        )
    (disk / "Archives/Remy/note").write_bytes(b"different")
    with pytest.raises(Conflict):
        mutations.plan_move(disk, media_id, ["Archives/Famille/note"], "Archives/Remy")
    (disk / "Archives/Famille/Photos/manual").write_bytes(b"never adopt")
    with pytest.raises(Conflict, match="non référencés"):
        mutations.plan_delete(disk, media_id, ["Archives/Famille/Photos"])
    assert (disk / archive.CURRENT).read_bytes() == old.to_bytes()


def test_interruption_after_rename_resumes_without_losing_old_reference(dataset):
    disk, media_id, old = dataset
    plan = mutations.plan_delete(
        disk, media_id, ["Archives/Famille/Photos", "Archives/Famille/note"]
    )
    control = Control()
    control.callback = lambda event: control.cancel() if event.phase == "déplacement" else None
    with pytest.raises(Cancelled):
        mutations.execute(disk, media_id, plan, control=control)
    assert (disk / archive.CURRENT).read_bytes() == old.to_bytes()
    with Tree(disk) as tree:
        assert archive.pending_operations(tree)[0]["kind"] == "edit"
    assert not archive.verify_archive(disk, media_id).ok
    result = mutations.execute(disk, media_id, resume=True)
    assert not result.files
    assert len(mutations.trash_items(disk, media_id)) == 2
    assert archive.verify_archive(disk, media_id).ok


def test_failure_of_manifest_publication_and_restore_of_several_deletions(dataset, monkeypatch):
    disk, media_id, old = dataset
    original = Tree.replace_current
    plan = mutations.plan_move(disk, media_id, ["Archives/Famille/note"], "Archives/Angelique")
    monkeypatch.setattr(Tree, "replace_current", lambda *a: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        mutations.execute(disk, media_id, plan)
    assert (disk / archive.CURRENT).read_bytes() == old.to_bytes()
    monkeypatch.setattr(Tree, "replace_current", original)
    mutations.execute(disk, media_id, resume=True)
    for path in ("Archives/Angelique/note", "Archives/Famille/Photos"):
        mutations.execute(disk, media_id, mutations.plan_delete(disk, media_id, [path]))
    # L'ordre de deux opérations n'est pas forcément l'ordre lexical du JSON.
    items = mutations.trash_items(disk, media_id)
    plan = mutations.plan_restore(disk, media_id, items)
    control = Control()
    control.callback = lambda e: control.cancel() if e.phase == "déplacement" else None
    with pytest.raises(Cancelled):
        mutations.execute(disk, media_id, plan, control=control)
    mutations.execute(disk, media_id, resume=True)
    assert archive.verify_archive(disk, media_id).ok


def test_changed_selection_wrong_identity_and_corruption_are_blocked(dataset):
    disk, media_id, old = dataset
    plan = mutations.plan_delete(disk, media_id, ["Archives/Famille/Photos"])
    (disk / "Archives/Famille/Photos/unexpected").write_bytes(b"new")
    with pytest.raises(Conflict, match="sélection a changé"):
        mutations.execute(disk, media_id, plan)
    with pytest.raises(ColdVaultError):
        mutations.plan_delete(disk, "wrong", ["Archives/Famille/note"])
    (disk / "Archives/Famille/note").write_bytes(b"xxxx")
    with pytest.raises(Conflict, match="non conforme"):
        mutations.plan_delete(disk, media_id, ["Archives/Famille/note"])
    assert (disk / archive.CURRENT).read_bytes() == old.to_bytes()


def test_historical_generations_require_explicit_changes(dataset):
    disk, media_id, old = dataset
    bad = replace(
        old,
        generation=old.generation + 1,
        parent_sha256=old.digest,
        files=(),
        total_bytes=0,
        total_files=0,
    )
    from coldvault.evolution import validate_transition

    with pytest.raises(Conflict):
        validate_transition(old, bad, {old.digest: old})
    for change in (
        Change("delete", "../outside"),
        Change("delete", "Archives/Famille"),
        Change("move", "Archives/Famille/Photos", "Archives/Famille/Photos/inside"),
    ):
        with pytest.raises(ColdVaultError):
            replace(bad, changes=(change,)).validate()


def test_replication_follows_moves_deletes_and_reuses_moved_bytes(dataset, tmp_path, monkeypatch):
    disk, media_id, old = dataset
    b = tmp_path / "B"
    b.mkdir()
    _, copy, _ = archive.replicate_archive(disk, media_id, b)
    moved = mutations.execute(
        disk,
        media_id,
        mutations.plan_move(disk, media_id, ["Archives/Famille/Photos"], "Archives/Remy"),
    )
    deleted = mutations.execute(
        disk, media_id, mutations.plan_delete(disk, media_id, ["Archives/Famille/note"])
    )
    assert moved.generation + 1 == deleted.generation
    archive.verify_archive(disk, media_id)
    plan = archive.plan_replication(disk, media_id, b, copy["media_id"])
    assert plan["copy_bytes"] == 0
    assert {a["action"] for a in plan["actions"]} == {"relocate", "move_existing", "trash_existing"}
    transferred = []
    original = archive._transfer
    monkeypatch.setattr(
        archive, "_transfer", lambda *a, **k: (transferred.append(a[1]), original(*a, **k))[1]
    )
    result, _, report = archive.replicate_archive(disk, media_id, b, copy["media_id"])
    assert not transferred and report.ok and result.digest == deleted.digest
    assert not (b / "Archives/Famille/Photos").exists()
    assert not (b / "Archives/Famille/note").exists()
    assert (b / "Archives/Remy/Photos/a").read_bytes() == b"photo"
    items = mutations.trash_items(b, copy["media_id"])
    assert (
        items
        and (b / mutations.trash_path(items[0].operation_id, items[0].path)).read_bytes() == b"note"
    )


def test_replication_replaces_only_an_explicitly_deleted_then_reimported_path(dataset, tmp_path):
    disk, media_id, old = dataset
    b = tmp_path / "B"
    b.mkdir()
    _, copy, _ = archive.replicate_archive(disk, media_id, b)
    mutations.execute(
        disk, media_id, mutations.plan_delete(disk, media_id, ["Archives/Famille/note"])
    )
    source = tmp_path / "new-content"
    source.mkdir()
    (source / "note").write_bytes(b"new note")
    current = archive.import_files(
        disk, media_id, archive.plan_import(disk, media_id, source, "Archives/Famille")
    )
    archive.verify_archive(disk, media_id)
    result, _, report = archive.replicate_archive(disk, media_id, b, copy["media_id"])
    assert report.ok and result.digest == current.digest
    assert (b / "Archives/Famille/note").read_bytes() == b"new note"
    items = mutations.trash_items(b, copy["media_id"])
    assert len(items) == 1
    assert (b / mutations.trash_path(items[0].operation_id, items[0].path)).read_bytes() == b"note"


def test_replication_resume_after_staging_and_after_relocation(dataset, tmp_path):
    disk, media_id, _ = dataset
    b = tmp_path / "B"
    b.mkdir()
    _, copy, _ = archive.replicate_archive(disk, media_id, b)
    current = mutations.execute(
        disk,
        media_id,
        mutations.plan_move(
            disk, media_id, ["Archives/Famille/Photos", "Archives/Famille/note"], "Archives/Remy"
        ),
    )
    archive.verify_archive(disk, media_id)
    for phase in ("préparation de la copie", "déplacement dans la copie"):
        control = Control()
        control.callback = lambda event, phase=phase, control=control: (
            control.cancel() if event.phase == phase else None
        )
        with pytest.raises(Cancelled):
            archive.replicate_archive(
                disk,
                media_id,
                b,
                copy["media_id"],
                resume=phase != "préparation de la copie",
                control=control,
            )
        plan = archive.plan_replication(disk, media_id, b, copy["media_id"])
        assert plan["incomplete_operations"]
    result, _, report = archive.replicate_archive(disk, media_id, b, copy["media_id"], resume=True)
    assert report.ok and result.digest == current.digest


def test_restore_collision_elsewhere_and_corrupted_trash(dataset):
    disk, media_id, _ = dataset
    mutations.execute(
        disk, media_id, mutations.plan_delete(disk, media_id, ["Archives/Famille/note"])
    )
    item = mutations.trash_items(disk, media_id)[0]
    (disk / "Archives/Famille/note").write_bytes(b"manual")
    before = (disk / archive.CURRENT).read_bytes()
    with pytest.raises(ColdVaultError):
        mutations.plan_restore(disk, media_id, [item])
    assert (disk / "Archives/Famille/note").read_bytes() == b"manual"
    assert (disk / archive.CURRENT).read_bytes() == before
    result = mutations.execute(
        disk,
        media_id,
        mutations.plan_restore(disk, media_id, [item], target_folder="Archives/Remy"),
    )
    assert "Archives/Remy/note" in {e.path for e in result.files}
    assert (disk / "Archives/Remy/note").read_bytes() == b"note"
    mutations.execute(disk, media_id, mutations.plan_delete(disk, media_id, ["Archives/Remy/note"]))
    item = mutations.trash_items(disk, media_id)[0]
    (disk / mutations.trash_path(item.operation_id, item.path)).write_bytes(b"xxxx")
    with pytest.raises(Conflict, match="non conforme"):
        mutations.plan_restore(disk, media_id, [item])


def test_resume_after_current_manifest_was_published(dataset, monkeypatch):
    disk, media_id, old = dataset
    plan = mutations.plan_delete(disk, media_id, ["Archives/Famille/note"])
    original = Tree.write_new

    def write(tree, path, data):
        if path.endswith(".finish.json"):
            raise OSError("crash after publication")
        return original(tree, path, data)

    monkeypatch.setattr(Tree, "write_new", write)
    with pytest.raises(OSError):
        mutations.execute(disk, media_id, plan)
    assert (disk / archive.CURRENT).read_bytes() == plan.candidate.to_bytes()
    monkeypatch.setattr(Tree, "write_new", original)
    result = mutations.execute(disk, media_id, resume=True)
    assert result.generation == old.generation + 1 and result.digest == plan.candidate.digest
    assert archive.verify_archive(disk, media_id).ok


def test_resume_rejects_tampered_paths_and_symlinks(dataset, tmp_path):
    from coldvault.manifest import json_bytes, strict_json

    disk, media_id, old = dataset
    plan = mutations.plan_move(disk, media_id, ["Archives/Famille/note"], "Archives/Remy")
    control = Control()
    control.callback = lambda event: control.cancel() if event.phase == "déplacement" else None
    with pytest.raises(Cancelled):
        mutations.execute(disk, media_id, plan, control=control)
    path = disk / archive.JOBS / f"{plan.operation_id}.start.json"
    job = strict_json(path.read_bytes())
    job["relocations"]["Archives/Famille/note"] = "../outside"
    path.write_bytes(json_bytes(job))
    with pytest.raises(UnsafePath):
        mutations.execute(disk, media_id, resume=True)
    assert (disk / archive.CURRENT).read_bytes() == old.to_bytes()
    assert not (tmp_path / "outside").exists()


def test_long_names_remain_recoverable_without_longer_data_paths(tmp_path):
    disk = tmp_path / "A"
    disk.mkdir()
    import os

    length = max(30, min(150, 230 - len(str(disk)))) if os.name == "nt" else 150
    name = "n" * length
    source = tmp_path / name
    source.write_bytes(b"long name")
    _, media = archive.initialize_archive(disk, "A", "A")
    original = archive.import_files(
        disk,
        media["media_id"],
        archive.plan_selection(disk, media["media_id"], [source], "Archives/Famille"),
    )
    path = original.files[0].path
    mutations.execute(
        disk, media["media_id"], mutations.plan_delete(disk, media["media_id"], [path])
    )
    item = mutations.trash_items(disk, media["media_id"])[0]
    physical = mutations.trash_path(item.operation_id, item.path)
    assert len(physical) == 47
    assert (disk / physical).read_bytes() == b"long name"
    restored = mutations.execute(
        disk, media["media_id"], mutations.plan_restore(disk, media["media_id"], [item])
    )
    assert restored.files == original.files


def test_replica_trash_is_restorable_and_directory_paths_are_pruned(dataset, tmp_path):
    disk, media_id, old = dataset
    b = tmp_path / "B"
    b.mkdir()
    _, identity, _ = archive.replicate_archive(disk, media_id, b)
    mutations.execute(
        disk, media_id, mutations.plan_delete(disk, media_id, ["Archives/Famille/Photos"])
    )
    archive.verify_archive(disk, media_id)
    archive.replicate_archive(disk, media_id, b, identity["media_id"])
    assert not (b / "Archives/Famille/Photos").exists()
    items = mutations.trash_items(b, identity["media_id"])
    assert items and items[0].path == "Archives/Famille/Photos/a"
    restored = mutations.execute(
        b, identity["media_id"], mutations.plan_restore(b, identity["media_id"], items)
    )
    assert restored.total_files == old.total_files
    assert archive.verify_archive(b, identity["media_id"]).ok


def test_deep_directory_can_be_deleted_and_restored_with_all_children(tmp_path):
    import os

    if os.name == "nt":
        pytest.skip(
            "Le dossier temporaire Windows dépasse déjà la limite absolue des chemins de données"
        )
    disk, source = tmp_path / "A", tmp_path / "x"
    disk.mkdir()
    filename = "f" * 60  # Laisse également la place au temporaire de copie de la V1.
    name = "n" * (220 - len("Archives/Famille/x//") - len(filename))
    (source / name).mkdir(parents=True)
    (source / name / filename).write_bytes(b"deep")
    _, media = archive.initialize_archive(disk, "A", "A")
    old = archive.import_files(
        disk,
        media["media_id"],
        archive.plan_selection(disk, media["media_id"], [source], "Archives/Famille"),
    )
    assert len(old.files[0].path) == 220
    mutations.execute(
        disk,
        media["media_id"],
        mutations.plan_delete(disk, media["media_id"], ["Archives/Famille/x"]),
    )
    items = mutations.trash_items(disk, media["media_id"])
    current = mutations.execute(
        disk, media["media_id"], mutations.plan_restore(disk, media["media_id"], items)
    )
    assert current.files == old.files
    assert archive.verify_archive(disk, media["media_id"]).ok


def test_replica_keeps_parent_directory_when_only_a_file_is_deleted(dataset, tmp_path):
    disk, media_id, _ = dataset
    b = tmp_path / "B"
    b.mkdir()
    _, copy, _ = archive.replicate_archive(disk, media_id, b)
    mutations.execute(
        disk, media_id, mutations.plan_delete(disk, media_id, ["Archives/Famille/Photos/a"])
    )
    archive.verify_archive(disk, media_id)
    archive.replicate_archive(disk, media_id, b, copy["media_id"])
    assert (b / "Archives/Famille/Photos").is_dir()
    assert not (b / "Archives/Famille/Photos/a").exists()


def test_replica_can_swap_two_paths_through_intermediate_moves(tmp_path):
    disk, source, b = tmp_path / "A", tmp_path / "source", tmp_path / "B"
    disk.mkdir()
    source.mkdir()
    b.mkdir()
    file = source / "same"
    _, media = archive.initialize_archive(disk, "A", "A")
    for category, data in (("Famille", b"first"), ("Remy", b"second")):
        file.write_bytes(data)
        archive.import_files(
            disk,
            media["media_id"],
            archive.plan_selection(disk, media["media_id"], [file], f"Archives/{category}"),
        )
    archive.verify_archive(disk, media["media_id"])
    _, copy, _ = archive.replicate_archive(disk, media["media_id"], b)
    for origin, target in (("Famille", "Angelique"), ("Remy", "Famille"), ("Angelique", "Remy")):
        mutations.execute(
            disk,
            media["media_id"],
            mutations.plan_move(
                disk, media["media_id"], [f"Archives/{origin}/same"], f"Archives/{target}"
            ),
        )
    archive.verify_archive(disk, media["media_id"])
    plan = archive.plan_replication(disk, media["media_id"], b, copy["media_id"])
    assert plan["copy_bytes"] == 0
    _, _, report = archive.replicate_archive(disk, media["media_id"], b, copy["media_id"])
    assert report.ok
    assert (b / "Archives/Famille/same").read_bytes() == b"second"
    assert (b / "Archives/Remy/same").read_bytes() == b"first"
