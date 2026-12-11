"""Constitution progressive (format 2), sur les primitives de copie de la V1.

Les imports sont additifs ; les modifications explicites sont décrites dans
la filiation. Les références historiques restent immuables. Le manifeste courant
est remplacé après journalisation et publication de l'historique.
"""

import shutil
import stat
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

from .control import Control
from .engine import (
    MARKER,
    Report,
    _assert_separate,
    _inspect,
    _transfer,
    read_media,
    verify,
)
from .errors import ColdVaultError, Conflict, UnsafePath
from .evolution import validate_transition
from .io import Tree, hash_file, media_lock
from .manifest import (
    DEFAULT_CATEGORIES,
    Entry,
    Manifest,
    check_namespace,
    json_bytes,
    path_key,
    portable_path,
    strict_json,
    utc_now,
    validate_categories,
)

CURRENT = "Manifestes/manifeste.json"
HISTORY = "Manifestes/Historique"
JOBS = ".coldvault/imports"
CATEGORIES = DEFAULT_CATEGORIES
# Répertoires gérés par les OS, jamais ouverts ni modifiés par ColdVault.
SYSTEM_NAMES = {
    ".Spotlight-V100",
    ".Trashes",
    ".fseventsd",
    "System Volume Information",
    "$RECYCLE.BIN",
}


def _mkdir(tree: Tree, relative: str) -> None:
    with tree.parent(relative + "/placeholder", create=True):
        pass


def _immutable(tree: Tree, path: str, data: bytes) -> None:
    if tree.exists(path):
        if tree.read(path) != data:
            raise Conflict(f"Référence historique différente : {path}")
    else:
        tree.write_new(path, data)


def current_manifest(tree: Tree) -> Manifest:
    manifest = Manifest.from_bytes(tree.read(CURRENT))
    if manifest.format_version != 2:
        raise ColdVaultError("Ce parcours exige une archive progressive au format 2")
    if tree.read(f"{HISTORY}/{manifest.filename}") != manifest.to_bytes():
        raise Conflict("Le manifeste courant ne correspond pas à sa référence historique")
    return manifest


def _publish(tree: Tree, manifest: Manifest, previous: bytes | None) -> None:
    _immutable(tree, f"{HISTORY}/{manifest.filename}", manifest.to_bytes())
    tree.replace_current(manifest.to_bytes(), previous)


def initialize_archive(
    destination: Path | str,
    name: str,
    label: str,
    *,
    expected_root_id: tuple[int, int] | None = None,
    categories: tuple[str, ...] = CATEGORIES,
) -> tuple[Manifest, dict]:
    """Initialisation explicite, sans formatage. Refuse toute donnée utilisateur.

    expected_root_id permet de lier le choix affiché à la racine effectivement ouverte.
    Les appels ultérieurs exigent toujours l'UUID du support créé ici.
    """
    manifest = Manifest(
        2,
        str(uuid.uuid4()),
        name,
        1,
        utc_now(),
        ("Archives",),
        (),
        0,
        0,
        generation_id=str(uuid.uuid4()),
        categories=tuple(categories),
    )
    manifest.validate()
    if not label.strip():
        raise ColdVaultError("Nom du support requis")
    with Tree(destination) as tree:
        if expected_root_id is not None and tree.root_id != tuple(expected_root_id):
            raise Conflict("La destination sélectionnée a changé")
        if list(tree.walk(skip_roots=SYSTEM_NAMES)):
            raise Conflict("L'initialisation exige une destination vide de données utilisateur")
        with media_lock(tree):
            tree.check_root()
            media = {
                "format_version": 1,
                "media_id": str(uuid.uuid4()),
                "archive_id": manifest.archive_id,
                "label": label,
                "created_utc": utc_now(),
            }
            tree.write_new(MARKER, json_bytes(media))
            _structure(tree, manifest.archive_categories)
            job = _begin(tree, None, manifest, media["media_id"], [], kind="initialize")
            _finish(tree, job, manifest)
            return manifest, media


def _structure(tree: Tree, categories: tuple[str, ...] = CATEGORIES) -> None:
    for category in categories:
        _mkdir(tree, f"Archives/{category}")
    _mkdir(tree, HISTORY)
    _mkdir(tree, "Rapports")


def _identity(tree: Tree, expected_id: str) -> tuple[Manifest, dict]:
    if not expected_id:
        raise ColdVaultError("Identifiant du support requis")
    manifest = current_manifest(tree)
    return manifest, read_media(tree, manifest, expected_id)


def _target(value: str, categories: tuple[str, ...] = CATEGORIES) -> str:
    parts = portable_path(value)
    if len(parts) < 2 or parts[0] != "Archives" or parts[1] not in categories:
        raise UnsafePath("Choisir un dossier dans une catégorie de cette archive")
    return value


