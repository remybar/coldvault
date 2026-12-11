"""Format public v1. Aucun chemin absolu ni donnée spécifique à un OS."""

import hashlib
import json
import re
import unicodedata
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from .errors import ColdVaultError, UnsafePath

FORMAT = 1
DEFAULT_CATEGORIES = ("Famille", "Remy", "Angelique")
RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
RESERVED |= {f"{kind}{i}" for kind in ("COM", "LPT") for i in "123456789¹²³"}
HEX = re.compile(r"[0-9a-f]{64}\Z")


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def portable_path(value: str, *, metadata: bool = False) -> tuple[str, ...]:
    if not isinstance(value, str) or not value:
        raise UnsafePath("Chemin relatif vide ou invalide")
    parts = value.split("/")
    for part in parts:
        if not part or part in (".", "..") or part.endswith((" ", ".")):
            raise UnsafePath(f"Composant de chemin interdit : {value!r}")
        if any(c in '<>:"\\|?*' or ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in part):
            raise UnsafePath(f"Nom incompatible : {value!r}")
        if part.split(".")[0].rstrip(" ").upper() in RESERVED:
            raise UnsafePath(f"Nom réservé Windows : {value!r}")
        if len(part.encode("utf-16-le")) // 2 > 255 or len(part.encode("utf-8")) > 255:
            raise UnsafePath(f"Nom trop long : {value!r}")
    # Marge conservatrice pour les chemins Windows traditionnels ; préfixe absolu testé à la copie.
    limit = 256 if metadata else 220
    if len(value.encode("utf-16-le")) // 2 > limit:
        raise UnsafePath(f"Chemin relatif trop long (limite {limit}) : {value!r}")
    return tuple(parts)


def path_key(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()


def check_namespace(paths: list[str]) -> None:
    """Inclut les préfixes : A/x et a/y sont aussi un conflit de dossiers."""
    seen: dict[str, str] = {}
    files = set(paths)
    for path in paths:
        parts = portable_path(path)
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            key = path_key(prefix)
            previous = seen.setdefault(key, prefix)
            if previous != prefix:
                raise UnsafePath(f"Conflit de casse/Unicode : {previous!r}, {prefix!r}")
            if i < len(parts) and prefix in files:
                raise UnsafePath(f"Un fichier est aussi utilisé comme dossier : {prefix!r}")
    if len(files) != len(paths):
        raise UnsafePath("Chemins dupliqués")


def validate_categories(values: tuple[str, ...]) -> None:
    if not values or any(len(portable_path(value)) != 1 for value in values):
        raise UnsafePath("Prévoir au moins une catégorie, avec un nom simple par catégorie")
    check_namespace(list(values))


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def strict_json(data: bytes) -> object:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ColdVaultError(f"Clé JSON dupliquée : {key}")
            result[key] = value
        return result

    try:
        return json.loads(
            data.decode("utf-8"),
            object_pairs_hook=pairs,
            parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)),
        )
    except (ValueError, UnicodeError) as exc:
        raise ColdVaultError(f"JSON invalide : {exc}") from exc


@dataclass(frozen=True)
class Entry:
    path: str
    logical_path: str
    size: int
    sha256: str
    revision: int
    mtime_ns: int | None = None


@dataclass(frozen=True)
class Change:
    kind: str
    path: str
    destination: str | None = None
    reference_sha256: str | None = None


