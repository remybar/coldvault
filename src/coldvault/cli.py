"""Interface française. La copie reste un plan tant que --execute est absent."""

import argparse
import json
import signal
import sys
import time
from dataclasses import asdict
from pathlib import Path

from . import archive, mutations
from .control import Control, Progress
from .engine import (
    copy_archive,
    create_manifest,
    ensure_export_outside_sources,
    export_new,
    initialize_media,
    load_manifest,
    plan_copy,
    record_report,
    source_comparison,
    update_summary,
    verify,
)
from .errors import Cancelled, ColdVaultError


def sources_from(values: list[str]) -> dict[str, Path]:
    result = {}
    for item in values:
        alias, separator, path = item.partition("=")
        if not separator or not path or alias in result:
            raise ColdVaultError("Utiliser --source ALIAS=CHEMIN, avec des alias uniques")
        result[alias] = Path(path)
    return result


def parser() -> argparse.ArgumentParser:
    app = argparse.ArgumentParser(description="ColdVault — archives froides vérifiables")
    sub = app.add_subparsers(dest="command", required=True)
    for verb, help_text in (
        ("create", "Préparer une première génération"),
        ("update", "Préparer une génération additive"),
    ):
        cmd = sub.add_parser(verb, help=help_text)
        cmd.add_argument("--source", action="append", required=True, metavar="ALIAS=CHEMIN")
        cmd.add_argument("--output", required=True, help="Nouveau fichier manifeste")
        if verb == "create":
            cmd.add_argument("--name", required=True)
        else:
            cmd.add_argument("--manifest", required=True, help="Dernière génération contrôlée")
    init = sub.add_parser("media-init", help="Associer explicitement un dossier vide à un support")
    init.add_argument("--manifest", required=True)
    init.add_argument("--destination", required=True)
    init.add_argument("--label", required=True)
    copy = sub.add_parser("copy", help="Afficher un plan, ou copier avec --execute")
    copy.add_argument("--manifest", required=True)
    copy.add_argument("--source", action="append", default=[], metavar="ALIAS=CHEMIN")
    copy.add_argument("--destination", required=True)
    copy.add_argument("--media-id", required=True)
    copy.add_argument("--execute", action="store_true")
    copy.add_argument("--resume", action="store_true")
    check = sub.add_parser("verify", help="Relire tous les fichiers, sans les sources")
    check.add_argument("--manifest", required=True)
    check.add_argument("--destination", required=True)
    check.add_argument("--media-id")
    check.add_argument("--report", required=True, help="Nouveau rapport JSON indépendant")
    check.add_argument(
        "--after-reconnection",
        action="store_true",
        help="Déclaration utilisateur : disque éjecté puis rebranché",
    )
    check.add_argument(
        "--record-on-media",
        action="store_true",
        help="Enregistrer aussi le contrôle sur le support identifié",
    )
    init_archive = sub.add_parser("archive-init", help="Initialiser une archive progressive vide")
    init_archive.add_argument("--destination", required=True)
    init_archive.add_argument(
        "--name", help="Nom interne facultatif ; nom de destination par défaut"
    )
    init_archive.add_argument("--label", help="Nom du support facultatif")
    init_archive.add_argument("--category", action="append", help="Une option par catégorie")
    categories = sub.add_parser("archive-categories", help="Ajouter des catégories à une archive")
    categories.add_argument("--destination", required=True)
    categories.add_argument("--media-id", required=True)
    categories.add_argument(
        "--category",
        action="append",
        required=True,
        help="Liste complète, catégories existantes comprises",
    )
    recover_init = sub.add_parser(
        "archive-init-resume", help="Reprendre une initialisation interrompue"
    )
    recover_init.add_argument("--destination", required=True)
    recover_init.add_argument("--media-id", required=True)
    add = sub.add_parser("archive-import", help="Analyser un ajout ; copier avec --execute")
    add.add_argument("--destination", required=True)
    add.add_argument("--media-id", required=True)
    selection = add.add_mutually_exclusive_group(required=True)
    selection.add_argument("--source", help="Importer le contenu d'un dossier")
    selection.add_argument(
        "--item", action="append", help="Fichier ou dossier à conserver par son nom"
    )
    add.add_argument("--target", required=True, help="Archives/Catégorie/sous-dossier")
    add.add_argument("--execute", action="store_true")
    resume = sub.add_parser("archive-resume", help="Reprendre un import interrompu")
    resume.add_argument("--destination", required=True)
    resume.add_argument("--media-id", required=True)
    resume.add_argument("--source", help="Dossier de remplacement pour un ancien import simple")
    full = sub.add_parser(
        "archive-verify", help="Vérifier et enregistrer un rapport sur le support"
    )
    full.add_argument("--destination", required=True)
    full.add_argument("--media-id", required=True)
    full.add_argument("--manifest", help="Référence indépendante facultative")
    full.add_argument("--report", help="Export indépendant facultatif")
    full.add_argument("--after-reconnection", action="store_true")
    replica = sub.add_parser("archive-replicate", help="Créer ou actualiser une seconde copie")
    replica.add_argument("--source", required=True)
    replica.add_argument("--source-media-id", required=True)
    replica.add_argument("--destination", required=True)
    replica.add_argument("--media-id", help="Obligatoire pour une destination déjà associée")
    replica.add_argument("--label", default="FAMILLE_B")
    replica.add_argument("--execute", action="store_true")
    replica.add_argument("--resume", action="store_true")
    export = sub.add_parser("archive-export", help="Exporter référence, historique et rapports")
    export.add_argument("--destination", required=True, help="Racine de l'archive")
    export.add_argument("--media-id", required=True)
    export.add_argument("--output", required=True, help="Dossier indépendant existant")
    return app


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    last_update = 0.0

    def progress(event: Progress) -> None:
        nonlocal last_update
        now = time.monotonic()
        if now - last_update < 0.25:
            return
        last_update = now
        eta = f"{event.remaining_seconds:.0f}s" if event.remaining_seconds is not None else "?"
        # JSON sur stderr : noms de fichiers échappés, aucun contenu de fichier journalisé.
        print(json.dumps({**asdict(event), "eta": eta}, ensure_ascii=True), file=sys.stderr)

    control = Control(progress)
    previous_handler = signal.signal(signal.SIGINT, lambda *_: control.cancel())
    try:
        if args.command == "archive-init":
            name = args.name or Path(args.destination).resolve().name
            manifest, media = archive.initialize_archive(
                args.destination,
                name,
                args.label or name,
                categories=tuple(args.category) if args.category else archive.CATEGORIES,
            )
            print(json.dumps({**media, "manifest_sha256": manifest.digest}, indent=2))
        elif args.command == "archive-export":
            count = archive.export_archive(args.destination, args.media_id, args.output)
            print(json.dumps({"exported_files": count}))
        elif args.command == "archive-init-resume":
            manifest = archive.resume_initialization(args.destination, args.media_id)
            print(json.dumps({"generation": manifest.generation, "sha256": manifest.digest}))
        elif args.command == "archive-categories":
            manifest = archive.configure_categories(
                args.destination, args.media_id, tuple(args.category)
            )
            print(
                json.dumps(
                    {"categories": manifest.archive_categories, "generation": manifest.generation}
                )
            )
        elif args.command == "archive-import":
            plan = (
                archive.plan_selection(
                    args.destination, args.media_id, args.item, args.target, control=control
                )
                if args.item
                else (
                    archive.plan_import(
                        args.destination, args.media_id, args.source, args.target, control=control
                    )
                )
            )
            print(
                json.dumps(
                    {
                        "new": plan.new,
                        "identical": plan.identical,
                        "conflicts": plan.conflicts,
                        "copy_bytes": plan.copy_bytes,
                        "free_bytes": plan.free_bytes,
                    },
                    indent=2,
                ),
                flush=True,
            )
            if args.execute:
                manifest = archive.import_files(
                    args.destination, args.media_id, plan, control=control
                )
                print(
                    json.dumps(
                        {
                            "generation": manifest.generation,
                            "manifest_sha256": manifest.digest,
                            "status": "imports_verified_only",
                        }
                    )
                )
        elif args.command == "archive-resume":
            from .io import Tree

            with Tree(args.destination) as tree:
                pending = archive.pending_operations(tree)
            if pending and pending[0].get("kind") == "edit":
                manifest = mutations.execute(
                    args.destination, args.media_id, resume=True, control=control
                )
            else:
                manifest = archive.import_files(
                    args.destination,
                    args.media_id,
                    resume_source=args.source,
                    resume=True,
                    control=control,
                )
            print(json.dumps({"generation": manifest.generation, "sha256": manifest.digest}))
        elif args.command == "archive-verify":
            report = archive.verify_archive(
                args.destination,
                args.media_id,
                reference=load_manifest(args.manifest) if args.manifest else None,
                reconnected=args.after_reconnection,
                control=control,
            )
            if args.report:
                target = Path(args.report).absolute()
                if target.parent.resolve().is_relative_to(Path(args.destination).resolve()):
                    raise ColdVaultError("Choisir un export en dehors du support")
                export_new(target, report.to_bytes())
            print(report.to_bytes().decode(), end="")
            if any(r.status == "not_verified" for r in report.results):
                return 130
            return 0 if report.ok else 1
        elif args.command == "archive-replicate":
            plan = archive.plan_replication(
                args.source, args.source_media_id, args.destination, args.media_id, control=control
            )
            print(json.dumps(plan, indent=2), flush=True)
            if args.execute:
                if not plan["space_ok"] or plan["unexpected_files"]:
                    raise ColdVaultError("Plan bloqué : espace insuffisant ou fichiers inattendus")
                manifest, media, report = archive.replicate_archive(
                    args.source,
                    args.source_media_id,
                    args.destination,
                    args.media_id,
                    label=args.label,
                    resume=args.resume,
                    control=control,
                    expected_destination_root_id=plan["destination_root_id"],
                    expected_manifest_sha256=plan["manifest_sha256"],
                )
                print(
                    json.dumps({"generation": manifest.generation, "media": media, "ok": report.ok})
                )
        elif args.command in {"create", "update"}:
            sources = sources_from(args.source)
            ensure_export_outside_sources(args.output, sources)
            previous = load_manifest(args.manifest) if args.command == "update" else None
            manifest = create_manifest(
                sources,
                previous.name if previous else args.name,
                previous=previous,
                control=control,
            )
            export_new(args.output, manifest.to_bytes())
            summary = {
                "manifest": str(args.output),
                "sha256": manifest.digest,
                "total_files": manifest.total_files,
                "total_bytes": manifest.total_bytes,
                "status": "prepared_not_copied",
            }
            if previous:
                summary.update(update_summary(previous, manifest))
                summary.update(source_comparison(manifest, sources))
            print(json.dumps(summary, ensure_ascii=True, indent=2))
        elif args.command == "media-init":
            manifest = load_manifest(args.manifest)
            print(json.dumps(initialize_media(args.destination, manifest, args.label), indent=2))
        elif args.command == "copy":
            manifest = load_manifest(args.manifest)
            sources = sources_from(args.source)
            plan = plan_copy(manifest, sources, args.destination, args.media_id, control=control)
            print(json.dumps(plan, ensure_ascii=True, indent=2), flush=True)
            if args.execute:
                report = copy_archive(
                    manifest,
                    sources,
                    args.destination,
                    args.media_id,
                    resume=args.resume,
                    control=control,
                )
                print(
                    json.dumps(
                        {
                            "report_id": report.report_id,
                            "ok": report.ok,
                            "status": "verified_immediate_reconnection_pending",
                        },
                        indent=2,
                    )
                )
        elif args.command == "verify":
            if args.record_on_media and not args.media_id:
                raise ColdVaultError("--record-on-media exige --media-id")
            manifest = load_manifest(args.manifest)
            report = verify(
                manifest,
                args.destination,
                control=control,
                expected_media_id=args.media_id,
                context="after_reconnection" if args.after_reconnection else "standalone",
                user_declared_reconnected=args.after_reconnection,
            )
            export_new(args.report, report.to_bytes())
            if args.record_on_media:
                record_report(manifest, args.destination, args.media_id, report)
            print(report.to_bytes().decode("utf-8"), end="")
            if any(r.status == "not_verified" for r in report.results):
                return 130
            return 0 if report.ok else 1
        return 0
    except Cancelled as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 130
    except (ColdVaultError, OSError, ValueError) as exc:
        print(
            json.dumps(
                {"ok": False, "error_type": type(exc).__name__, "error": str(exc)},
                ensure_ascii=True,
            ),
            file=sys.stderr,
        )
        return 2
    finally:
        signal.signal(signal.SIGINT, previous_handler)


if __name__ == "__main__":
    raise SystemExit(main())
