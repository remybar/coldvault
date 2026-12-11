"""Déplacements et corbeille du support, journalisés sans écrasement.

La référence précédente reste intacte ; une interruption bloque les autres
écritures jusqu'à reprise. Aucun changement de chemin n'adopte de nouvelles données.
"""

import hashlib
import os
import stat
import uuid
from dataclasses import dataclass, replace
from pathlib import PurePosixPath

from . import archive
from .control import Control
from .errors import ColdVaultError, Conflict, UnsafePath
from .evolution import change_entries, changed_files, validate_transition, within
from .io import Tree, media_lock, signature
from .manifest import Change, Manifest, portable_path, utc_now

TRASH = ".coldvault/trash"


def trash_path(operation_id, logical_path):
    # Le nom court évite d'allonger les chemins archivés (limités à 220 unités UTF-16).
    key = hashlib.sha256(f"{operation_id}\0{logical_path}".encode()).hexdigest()[:30]
    return f"{TRASH}/{key}"


@dataclass(frozen=True)
class MutationPlan:
    operation_id: str
    media_id: str
    base_sha256: str
    candidate: Manifest
    relocations: tuple[tuple[str, str], ...]
    restore_origins: tuple[tuple[str, str], ...]
    snapshot: tuple
    total_files: int
    total_bytes: int


@dataclass(frozen=True)
class TrashItem:
    operation_id: str
    path: str
    reference_sha256: str
    deleted_utc: str
    total_files: int
    total_bytes: int


def _reference(tree, digest):
    if not isinstance(digest, str):
        raise Conflict("Référence historique requise")
    for path, info in tree.walk(relative=archive.HISTORY):
        if stat.S_ISREG(info.st_mode) and path.endswith(f"-{digest}.json"):
            manifest = Manifest.from_bytes(tree.read(path))
            if path != f"{archive.HISTORY}/{manifest.filename}" or manifest.digest != digest:
                raise Conflict("Référence historique altérée")
            return manifest
    raise Conflict("La référence historique est absente")


def _require_ancestor(tree, base, reference):
    current = base
    while current.generation > reference.generation:
        parent = _reference(tree, current.parent_sha256)
        if parent.archive_id != base.archive_id or parent.generation != current.generation - 1:
            raise Conflict("Filiation de restauration invalide")
        current = parent
    if current.digest != reference.digest:
        raise Conflict("La restauration provient d'une autre branche de l'archive")


def _contents(tree, root):
    info = tree.stat(root)
    yield root, info
    if stat.S_ISDIR(info.st_mode):
        yield from tree.walk(relative=root)


def _selection(paths, manifest):
    values = list(dict.fromkeys(paths))
    for path in values:
        parts = portable_path(path)
        if len(parts) < 3 or parts[0] != "Archives" or parts[1] not in manifest.archive_categories:
            raise UnsafePath(
                "La racine et les catégories sont protégées ; sélectionner leur contenu"
            )
    result = [p for p in values if not any(p != other and within(p, other) for other in values)]
    if not result:
        raise ColdVaultError("Sélectionner au moins un fichier ou un dossier")
    return tuple(sorted(result))


def _expected_files(change, groups, physical_root):
    return tuple(
        replace(e, path=physical_root + e.path[len(change.path) :]) for e in groups[change]
    )


def _inspect_root(tree, root, entries, control):
    found = list(_contents(tree, root))
    actual = {p for p, i in found if stat.S_ISREG(i.st_mode)}
    expected = {e.path for e in entries}
    if actual != expected:
        raise Conflict(f"Fichiers manquants ou non référencés dans {root}. Vérifiez l'archive.")
    total, completed = sum(e.size for e in entries), 0
    for entry in entries:
        control.checkpoint()
        result = archive._inspect(
            tree,
            entry,
            control,
            lambda n, e=entry, d=completed: control.emit(
                "contrôle du déplacement", e.path, n, e.size, d + n, total
            ),
        )
        if result.status != "verified":
            raise Conflict(
                f"Fichier non conforme, opération bloquée : {entry.path} ({result.status})"
            )
        completed += entry.size
    return tuple((p, signature(i)) for p, i in found)