@dataclass(frozen=True)
class Manifest:
    format_version: int
    archive_id: str
    name: str
    generation: int
    created_utc: str
    roots: tuple[str, ...]
    files: tuple[Entry, ...]
    total_files: int
    total_bytes: int
    parent_sha256: str | None = None
    generation_id: str | None = None
    categories: tuple[str, ...] | None = None
    changes: tuple[Change, ...] = ()

    @property
    def archive_categories(self) -> tuple[str, ...]:
        return self.categories if self.categories is not None else DEFAULT_CATEGORIES

    def validate(self) -> None:
        try:
            if type(self.format_version) is not int or self.format_version not in (1, 2):
                raise ValueError("Version de format non prise en charge")
            if str(uuid.UUID(self.archive_id)) != self.archive_id:
                raise ValueError("Identifiant d'archive non canonique")
            if not isinstance(self.name, str) or not self.name.strip():
                raise ValueError("Nom d'archive requis")
            if type(self.generation) is not int or not 1 <= self.generation <= 999999:
                raise ValueError("Génération invalide")
            if not self.created_utc.endswith("Z"):
                raise ValueError("Date UTC requise")
            datetime.fromisoformat(self.created_utc.replace("Z", "+00:00"))
            if not self.roots or any(len(portable_path(r)) != 1 for r in self.roots):
                raise ValueError("Racines logiques invalides")
            check_namespace(list(self.roots))
            if self.generation == 1 and self.parent_sha256 is not None:
                raise ValueError("La première génération ne possède pas de parent")
            if self.generation > 1 and not HEX.fullmatch(self.parent_sha256 or ""):
                raise ValueError("Empreinte du parent requise")
            if self.format_version == 2:
                if str(uuid.UUID(self.generation_id)) != self.generation_id:
                    raise ValueError("Identifiant de génération invalide")
                validate_categories(self.archive_categories)
            elif self.generation_id is not None:
                raise ValueError("generation_id est réservé au format 2")
            if self.format_version == 1 and self.categories is not None:
                raise ValueError("categories est réservé au format 2")
            if self.changes:
                if self.format_version != 2 or self.generation == 1:
                    raise ValueError("Changements réservés aux générations suivantes du format 2")
                check_namespace([change.path for change in self.changes])
                for change in self.changes:
                    if change.kind not in {"move", "delete", "restore"}:
                        raise ValueError("Type de changement inconnu")
                    paths = [change.path]
                    if change.kind == "delete":
                        if change.destination is not None:
                            raise ValueError("Une suppression n'a pas de destination")
                    else:
                        if not isinstance(change.destination, str):
                            raise ValueError("Destination de changement requise")
                        paths.append(change.destination)
                    for path in paths:
                        parts = portable_path(path)
                        if (
                            len(parts) < 3
                            or parts[0] != "Archives"
                            or parts[1] not in self.archive_categories
                        ):
                            raise ValueError("Les racines et catégories sont protégées")
                    if change.kind == "restore":
                        if not HEX.fullmatch(change.reference_sha256 or ""):
                            raise ValueError("Référence de restauration requise")
                    elif change.reference_sha256 is not None:
                        raise ValueError("Référence réservée à la restauration")
                    if change.kind == "move" and (
                        change.destination == change.path
                        or change.destination.startswith(change.path + "/")
                    ):
                        raise ValueError("Déplacement circulaire")
            for entry in self.files:
                logical = portable_path(entry.logical_path)
                portable_path(entry.path)
                if len(logical) < 2 or logical[0] not in self.roots:
                    raise ValueError("Racine inconnue")
                if type(entry.revision) is not int or not 1 <= entry.revision <= self.generation:
                    raise ValueError("Révision invalide")
                if self.format_version == 2:
                    if (
                        len(logical) < 3
                        or logical[0] != "Archives"
                        or logical[1] not in self.archive_categories
                        or entry.path != entry.logical_path
                    ):
                        raise ValueError("Chemin hors des catégories Archives")
                elif entry.path != f"data/{entry.revision:06d}/{entry.logical_path}":
                    raise ValueError("Chemin physique incompatible avec la révision")
                if type(entry.size) is not int or entry.size < 0:
                    raise ValueError("Taille invalide")
                if not isinstance(entry.sha256, str) or not HEX.fullmatch(entry.sha256):
                    raise ValueError("Empreinte SHA-256 invalide")
                if entry.mtime_ns is not None and type(entry.mtime_ns) is not int:
                    raise ValueError("Horodatage invalide")
            if self.format_version == 2 and self.roots != ("Archives",):
                raise ValueError("Racines du format 2 invalides")
            check_namespace([e.path for e in self.files])
            # Les noms logiques historiques peuvent devenir des dossiers dans une autre génération.
            names = list(dict.fromkeys(e.logical_path for e in self.files))
            spellings: dict[str, str] = {}
            for name in names:
                for i in range(1, len(name.split("/")) + 1):
                    prefix = "/".join(name.split("/")[:i])
                    if spellings.setdefault(path_key(prefix), prefix) != prefix:
                        raise ValueError("Conflit de casse entre générations")
            if type(self.total_files) is not int or self.total_files != len(self.files):
                raise ValueError("Nombre total incohérent")
            if type(self.total_bytes) is not int or self.total_bytes != sum(
                e.size for e in self.files
            ):
                raise ValueError("Taille totale incohérente")
        except (ValueError, TypeError, AttributeError) as exc:
            raise ColdVaultError(f"Manifeste invalide : {exc}") from exc

    def to_bytes(self) -> bytes:
        self.validate()
        value = asdict(self)
        if self.format_version == 1 and self.generation_id is None:
            del value["generation_id"]  # Conserve exactement les empreintes des archives V1.
        if self.categories is None:
            del value["categories"]  # Conserve aussi les références V2 déjà publiées.
        if not self.changes:
            del value["changes"]
        return json_bytes(value)

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.to_bytes()).hexdigest()

    @property
    def filename(self) -> str:
        return f"g{self.generation:06d}-{self.digest}.json"

    @classmethod
    def from_bytes(cls, data: bytes) -> "Manifest":
        value = strict_json(data)
        try:
            if not isinstance(value, dict):
                raise TypeError("Objet JSON attendu")
            if value.get("format_version") == 1 and "generation_id" in value:
                raise TypeError("Champ generation_id inconnu au format 1")
            if value.get("format_version") == 1 and "categories" in value:
                raise TypeError("Champ categories inconnu au format 1")
            if value.get("format_version") == 1 and "changes" in value:
                raise TypeError("Champ changes inconnu au format 1")
            if not isinstance(value["files"], list) or not isinstance(value["roots"], list):
                raise TypeError("files et roots doivent être des tableaux JSON")
            value["files"] = tuple(Entry(**entry) for entry in value["files"])
            value["roots"] = tuple(value["roots"])
            if "categories" in value:
                if not isinstance(value["categories"], list):
                    raise TypeError("categories doit être un tableau JSON")
                value["categories"] = tuple(value["categories"])
            if "changes" in value:
                if not isinstance(value["changes"], list):
                    raise TypeError("changes doit être un tableau JSON")
                value["changes"] = tuple(Change(**change) for change in value["changes"])
            result = cls(**value)
            result.validate()
            return result
        except (TypeError, KeyError) as exc:
            raise ColdVaultError(f"Structure de manifeste invalide : {exc}") from exc