def _namespace(items: list[tuple[str, bool]]) -> None:
    spellings, kinds = {}, {}
    for path, is_file in items:
        parts = portable_path(path)
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            if spellings.setdefault(path_key(prefix), prefix) != prefix:
                raise UnsafePath(f"Conflit de casse/Unicode : {prefix}")
        if path in kinds and kinds[path] != is_file:
            raise Conflict(f"Conflit fichier/dossier : {path}")
        kinds[path] = is_file
    for path in kinds:
        parts = path.split("/")
        if any(kinds.get("/".join(parts[:i])) for i in range(1, len(parts))):
            raise Conflict(f"Un fichier bloque un dossier : {path}")


def _space(tree: Tree, size: int) -> tuple[int, int]:
    free = shutil.disk_usage(tree.root).free
    reserve = max(16 * 1024 * 1024, size // 100)
    if free < size + reserve:
        raise ColdVaultError("Espace libre insuffisant, marge de sécurité comprise")
    return free, reserve


@dataclass(frozen=True)
class ImportSource:
    path: str  # Chemin final dans Archives ; jamais un chemin source dans le manifeste.
    root: str
    relative: str


@dataclass(frozen=True)
class ImportPlan:
    source: str
    target: str
    base_sha256: str
    media_id: str
    candidate: Manifest
    new: tuple[str, ...]
    identical: tuple[str, ...]
    conflicts: tuple[str, ...]
    copy_bytes: int
    free_bytes: int
    source_files: tuple[ImportSource, ...] = ()
    directories: tuple[str, ...] = ()


def _build_plan(tree, previous, media_id, target, files, directories, trees, control):
    if pending_operations(tree):
        raise Conflict("Une opération interrompue doit être reprise avant un nouvel ajout")
    target = _target(target, previous.archive_categories)
    existing = [(p, stat.S_ISREG(i.st_mode)) for p, i in tree.walk(only_roots={"Archives"})]
    _namespace(existing + [(p, False) for p in directories] + [(f.path, True) for f in files])
    old = {e.path: e for e in previous.files}
    entries, new, identical, conflicts = list(previous.files), [], [], []
    for item in files:
        control.checkpoint()
        source = trees[item.root]
        if (source.root / item.relative).is_relative_to(tree.root):
            raise UnsafePath("Les sources doivent être extérieures à l'archive")
        info = source.stat(item.relative)
        digest, size, mtime = hash_file(
            source,
            item.relative,
            control,
            lambda n, p=item.path, s=info.st_size: control.emit("analyse source", p, n, s, n, s),
        )
        entry = Entry(item.path, item.path, size, digest, previous.generation + 1, mtime)
        if item.path in old:
            if (old[item.path].sha256, old[item.path].size) == (digest, size) and _inspect(
                tree, old[item.path], control
            ).status == "verified":
                identical.append(item.path)
            else:
                conflicts.append(item.path)
        elif tree.exists(item.path):
            conflicts.append(item.path)  # Ne jamais adopter un fichier manuel.
        else:
            entries.append(entry)
            new.append(item.path)
    candidate = replace(
        previous,
        generation=previous.generation + 1,
        generation_id=str(uuid.uuid4()),
        created_utc=utc_now(),
        parent_sha256=previous.digest,
        changes=(),
        files=tuple(sorted(entries, key=lambda e: e.path)),
        total_files=len(entries),
        total_bytes=sum(e.size for e in entries),
    )
    candidate.validate()
    new_set = set(new)
    size = sum(e.size for e in entries if e.path in new_set)
    free, _ = _space(tree, size)
    return ImportPlan(
        next(iter(trees), ""),
        target,
        previous.digest,
        media_id,
        candidate,
        tuple(new),
        tuple(identical),
        tuple(conflicts),
        size,
        free,
        tuple(f for f in files if f.path in new_set),
        tuple(p for p in directories if not tree.exists(p)),
    )


def _snapshot(found):
    return [(p, i.st_size, i.st_mtime_ns) for p, i in found]


def plan_import(
    destination: Path | str,
    expected_media_id: str,
    source: Path | str,
    target: str,
    *,
    control: Control | None = None,
) -> ImportPlan:
    """Compatibilité CLI : importe le contenu d'un dossier, sans son nom englobant."""
    control = control or Control()
    with Tree(destination) as tree, Tree(source) as incoming:
        previous, _ = _identity(tree, expected_media_id)
        _target(target, previous.archive_categories)
        _assert_separate({"source": incoming}, tree)
        found = list(incoming.walk())
        root = str(incoming.root)
        files = [
            ImportSource(f"{target}/{p}", root, p) for p, i in found if stat.S_ISREG(i.st_mode)
        ]
        directories = [target] + [f"{target}/{p}" for p, i in found if stat.S_ISDIR(i.st_mode)]
        result = _build_plan(
            tree, previous, expected_media_id, target, files, directories, {root: incoming}, control
        )
        if _snapshot(incoming.walk()) != _snapshot(found):
            raise Conflict("La source a changé pendant l'analyse ; recommencer")
        return result


def plan_selection(
    destination: Path | str,
    expected_media_id: str,
    selections: list[Path | str],
    target: str,
    *,
    control: Control | None = None,
) -> ImportPlan:
    """Sélection Finder : fichiers directs et dossiers conservant leur nom."""
    control = control or Control()
    with ExitStack() as stack:
        tree = stack.enter_context(Tree(destination))
        previous, _ = _identity(tree, expected_media_id)
        _target(target, previous.archive_categories)
        chosen = []
        for value in selections:
            path = Path(value).absolute()
            if path.is_symlink():
                raise UnsafePath("Une source ne peut pas être un lien")
            path = path.resolve(strict=True)
            if path not in chosen:
                chosen.append(path)
        if not chosen:
            raise ColdVaultError("Sélectionner au moins un fichier ou un dossier")
        # Un dossier sélectionné englobe ses descendants ; aucune double importation.
        chosen = [
            p
            for p in chosen
            if not any(
                p != other and p.is_relative_to(other) and other.is_dir() for other in chosen
            )
        ]
        trees, files, directories, snapshots = {}, [], [target], []
        for path in chosen:
            control.checkpoint()
            portable_path(path.name)
            if path.is_dir():
                incoming = stack.enter_context(Tree(path))
                _assert_separate({"source": incoming}, tree)
                root = str(incoming.root)
                trees[root] = incoming
                found = list(incoming.walk())
                snapshots.append((incoming, _snapshot(found)))
                directories.append(f"{target}/{path.name}")
                for relative, info in found:
                    final = f"{target}/{path.name}/{relative}"
                    if stat.S_ISREG(info.st_mode):
                        files.append(ImportSource(final, root, relative))
                    else:
                        directories.append(final)
            else:
                incoming = stack.enter_context(Tree(path.parent))
                root = str(incoming.root)
                trees[root] = incoming
                files.append(ImportSource(f"{target}/{path.name}", root, path.name))
        # Deux sources distinctes nommées pareil ne doivent pas être fusionnées.
        names = [p.name for p in chosen]
        check_namespace(names)
        result = _build_plan(
            tree, previous, expected_media_id, target, files, directories, trees, control
        )
        if any(_snapshot(incoming.walk()) != snapshot for incoming, snapshot in snapshots):
            raise Conflict("Une source a changé pendant l'analyse ; recommencer")
        return result


def pending_operations(tree: Tree) -> list[dict]:
    if not tree.exists(JOBS):
        return []
    starts, finished = {}, set()
    for path, info in tree.walk(relative=JOBS):
        if not path.startswith(JOBS + "/") or not stat.S_ISREG(info.st_mode):
            continue
        if path.endswith(".start.json"):
            value = strict_json(tree.read(path))
            if not isinstance(value, dict):
                raise ColdVaultError("Journal invalide")
            operation_id = str(uuid.UUID(value["operation_id"]))
            if path != f"{JOBS}/{operation_id}.start.json":
                raise Conflict("Identifiant du journal incohérent")
            starts[operation_id] = value
        elif path.endswith(".finish.json"):
            finished.add(Path(path).name.removesuffix(".finish.json"))
    return [v for k, v in starts.items() if k not in finished]


def _begin(
    tree: Tree,
    previous: Manifest | None,
    candidate: Manifest,
    media_id: str,
    paths: list[str],
    *,
    kind: str,
    target: str = "",
    sources: dict | None = None,
    directories: tuple[str, ...] = (),
    identical_files: int = 0,
    operation_id: str | None = None,
    relocations: dict[str, str] | None = None,
    restore_origins: dict[str, str] | None = None,
    reconcile: dict[str, str | None] | None = None,
) -> dict:
    operation_id = operation_id or str(uuid.uuid4())
    candidate_path = f"{JOBS}/{operation_id}.candidate.json"
    tree.write_new(candidate_path, candidate.to_bytes())
    job = {
        "operation_id": operation_id,
        "kind": kind,
        "media_id": media_id,
        "archive_id": candidate.archive_id,
        "manifest_sha256": candidate.digest,
        "base_sha256": previous.digest if previous else None,
        "target": target,
        "started_utc": utc_now(),
        "temporaries": {p: f"{p.rsplit('/', 1)[0]}/.cv-{uuid.uuid4().hex}.part" for p in paths},
        "sources": sources,
        "directories": directories,
        "identical_files": identical_files,
        "relocations": relocations,
        "restore_origins": restore_origins,
        "reconcile": reconcile,
    }
    tree.write_new(f"{JOBS}/{operation_id}.start.json", json_bytes(job))
    return job


def _resume(tree: Tree, media_id: str, kind: str) -> tuple[dict, Manifest]:
    jobs = pending_operations(tree)
    if len(jobs) != 1:
        raise Conflict("Une seule opération interrompue est attendue")
    job = jobs[0]
    operation_id = str(uuid.UUID(job["operation_id"]))
    candidate = Manifest.from_bytes(tree.read(f"{JOBS}/{operation_id}.candidate.json"))
    read_media(tree, candidate, media_id)
    if (
        job["kind"] != kind
        or job["media_id"] != media_id
        or job["archive_id"] != candidate.archive_id
        or job["manifest_sha256"] != candidate.digest
        or candidate.format_version != 2
    ):
        raise Conflict("Journal associé à une autre opération ou identité")
    current = current_manifest(tree) if tree.exists(CURRENT) else None
    if (current.digest if current else None) not in {job["base_sha256"], candidate.digest}:
        raise Conflict("La référence courante a changé depuis l'interruption")
    expected = {e.path for e in candidate.files}
    if not isinstance(job.get("temporaries"), dict):
        raise ColdVaultError("Liste des temporaires invalide")
    if kind in {"import", "categories"}:
        if type(job.get("identical_files", 0)) is not int or job.get("identical_files", 0) < 0:
            raise ColdVaultError("Nombre de fichiers identiques invalide dans le journal")
        base = next(
            (
                Manifest.from_bytes(tree.read(p))
                for p, info in tree.walk(only_roots={"Manifestes"})
                if p.startswith(HISTORY + "/")
                and stat.S_ISREG(info.st_mode)
                and p.endswith(f"-{job['base_sha256']}.json")
            ),
            None,
        )
        if (
            base is None
            or base.digest != job["base_sha256"]
            or candidate.parent_sha256 != base.digest
            or candidate.generation != base.generation + 1
        ):
            raise Conflict("Référence parente du journal invalide")
        _additive(base, candidate)
        added = expected - {e.path for e in base.files}
        if kind == "categories":
            if candidate.files != base.files or job["temporaries"]:
                raise Conflict("Un changement de catégories ne doit pas modifier les fichiers")
        else:
            target = _target(job["target"], candidate.archive_categories)
        if set(job["temporaries"]) != added or (
            kind == "import" and any(not p.startswith(target + "/") for p in added)
        ):
            raise Conflict("Ajouts incohérents dans le journal")
        if job.get("sources") is not None:
            if not isinstance(job["sources"], dict) or set(job["sources"]) != added:
                raise Conflict("Sources incohérentes dans le journal")
            for item in job["sources"].values():
                portable_path(item["relative"])
                if not Path(item["root"]).is_absolute():
                    raise UnsafePath("Une source de reprise doit être absolue")
        if not isinstance(job.get("directories", []), list | tuple):
            raise UnsafePath("Dossiers du journal invalides")
        for directory in job.get("directories", []):
            _target(directory, candidate.archive_categories)
            if kind == "import" and directory != target and not directory.startswith(target + "/"):
                raise UnsafePath("Dossier hors de l'import")
    elif kind == "initialize":
        if (
            candidate.generation != 1
            or candidate.files
            or job["base_sha256"] is not None
            or job["temporaries"]
        ):
            raise Conflict("Journal d'initialisation invalide")
    elif set(job["temporaries"]) != expected:
        raise Conflict("Inventaire de réplication incomplet dans le journal")
    for final, temporary in job["temporaries"].items():
        portable_path(temporary)
        parent, _, name = temporary.rpartition("/")
        if (
            final not in expected
            or parent != final.rpartition("/")[0]
            or not name.startswith(".cv-")
            or not name.endswith(".part")
        ):
            raise UnsafePath("Chemin temporaire du journal invalide")
        uuid.UUID(name[4:-5])
    return job, candidate


def _recover_temporaries(tree: Tree, job: dict) -> None:
    for temporary in job["temporaries"].values():
        if tree.exists(temporary):
            tree.publish(temporary, f".coldvault/residuals/{uuid.uuid4().hex}.part")


def resume_initialization(destination: Path | str, expected_media_id: str) -> Manifest:
    with Tree(destination) as tree:
        _resume(tree, expected_media_id, "initialize")  # Identité avant toute écriture.
        with media_lock(tree):
            job, manifest = _resume(tree, expected_media_id, "initialize")
            _structure(tree, manifest.archive_categories)
            _finish(tree, job, manifest)
            return manifest


def _finish(tree: Tree, job: dict, candidate: Manifest, report: Report | None = None) -> None:
    previous = tree.read(CURRENT) if tree.exists(CURRENT) else None
    current = Manifest.from_bytes(previous) if previous else None
    if (current.digest if current else None) not in {job["base_sha256"], candidate.digest}:
        raise Conflict("La référence courante a changé")
    if report:
        tree.write_new(f"Rapports/{report.report_id}.json", report.to_bytes())
    _publish(tree, candidate, previous)
    tree.write_new(
        f"{JOBS}/{job['operation_id']}.finish.json",
        json_bytes(
            {
                "status": (
                    "replica_verified"
                    if report
                    else "edit_verified"
                    if job["kind"] == "edit"
                    else "import_verified"
                ),
                "manifest_sha256": candidate.digest,
                "finished_utc": utc_now(),
            }
        ),
    )


def import_files(
    destination: Path | str,
    expected_media_id: str,
    plan: ImportPlan | None = None,
    *,
    resume_source: Path | str | None = None,
    resume: bool = False,
    control: Control | None = None,
) -> Manifest:
    control = control or Control()
    resuming = resume or resume_source is not None
    with ExitStack() as stack:
        tree = stack.enter_context(Tree(destination))
        _identity(tree, expected_media_id)
        stack.enter_context(media_lock(tree))
        previous, _ = _identity(tree, expected_media_id)
        if resuming:
            job, candidate = _resume(tree, expected_media_id, "import")
            target = _target(job["target"], candidate.archive_categories)
            sources = job.get("sources")
            if resume_source is not None:
                root = stack.enter_context(Tree(resume_source))
                _assert_separate({"source": root}, tree)
                sources = {
                    p: {"root": str(root.root), "relative": p[len(target) + 1 :]}
                    for p in job["temporaries"]
                }
            if sources is None:
                raise Conflict("Resélectionner le dossier source de cet ancien import")
        else:
            if plan is None or plan.media_id != expected_media_id:
                raise Conflict("Plan d'import requis pour ce support")
            if pending_operations(tree):
                raise Conflict("Une opération interrompue doit être reprise")
            if (
                previous.digest != plan.base_sha256
                or plan.candidate.parent_sha256 != previous.digest
            ):
                raise Conflict("Plan périmé : la génération a changé")
            if plan.conflicts:
                raise Conflict("Conflits : choisir un autre nom ou dossier cible, puis réanalyser")
            if not plan.new and not plan.directories:
                return previous
            candidate, target = plan.candidate, plan.target
            _target(target, candidate.archive_categories)
            _additive(previous, candidate)
            added = {e.path for e in candidate.files} - {e.path for e in previous.files}
            if added != set(plan.new):
                raise Conflict("Plan incohérent")
            sources = {f.path: {"root": f.root, "relative": f.relative} for f in plan.source_files}
            if set(sources) != added:
                raise Conflict("Sources du plan incomplètes")
            if any(tree.exists(p) for p in plan.new):
                raise Conflict("Un fichier cible est apparu depuis l'analyse ; réanalyser")
            _space(tree, plan.copy_bytes)
            job = None
        # Vérifier toutes les sources avant toute modification ou récupération.
        candidate_paths = {e.path for e in candidate.files}
        for path, item in sources.items():
            portable_path(item["relative"])
            source_path = Path(item["root"]).resolve(strict=True) / item["relative"]
            if source_path.is_relative_to(tree.root):
                raise UnsafePath("Les sources doivent être extérieures à l'archive")
            if path not in candidate_paths:
                raise Conflict("Source hors du manifeste candidat")
        directories = job.get("directories", []) if job else plan.directories
        _namespace(
            [(p, stat.S_ISREG(i.st_mode)) for p, i in tree.walk(only_roots={"Archives"})]
            + [(p, False) for p in directories]
            + [(p, True) for p in sources]
        )
        if job is None:
            job = _begin(
                tree,
                previous,
                candidate,
                expected_media_id,
                list(plan.new),
                kind="import",
                target=target,
                sources=sources,
                directories=plan.directories,
                identical_files=len(plan.identical),
            )
        else:
            _recover_temporaries(tree, job)
        entries = {e.path: e for e in candidate.files}
        _space(tree, sum(entries[p].size for p in job["temporaries"] if not tree.exists(p)))
        completed, total, trees = 0, sum(entries[p].size for p in job["temporaries"]), {}
        for path, temporary in job["temporaries"].items():
            control.checkpoint()
            if not path.startswith(target + "/"):
                raise UnsafePath("Import hors du dossier cible")
            entry = entries[path]
            if tree.exists(path):
                if not resuming:
                    raise Conflict(f"Fichier apparu pendant l'import : {path}")
                if _inspect(tree, entry, control).status != "verified":
                    raise Conflict(f"Existant différent, jamais écrasé : {path}")
            else:
                item = sources[path]
                if item["root"] not in trees:
                    trees[item["root"]] = stack.enter_context(Tree(item["root"]))
                _transfer(
                    trees[item["root"]],
                    item["relative"],
                    tree,
                    temporary,
                    entry,
                    control,
                    completed,
                    total,
                )
            if _inspect(tree, entry, control).status != "verified":
                raise ColdVaultError(f"Fichier définitif non conforme : {path}")
            completed += entry.size
        for directory in directories:
            _target(directory, candidate.archive_categories)
            _mkdir(tree, directory)
        control.checkpoint()
        read_media(tree, candidate, expected_media_id)
        _finish(tree, job, candidate)
        return candidate


def configure_categories(
    destination: Path | str, media_id: str, categories: tuple[str, ...]
) -> Manifest:
    categories = tuple(categories)
    validate_categories(categories)
    with Tree(destination) as tree:
        _identity(tree, media_id)
        with media_lock(tree):
            previous, _ = _identity(tree, media_id)
            if pending_operations(tree):
                raise Conflict("Reprendre l'opération interrompue avant de changer les catégories")
            if not set(previous.archive_categories).issubset(categories):
                raise Conflict("Les catégories existantes doivent être conservées")
            if previous.archive_categories == categories:
                return previous
            candidate = replace(
                previous,
                categories=categories,
                generation=previous.generation + 1,
                generation_id=str(uuid.uuid4()),
                created_utc=utc_now(),
                parent_sha256=previous.digest,
                changes=(),
            )
            candidate.validate()
            job = _begin(tree, previous, candidate, media_id, [], kind="categories")
            _structure(tree, categories)
            _finish(tree, job, candidate)
            return candidate


def resume_categories(destination: Path | str, media_id: str) -> Manifest:
    with Tree(destination) as tree:
        _resume(tree, media_id, "categories")
        with media_lock(tree):
            job, candidate = _resume(tree, media_id, "categories")
            _structure(tree, candidate.archive_categories)
            _finish(tree, job, candidate)
            return candidate


def create_folder(destination: Path | str, media_id: str, relative: str) -> None:
    """Création explicite d'un dossier vide, sans adoption de données ni nouvelle référence."""
    with Tree(destination) as tree:
        _identity(tree, media_id)
        with media_lock(tree):
            manifest, _ = _identity(tree, media_id)
            _target(relative, manifest.archive_categories)
            if pending_operations(tree):
                raise Conflict("Reprendre l'import interrompu avant de créer un dossier")
            _namespace(
                [(p, stat.S_ISREG(i.st_mode)) for p, i in tree.walk(only_roots={"Archives"})]
                + [(relative, False)]
            )
            if tree.exists(relative):
                raise Conflict("Ce dossier existe déjà")
            _mkdir(tree, relative)


def _additive(previous: Manifest, candidate: Manifest) -> None:
    current = {e.path: e for e in candidate.files}
    if (
        candidate.changes
        or candidate.archive_id != previous.archive_id
        or candidate.generation <= previous.generation
        or not set(previous.archive_categories).issubset(candidate.archive_categories)
        or any(current.get(e.path) != e for e in previous.files)
    ):
        raise Conflict("La génération ne conserve pas les données précédentes")


def verify_archive(
    destination: Path | str,
    expected_media_id: str,
    *,
    reference: Manifest | None = None,
    reconnected: bool = False,
    control: Control | None = None,
) -> Report:
    with ExitStack() as stack:
        tree = stack.enter_context(Tree(destination))
        _identity(tree, expected_media_id)
        stack.enter_context(media_lock(tree))
        current, _ = _identity(tree, expected_media_id)
        manifest = reference or current
        if manifest.digest != current.digest:
            raise Conflict("Le support ne porte pas la génération de référence choisie")
        report = verify(
            manifest,
            tree,
            expected_media_id=expected_media_id,
            control=control,
            context="after_reconnection" if reconnected else "standalone",
            user_declared_reconnected=reconnected,
        )
        tree.write_new(f"Rapports/{report.report_id}.json", report.to_bytes())
        return report


def archive_status(destination: Path | str, expected_media_id: str) -> dict:
    with Tree(destination) as tree:
        manifest, media = _identity(tree, expected_media_id)
        reports = []
        for path, info in tree.walk(only_roots={"Rapports"}):
            if stat.S_ISREG(info.st_mode) and path.endswith(".json"):
                value = strict_json(tree.read(path))
                if (
                    isinstance(value, dict)
                    and value.get("media_id") == media["media_id"]
                    and value.get("archive_id") == manifest.archive_id
                    and value.get("context") in {"standalone", "after_reconnection", "immediate"}
                ):
                    reports.append(value)
        latest = max(reports, key=lambda r: r["finished_utc"], default=None)
        full = bool(
            latest and latest.get("ok") and latest.get("manifest_sha256") == manifest.digest
        )
        return {
            "manifest": manifest,
            "media": media,
            "state": "fully_verified"
            if full
            else ("changed_since_verification" if latest else "imports_verified_only"),
            "last_full_check": latest["finished_utc"] if latest else None,
            "pending": pending_operations(tree),
        }


def _history(tree: Tree, manifest: Manifest) -> list[Manifest]:
    chain = []
    for path, info in tree.walk(only_roots={"Manifestes"}):
        if path.startswith(HISTORY + "/") and stat.S_ISREG(info.st_mode) and path.endswith(".json"):
            item = Manifest.from_bytes(tree.read(path))
            if path != f"{HISTORY}/{item.filename}" or item.archive_id != manifest.archive_id:
                raise Conflict("Historique invalide")
            chain.append(item)
    chain.sort(key=lambda m: m.generation)
    if len(chain) != manifest.generation or chain[-1].digest != manifest.digest:
        raise Conflict("Historique incomplet ou divergent")
    references = {}
    for index, item in enumerate(chain):
        if item.generation != index + 1:
            raise Conflict("Historique discontinu")
        if index:
            validate_transition(chain[index - 1], item, references)
        references[item.digest] = item
    return chain


def replicate_archive(
    source: Path | str,
    source_media_id: str,
    destination: Path | str,
    destination_media_id: str | None = None,
    *,
    label: str = "Copie B",
    resume: bool = False,
    control: Control | None = None,
    expected_destination_root_id: tuple[int, int] | None = None,
    expected_manifest_sha256: str | None = None,
) -> tuple[Manifest, dict, Report]:
    """Créer/actualiser une copie. Les existants de B sont intégralement relus.

    Une destination vierge reçoit une nouvelle identité. Une destination déjà
    initialisée doit appartenir à la même archive, sans divergence d'historique.
    """
    control = control or Control()
    if resume and not destination_media_id:
        raise Conflict("Une reprise exige l'identifiant du support destination")
    with ExitStack() as stack:
        incoming = stack.enter_context(Tree(source))
        tree = stack.enter_context(Tree(destination))
        _assert_separate({"archive": incoming}, tree)
        if expected_destination_root_id is not None and tree.root_id != tuple(
            expected_destination_root_id
        ):
            raise Conflict("La destination sélectionnée a changé")
        if incoming.root_id[0] == tree.root_id[0] and incoming.root == tree.root:
            raise Conflict("Choisir deux supports distincts")
        # Verrous non bloquants : une réplication inverse concurrente échoue proprement.
        manifest, _ = _identity(incoming, source_media_id)
        stack.enter_context(media_lock(incoming))
        manifest, _ = _identity(incoming, source_media_id)
        source_head = manifest.digest
        if (
            not resume
            and expected_manifest_sha256 is not None
            and manifest.digest != expected_manifest_sha256
        ):
            raise Conflict("Le manifeste source a changé depuis le plan")
        status = archive_status(source, source_media_id)
        if status["state"] != "fully_verified" or status["pending"]:
            raise Conflict("Vérifier entièrement la génération source avant de créer une copie")
        history = _history(incoming, manifest)
        if not label.strip():
            raise ColdVaultError("Nom de support requis")
        if destination_media_id is None:
            if list(tree.walk(skip_roots=SYSTEM_NAMES)):
                raise Conflict("Destination non vide : fournir son identifiant de support")
            _space(tree, manifest.total_bytes)
            stack.enter_context(media_lock(tree))
            media = {
                "format_version": 1,
                "media_id": str(uuid.uuid4()),
                "archive_id": manifest.archive_id,
                "label": label,
                "created_utc": utc_now(),
            }
            tree.write_new(MARKER, json_bytes(media))
            _structure(tree, manifest.archive_categories)
        else:
            media = read_media(tree, manifest, destination_media_id)
            if media["media_id"] == source_media_id:
                raise Conflict("Les deux supports portent le même identifiant physique")
            stack.enter_context(media_lock(tree))
            read_media(tree, manifest, destination_media_id)
        if media["media_id"] == source_media_id:
            raise Conflict("Les deux supports portent le même identifiant physique")
        previous = current_manifest(tree) if tree.exists(CURRENT) else None
        if previous:
            if previous.digest not in {m.digest for m in history}:
                raise Conflict(
                    "La destination appartient à une génération divergente ou plus récente"
                )
        if resume:
            job, candidate = _resume(tree, media["media_id"], "replication")
            if candidate.digest not in {m.digest for m in history}:
                raise Conflict("La source ne possède pas la référence de l'opération interrompue")
            manifest = candidate
            history = [m for m in history if m.generation <= candidate.generation]
            if expected_manifest_sha256 is not None and manifest.digest != expected_manifest_sha256:
                raise Conflict("La génération à copier a changé depuis le plan")
            _recover_temporaries(tree, job)
        else:
            if expected_manifest_sha256 is not None and manifest.digest != expected_manifest_sha256:
                raise Conflict("Le manifeste source a changé depuis le plan")
            if pending_operations(tree):
                raise Conflict("Réplication interrompue : demander une reprise explicite")
            from .mutations import replica_inventory

            inventory = replica_inventory(tree, previous, manifest, history, control=control)
            if inventory["unexpected_files"]:
                raise Conflict(
                    f"Fichiers inattendus sur la destination : {inventory['unexpected_files']}"
                )
            allowed = {"copy", "reuse_after_hash", "relocate", "move_existing", "trash_existing"}
            if any(a["action"] not in allowed for a in inventory["actions"]):
                raise Conflict("Copie existante altérée ou incomplète ; aucun écrasement")
            _space(tree, inventory["copy_bytes"])
            job = _begin(
                tree,
                previous,
                manifest,
                media["media_id"],
                [e.path for e in manifest.files],
                kind="replication",
                reconcile=inventory["reconcile"],
            )
        from .mutations import apply_replica_changes

        apply_replica_changes(tree, previous, manifest, history, job, control)
        _structure(tree, manifest.archive_categories)
        completed = 0
        for entry in manifest.files:
            control.checkpoint()
            if tree.exists(entry.path):
                if _inspect(tree, entry, control).status != "verified":
                    raise Conflict(f"Copie existante altérée, jamais écrasée : {entry.path}")
            else:
                _transfer(
                    incoming,
                    entry.path,
                    tree,
                    job["temporaries"][entry.path],
                    entry,
                    control,
                    completed,
                    manifest.total_bytes,
                )
            completed += entry.size
        report = verify(
            manifest,
            tree,
            expected_media_id=media["media_id"],
            control=control,
            context="immediate",
        )
        if not report.ok:
            tree.write_new(f"Rapports/{report.report_id}.json", report.to_bytes())
            raise ColdVaultError("La copie n'est pas entièrement conforme ; référence non publiée")
        read_media(incoming, manifest, source_media_id)
        if current_manifest(incoming).digest != source_head:
            raise Conflict("La génération source a changé")
        for item in history:
            _immutable(tree, f"{HISTORY}/{item.filename}", item.to_bytes())
        _finish(tree, job, manifest, report)
        return manifest, media, report


def plan_replication(
    source: Path | str,
    source_media_id: str,
    destination: Path | str,
    destination_media_id: str | None = None,
    *,
    control: Control | None = None,
) -> dict:
    """Préparation en lecture seule, y compris devant une destination vierge."""
    control = control or Control()
    with Tree(source) as incoming, Tree(destination) as tree:
        _assert_separate({"archive": incoming}, tree)
        manifest, _ = _identity(incoming, source_media_id)
        state = archive_status(source, source_media_id)
        if state["state"] != "fully_verified" or state["pending"]:
            raise Conflict("Vérifier entièrement la génération source avant réplication")
        history = _history(incoming, manifest)
        source_generation = manifest.generation
        previous, media, pending = None, None, []
        if destination_media_id:
            media = read_media(tree, manifest, destination_media_id)
            if media["media_id"] == source_media_id:
                raise Conflict("Deux identifiants physiques distincts sont requis")
            previous = current_manifest(tree) if tree.exists(CURRENT) else None
            pending = pending_operations(tree)
            if previous and previous.digest not in {m.digest for m in history}:
                raise Conflict("La destination possède une génération divergente ou plus récente")
            if pending:
                _, candidate = _resume(tree, destination_media_id, "replication")
                if candidate.digest not in {m.digest for m in history}:
                    raise Conflict("La source ne possède pas la référence de la reprise")
                manifest = candidate
        elif list(tree.walk(skip_roots=SYSTEM_NAMES)):
            raise Conflict("Destination non vide : fournir son identifiant de support")
        from .mutations import replica_inventory

        inventory = replica_inventory(
            tree, previous, manifest, history, job=pending[0] if pending else None, control=control
        )
        actions, size, extras = (
            inventory["actions"],
            inventory["copy_bytes"],
            inventory["unexpected_files"],
        )
        free = shutil.disk_usage(tree.root).free
        reserve = max(16 * 1024 * 1024, size // 100)
        return {
            "archive_id": manifest.archive_id,
            "media_id": destination_media_id or "Nouveau support",
            "generation": manifest.generation,
            "source_generation": source_generation,
            "previous_generation": previous.generation if previous else 0,
            "total_files": manifest.total_files,
            "total_bytes": manifest.total_bytes,
            "copy_bytes": size,
            "reconcile": inventory["reconcile"],
            "free_bytes": free,
            "reserve_bytes": reserve,
            "space_ok": free >= size + reserve,
            "actions": actions,
            "unexpected_files": extras,
            "incomplete_operations": pending,
            "destination_root_id": tree.root_id,
            "manifest_sha256": manifest.digest,
        }


def export_archive(destination: Path | str, media_id: str, output: Path | str) -> int:
    """Export portable de la référence, de son historique et des rapports de ce support."""
    with Tree(destination) as tree, Tree(output) as target:
        _assert_separate({"archive": tree}, target)
        manifest, _ = _identity(tree, media_id)
        chain = _history(tree, manifest)
        files = {manifest.filename: manifest.to_bytes()}
        files.update({m.filename: m.to_bytes() for m in chain})
        files[f"{manifest.filename}.sha256"] = f"{manifest.digest}  {manifest.filename}\n".encode(
            "ascii"
        )
        for path, info in tree.walk(only_roots={"Rapports"}):
            if stat.S_ISREG(info.st_mode) and path.endswith(".json"):
                files[f"rapport-{media_id}-{Path(path).name}"] = tree.read(path)
        if any(target.exists(name) for name in files):
            raise Conflict("Un fichier d'export existe déjà ; choisir un dossier vide")
        for name, data in files.items():
            target.write_new(name, data)
        return len(files)