def _relocations(changes, operation_id, restore_origins):
    if str(uuid.UUID(operation_id)) != operation_id:
        raise Conflict("Identifiant d'opération invalide")
    if set(restore_origins) != {c.path for c in changes if c.kind == "restore"}:
        raise Conflict("Origines de restauration incohérentes")
    result = {}
    for change in changes:
        if change.kind == "move":
            source, target = change.path, change.destination
        elif change.kind == "delete":
            source, target = change.path, trash_path(operation_id, change.path)
        else:
            deletion_id = str(uuid.UUID(restore_origins[change.path]))
            source, target = trash_path(deletion_id, change.path), change.destination
        if source in result:
            raise Conflict("Chemins de déplacement dupliqués")
        result[source] = target
    return result


def _check_destination_path(tree, path):
    portable_path(path, metadata=path.startswith(TRASH + "/"))
    if os.name == "nt" and len(str(tree.root / path).encode("utf-16-le")) // 2 >= 260:
        raise UnsafePath("Chemin absolu trop long pour déplacer ces données sur Windows")


def _new_candidate(base, changes, references):
    files = changed_files(base, changes, references)
    candidate = replace(
        base,
        files=files,
        generation=base.generation + 1,
        generation_id=str(uuid.uuid4()),
        created_utc=utc_now(),
        parent_sha256=base.digest,
        changes=changes,
        total_files=len(files),
        total_bytes=sum(e.size for e in files),
    )
    validate_transition(base, candidate, references)
    return candidate


def _prepare(tree, base, media_id, changes, control, restore_origins=None):
    if archive.pending_operations(tree):
        raise Conflict("Reprendre l'opération interrompue avant de modifier l'archive")
    references = {
        c.reference_sha256: _reference(tree, c.reference_sha256)
        for c in changes
        if c.kind == "restore"
    }
    for reference in references.values():
        _require_ancestor(tree, base, reference)
    candidate = _new_candidate(base, changes, references)
    groups = change_entries(base, changes, references)
    operation_id = str(uuid.uuid4())
    origins = restore_origins or {}
    relocations = _relocations(changes, operation_id, origins)
    inventory = [(p, stat.S_ISREG(i.st_mode)) for p, i in tree.walk(only_roots={"Archives"})]
    archive._namespace(
        inventory
        + [
            (
                c.destination,
                bool(groups[c] and groups[c][0].path == c.path),
            )
            for c in changes
            if c.destination is not None
        ]
    )
    snapshots, count, size = [], 0, 0
    for change, (source, target) in zip(changes, relocations.items(), strict=True):
        control.checkpoint()
        if tree.exists(target):
            raise Conflict(f"La destination existe déjà ; aucun écrasement : {target}")
        entries = _expected_files(change, groups, source)
        snapshot = _inspect_root(tree, source, entries, control)
        for path, _ in snapshot:
            _check_destination_path(tree, target + path[len(source) :])
        snapshots.extend(snapshot)
        count += len(entries)
        size += sum(e.size for e in entries)
    return MutationPlan(
        operation_id,
        media_id,
        base.digest,
        candidate,
        tuple(relocations.items()),
        tuple(origins.items()),
        tuple(snapshots),
        count,
        size,
    )


def plan_move(destination, media_id, paths, target_folder, *, control=None, expected_sha256=None):
    control = control or Control()
    with Tree(destination) as tree:
        base, _ = archive._identity(tree, media_id)
        if expected_sha256 is not None and base.digest != expected_sha256:
            raise Conflict("L'archive a changé ; rechargez sa sélection")
        selected = _selection(paths, base)
        archive._target(target_folder, base.archive_categories)
        if not stat.S_ISDIR(tree.stat(target_folder).st_mode):
            raise UnsafePath("La destination doit être un dossier existant")
        if any(within(target_folder, p) for p in selected):
            raise Conflict("Un dossier ne peut pas être déplacé dans lui-même ou un descendant")
        changes = tuple(
            Change("move", p, f"{target_folder}/{PurePosixPath(p).name}") for p in selected
        )
        return _prepare(tree, base, media_id, changes, control)


def plan_delete(destination, media_id, paths, *, control=None, expected_sha256=None):
    control = control or Control()
    with Tree(destination) as tree:
        base, _ = archive._identity(tree, media_id)
        if expected_sha256 is not None and base.digest != expected_sha256:
            raise Conflict("L'archive a changé ; rechargez sa sélection")
        changes = tuple(Change("delete", p) for p in _selection(paths, base))
        return _prepare(tree, base, media_id, changes, control)


