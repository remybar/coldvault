"""Filiation des références : ajouts et changements explicitement enregistrés."""

from dataclasses import replace

from .errors import Conflict
from .manifest import Change, Entry, Manifest


def within(path: str, root: str) -> bool:
    return path == root or path.startswith(root + "/")


def _matching_change(path, indexed):
    if path is None:
        return None
    parts = path.split("/")
    for length in range(len(parts), 2, -1):
        change = indexed.get("/".join(parts[:length]))
        if change is not None:
            return change
    return None


def change_entries(previous, changes, references):
    groups = {change: [] for change in changes}
    by_reference = {}
    for change in changes:
        key = change.reference_sha256 if change.kind == "restore" else None
        by_reference.setdefault(key, {})[change.path] = change
    for key, indexed in by_reference.items():
        reference = previous if key is None else references.get(key)
        if reference is None or reference.archive_id != previous.archive_id:
            raise Conflict("Référence de restauration absente de l'historique")
        for entry in reference.files:
            change = _matching_change(entry.path, indexed)
            if change is not None:
                groups[change].append(entry)
    return {change: tuple(entries) for change, entries in groups.items()}


def changed_files(previous: Manifest, changes: tuple[Change, ...], references: dict[str, Manifest]):
    groups = change_entries(previous, changes, references)
    removed, relocated = set(), []
    for change, entries in groups.items():
        if change.kind != "restore":
            removed.update(e.path for e in entries)
        if change.kind in {"move", "restore"}:
            for entry in entries:
                path = change.destination + entry.path[len(change.path) :]
                relocated.append(replace(entry, path=path, logical_path=path))
    retained = [e for e in previous.files if e.path not in removed]
    return tuple(sorted(retained + relocated, key=lambda e: e.path))


def validate_transition(previous: Manifest, candidate: Manifest, references: dict[str, Manifest]):
    candidate.validate()
    if (
        candidate.archive_id != previous.archive_id
        or candidate.generation != previous.generation + 1
        or candidate.parent_sha256 != previous.digest
        or not set(previous.archive_categories).issubset(candidate.archive_categories)
    ):
        raise Conflict("Filiation de génération invalide")
    if candidate.changes:
        if candidate.files != changed_files(previous, candidate.changes, references):
            raise Conflict("Le manifeste ne correspond pas aux changements déclarés")
    else:
        current = {e.path: e for e in candidate.files}
        if any(current.get(e.path) != e for e in previous.files):
            raise Conflict("Une donnée a changé sans déplacement ou suppression déclaré")
        old_paths = {e.path for e in previous.files}
        if any(
            e.path not in old_paths and e.revision != candidate.generation for e in candidate.files
        ):
            raise Conflict("Une nouvelle entrée doit porter la génération de son import")


def replica_changes(previous: Manifest | None, candidate: Manifest, history: list[Manifest]):
    """Chemins de B à retirer/déplacer, uniquement à partir de la filiation validée."""
    if previous is None:
        return {}
    target = {e.path: e for e in candidate.files}
    result = {}
    subsequent = [
        {c.path: c for c in generation.changes if c.kind != "restore"}
        for generation in history
        if generation.generation > previous.generation
    ]
    for entry in previous.files:
        if target.get(entry.path) == entry:
            continue
        path = entry.path
        for indexed in subsequent:
            change = _matching_change(path, indexed)
            if change:
                path = (
                    change.destination + path[len(change.path) :] if change.kind == "move" else None
                )
        relocated: Entry | None = replace(entry, path=path, logical_path=path) if path else None
        result[entry.path] = path if path and target.get(path) == relocated else None
    destinations = [path for path in result.values() if path is not None]
    if len(set(destinations)) != len(destinations):
        raise Conflict("Déplacements de copie ambigus")
    return result