def _read_edit(tree, media_id):
    pending = archive.pending_operations(tree)
    if len(pending) != 1 or pending[0].get("kind") != "edit":
        raise Conflict("Une seule modification interrompue est attendue")
    job = pending[0]
    operation_id = str(uuid.UUID(job["operation_id"]))
    candidate = Manifest.from_bytes(tree.read(f"{archive.JOBS}/{operation_id}.candidate.json"))
    base = _reference(tree, job["base_sha256"])
    archive.read_media(tree, candidate, media_id)
    current = archive.current_manifest(tree)
    if (
        job["media_id"] != media_id
        or job["archive_id"] != candidate.archive_id
        or job["manifest_sha256"] != candidate.digest
        or current.digest not in {base.digest, candidate.digest}
    ):
        raise Conflict("Journal associé à une autre identité ou référence")
    if not candidate.changes or job["temporaries"]:
        raise Conflict("Journal de modification incohérent")
    references = {
        c.reference_sha256: _reference(tree, c.reference_sha256)
        for c in candidate.changes
        if c.kind == "restore"
    }
    for reference in references.values():
        _require_ancestor(tree, base, reference)
    validate_transition(base, candidate, references)
    relocations = _relocations(candidate.changes, operation_id, job.get("restore_origins") or {})
    if job.get("relocations") != relocations:
        raise UnsafePath("Chemins de modification altérés dans le journal")
    return job, base, candidate, references


def execute(destination, media_id, plan=None, *, resume=False, control=None):
    control = control or Control()
    with Tree(destination) as tree:
        archive._identity(tree, media_id)
        with media_lock(tree):
            base, _ = archive._identity(tree, media_id)
            if resume:
                job, base, candidate, references = _read_edit(tree, media_id)
            else:
                if plan is None or plan.media_id != media_id or base.digest != plan.base_sha256:
                    raise Conflict("Plan de modification périmé ou associé à un autre support")
                if archive.pending_operations(tree):
                    raise Conflict("Une opération interrompue doit être reprise")
                candidate = plan.candidate
                if not candidate.changes:
                    raise Conflict("Une modification doit déclarer ses changements")
                references = {
                    c.reference_sha256: _reference(tree, c.reference_sha256)
                    for c in candidate.changes
                    if c.kind == "restore"
                }
                for reference in references.values():
                    _require_ancestor(tree, base, reference)
                validate_transition(base, candidate, references)
                relocations = _relocations(
                    candidate.changes, plan.operation_id, dict(plan.restore_origins)
                )
                if tuple(relocations.items()) != plan.relocations:
                    raise Conflict("Plan de déplacement incohérent")
                snapshot = []
                for source in relocations:
                    snapshot.extend((p, signature(i)) for p, i in _contents(tree, source))
                if tuple(snapshot) != plan.snapshot:
                    raise Conflict("La sélection a changé depuis sa préparation ; réessayez")
                for target in relocations.values():
                    if tree.exists(target):
                        raise Conflict(f"La destination existe déjà : {target}")
                job = archive._begin(
                    tree,
                    base,
                    candidate,
                    media_id,
                    [],
                    kind="edit",
                    operation_id=plan.operation_id,
                    relocations=relocations,
                    restore_origins=dict(plan.restore_origins),
                )
            groups = change_entries(base, candidate.changes, references)
            relocations = _relocations(
                candidate.changes, job["operation_id"], job.get("restore_origins") or {}
            )
            for change, (source, target) in zip(
                candidate.changes, relocations.items(), strict=True
            ):
                control.checkpoint()
                if tree.exists(source):
                    if tree.exists(target):
                        raise Conflict(
                            f"Deux exemplaires existent ; examiner la reprise : {source}"
                        )
                    if resume:
                        _inspect_root(
                            tree, source, _expected_files(change, groups, source), control
                        )
                    tree.publish(source, target)
                    control.emit("déplacement", change.path, 0, 0, 0, 0)
                elif not tree.exists(target):
                    raise Conflict(f"Les données de la modification sont absentes : {change.path}")
                _inspect_root(tree, target, _expected_files(change, groups, target), control)
            control.checkpoint()
            archive.read_media(tree, candidate, media_id)
            archive._finish(tree, job, candidate)
            return candidate


def trash_items(destination, media_id):
    with Tree(destination) as tree:
        manifest, _ = archive._identity(tree, media_id)
        result = []
        if not tree.exists(archive.JOBS):
            return result
        from .manifest import strict_json

        for path, info in tree.walk(relative=archive.JOBS):
            if not stat.S_ISREG(info.st_mode) or not path.endswith(".start.json"):
                continue
            job = strict_json(tree.read(path))
            if (
                job.get("kind") not in {"edit", "replication"}
                or job.get("archive_id") != manifest.archive_id
                or job.get("media_id") != media_id
            ):
                continue
            operation_id = str(uuid.UUID(job["operation_id"]))
            if not tree.exists(f"{archive.JOBS}/{operation_id}.finish.json"):
                continue
            candidate = Manifest.from_bytes(
                tree.read(f"{archive.JOBS}/{operation_id}.candidate.json")
            )
            if job["base_sha256"] is None:
                continue
            base = _reference(tree, job["base_sha256"])
            if candidate.digest != job["manifest_sha256"]:
                raise Conflict("Référence de corbeille altérée")
            roots = (
                [c.path for c in candidate.changes if c.kind == "delete"]
                if job["kind"] == "edit"
                else [p for p, target in (job.get("reconcile") or {}).items() if target is None]
            )
            for root in roots:
                _selection([root], base)
                if not tree.exists(trash_path(operation_id, root)):
                    continue
                entries = [e for e in base.files if within(e.path, root)]
                result.append(
                    TrashItem(
                        operation_id,
                        root,
                        base.digest,
                        job["started_utc"],
                        len(entries),
                        sum(e.size for e in entries),
                    )
                )
        return sorted(result, key=lambda item: (item.deleted_utc, item.path), reverse=True)


def plan_restore(
    destination, media_id, items, *, target_folder=None, control=None, expected_sha256=None
):
    control = control or Control()
    available = {
        (item.operation_id, item.path): item for item in trash_items(destination, media_id)
    }
    chosen = [available[(item.operation_id, item.path)] for item in items]
    if not chosen:
        raise ColdVaultError("Sélectionner un élément de la corbeille")
    with Tree(destination) as tree:
        base, _ = archive._identity(tree, media_id)
        if expected_sha256 is not None and base.digest != expected_sha256:
            raise Conflict("L'archive a changé ; rechargez la corbeille")
        if target_folder is not None:
            archive._target(target_folder, base.archive_categories)
        changes = tuple(
            Change(
                "restore",
                item.path,
                f"{target_folder}/{PurePosixPath(item.path).name}" if target_folder else item.path,
                item.reference_sha256,
            )
            for item in chosen
        )
        origins = {item.path: item.operation_id for item in chosen}
        return _prepare(tree, base, media_id, changes, control, origins)


def _replica_baseline(previous, history, job):
    if job is None:
        return previous
    digest = job["base_sha256"]
    if digest is None:
        return None
    baseline = next((m for m in history if m.digest == digest), None)
    if baseline is None:
        raise Conflict("La référence initiale de la copie est absente")
    return baseline


def _replica_staged(tree, job):
    if job is None:
        return False
    path = f"{archive.JOBS}/{job['operation_id']}.reconciled.json"
    if not tree.exists(path):
        return False
    from .manifest import json_bytes

    expected = json_bytes(
        {"manifest_sha256": job["manifest_sha256"], "base_sha256": job["base_sha256"]}
    )
    if tree.read(path) != expected:
        raise Conflict("État de synchronisation incohérent")
    return True


def replica_inventory(tree, previous, candidate, history, *, job=None, control=None):
    """Plan en lecture seule : seuls les anciens chemins autorisés par la filiation sont retirés."""
    from .evolution import replica_changes

    control = control or Control()
    baseline = _replica_baseline(previous, history, job)
    changes = replica_changes(baseline, candidate, history)
    for path in changes:
        _check_destination_path(tree, trash_path("00000000-0000-0000-0000-000000000000", path))
    if job is not None and (job.get("reconcile") or {}) != changes:
        raise Conflict("Réconciliation de copie altérée dans le journal")
    old = {e.path: e for e in baseline.files} if baseline else {}
    staged = _replica_staged(tree, job)
    old_actions = []
    for path, target in changes.items():
        control.checkpoint()
        location = path
        if job:
            temporary = trash_path(job["operation_id"], path)
            if tree.exists(temporary):
                location = temporary
            elif staged and target is not None:
                location = target
        result = archive._inspect(tree, replace(old[path], path=location), control)
        old_actions.append(
            {
                "path": path,
                "action": ("move_existing" if target else "trash_existing")
                if result.status == "verified"
                else result.status,
                "detail": target or "Corbeille récupérable du support",
            }
        )
    relocated = {target for target in changes.values() if target is not None}
    actions, size = [], 0
    for entry in candidate.files:
        control.checkpoint()
        if entry.path in relocated:
            action = "relocate"
        elif entry.path in changes and not staged:
            action = "copy"  # Le fichier ancien sera d'abord conservé dans la corbeille.
        else:
            result = archive._inspect(tree, entry, control)
            action = {"verified": "reuse_after_hash", "missing": "copy"}.get(
                result.status, result.status
            )
        if action == "copy":
            size += entry.size
        actions.append({"path": entry.path, "action": action, "detail": ""})
    expected = {e.path for e in candidate.files} | set(changes)
    temporaries = set(job.get("temporaries", {}).values()) if job else set()
    extras = [
        p
        for p, i in tree.walk(only_roots={"Archives"})
        if stat.S_ISREG(i.st_mode) and p not in expected and p not in temporaries
    ]
    return {
        "reconcile": changes,
        "actions": old_actions + actions,
        "copy_bytes": size,
        "unexpected_files": extras,
    }


def apply_replica_changes(tree, previous, candidate, history, job, control):
    from .evolution import replica_changes
    from .manifest import json_bytes

    baseline = _replica_baseline(previous, history, job)
    changes = replica_changes(baseline, candidate, history)
    if (job.get("reconcile") or {}) != changes:
        raise Conflict("Réconciliation de copie altérée")
    if not changes:
        return
    old = {e.path: e for e in baseline.files}
    if not _replica_staged(tree, job):
        for path in changes:
            control.checkpoint()
            temporary = trash_path(job["operation_id"], path)
            if tree.exists(path):
                if tree.exists(temporary):
                    raise Conflict(f"Deux exemplaires à examiner : {path}")
                result = archive._inspect(tree, old[path], control)
                if result.status != "verified":
                    raise Conflict(f"Ancien fichier de B non conforme : {path}")
                tree.publish(path, temporary)
                control.emit("préparation de la copie", path, 0, 0, 0, 0)
            elif (
                archive._inspect(tree, replace(old[path], path=temporary), control).status
                != "verified"
            ):
                raise Conflict(f"Données de reprise absentes ou altérées : {path}")
        archive._immutable(
            tree,
            f"{archive.JOBS}/{job['operation_id']}.reconciled.json",
            json_bytes(
                {"manifest_sha256": job["manifest_sha256"], "base_sha256": job["base_sha256"]}
            ),
        )
    # Seuls les dossiers explicitement déplacés/supprimés suivent ce retrait.
    # Déplacer un fichier ne doit pas faire disparaître son dossier parent de B.
    removed_directories = set()
    for index, generation in enumerate(history):
        if index == 0 or generation.generation <= baseline.generation:
            continue
        file_paths = {e.path for e in history[index - 1].files}
        for change in generation.changes:
            if change.kind in {"move", "delete"} and change.path not in file_paths:
                removed_directories.add(change.path)
    parents = {
        str(parent)
        for path in changes
        for parent in PurePosixPath(path).parents
        if len(parent.parts) >= 3 and any(within(str(parent), root) for root in removed_directories)
    }
    for parent in sorted(parents, key=lambda p: len(p.split("/")), reverse=True):
        if tree.exists(parent) and not any(
            stat.S_ISREG(i.st_mode) for _, i in _contents(tree, parent)
        ):
            stored = trash_path(job["operation_id"], "empty-directory:" + parent)
            if not tree.exists(stored):
                tree.publish(parent, stored)
    for path, target in changes.items():
        control.checkpoint()
        temporary = trash_path(job["operation_id"], path)
        if target is None:
            result = archive._inspect(tree, replace(old[path], path=temporary), control)
        elif tree.exists(temporary):
            if tree.exists(target):
                raise Conflict(f"Destination de copie déjà présente : {target}")
            result = archive._inspect(tree, replace(old[path], path=temporary), control)
            if result.status == "verified":
                tree.publish(temporary, target)
                control.emit("déplacement dans la copie", target, 0, 0, 0, 0)
        else:
            result = archive._inspect(tree, replace(old[path], path=target), control)
        if result.status != "verified":
            raise Conflict(f"Données de réconciliation non conformes : {path}")
