import json
import subprocess
import sys
from pathlib import Path

from coldvault.cli import main
from coldvault.engine import copy_archive, export_new


def test_cli_full_lifecycle(tmp_path, capsys):
    source = tmp_path / "source"
    source.mkdir()
    (source / "é.txt").write_bytes(b"hello")
    manifest = tmp_path / "g1.json"
    assert (
        main(
            [
                "create",
                "--name",
                "Famille",
                "--source",
                f"Documents={source}",
                "--output",
                str(manifest),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "prepared_not_copied"
    target = tmp_path / "HDD"
    target.mkdir()
    assert (
        main(
            [
                "media-init",
                "--manifest",
                str(manifest),
                "--destination",
                str(target),
                "--label",
                "HDD-A",
            ]
        )
        == 0
    )
    media_id = json.loads(capsys.readouterr().out)["media_id"]
    command = [
        "copy",
        "--manifest",
        str(manifest),
        "--source",
        f"Documents={source}",
        "--destination",
        str(target),
        "--media-id",
        media_id,
    ]
    assert main(command) == 0
    assert not (target / "data").exists()
    capsys.readouterr()
    assert main([*command, "--execute"]) == 0
    assert "verified_immediate_reconnection_pending" in capsys.readouterr().out
    report = tmp_path / "report.json"
    assert (
        main(
            [
                "verify",
                "--manifest",
                str(manifest),
                "--destination",
                str(target),
                "--media-id",
                media_id,
                "--after-reconnection",
                "--record-on-media",
                "--report",
                str(report),
            ]
        )
        == 0
    )
    assert json.loads(report.read_bytes())["reconnection_evidence"] == "user_declaration"
    (source / "new").write_bytes(b"new")
    candidate = tmp_path / "g2.json"
    capsys.readouterr()
    assert (
        main(
            [
                "update",
                "--manifest",
                str(manifest),
                "--source",
                f"Documents={source}",
                "--output",
                str(candidate),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["new"] == ["Documents/new"]
    assert main([*command[:2], str(candidate), *command[3:], "--execute"]) == 0


def test_export_inside_source_rejected(tmp_path, capsys):
    assert (
        main(
            [
                "create",
                "--name",
                "X",
                "--source",
                f"Photos={tmp_path}",
                "--output",
                str(tmp_path / "manifest.json"),
            ]
        )
        == 2
    )
    assert not (tmp_path / "manifest.json").exists()


def test_cli_verification_nonzero_when_corrupt(archive, tmp_path, capsys):
    sources, manifest, target, media_id = archive
    copy_archive(manifest, sources, target, media_id)
    manifest_file = tmp_path / "manifest.json"
    export_new(manifest_file, manifest.to_bytes())
    (target / manifest.files[0].path).write_bytes(b"wrong")
    assert (
        main(
            [
                "verify",
                "--manifest",
                str(manifest_file),
                "--destination",
                str(target),
                "--report",
                str(tmp_path / "report.json"),
            ]
        )
        == 1
    )


def test_independent_reader_without_package(archive, tmp_path):
    sources, manifest, target, media_id = archive
    copy_archive(manifest, sources, target, media_id)
    reference = tmp_path / "reference.json"
    reference.write_bytes(manifest.to_bytes())
    script = Path(__file__).resolve().parents[1] / "tools/verify_manifest.py"
    command = [sys.executable, "-I", str(script), str(reference), str(target)]
    good = subprocess.run(command, capture_output=True, text=True, check=False)
    assert good.returncode == 0, good.stderr
    assert good.stdout.count('"verified"') == manifest.total_files
    (target / manifest.files[0].path).write_bytes(b"wrong")
    bad = subprocess.run(command, capture_output=True, text=True, check=False)
    assert bad.returncode == 1


def test_progressive_cli_and_independent_reader(tmp_path, capsys):
    a, b, source, output = (tmp_path / name for name in ("A", "B", "source", "exports"))
    for path in (a, b, source, output):
        path.mkdir()
    (source / "file").write_bytes(b"portable")
    assert main(["archive-init", "--destination", str(a), "--name", "Famille", "--label", "A"]) == 0
    media_id = json.loads(capsys.readouterr().out)["media_id"]
    command = [
        "archive-import",
        "--destination",
        str(a),
        "--media-id",
        media_id,
        "--source",
        str(source),
        "--target",
        "Archives/Angelique/Documents",
    ]
    assert main(command) == 0
    assert not (a / "Archives/Angelique/Documents/file").exists()
    capsys.readouterr()
    assert main([*command, "--execute"]) == 0
    capsys.readouterr()
    assert main(["archive-verify", "--destination", str(a), "--media-id", media_id]) == 0
    capsys.readouterr()
    replica = [
        "archive-replicate",
        "--source",
        str(a),
        "--source-media-id",
        media_id,
        "--destination",
        str(b),
    ]
    assert main(replica) == 0
    assert not list(b.iterdir())
    capsys.readouterr()
    assert main([*replica, "--execute"]) == 0
    capsys.readouterr()
    identity_b = json.loads((b / ".coldvault/media.json").read_bytes())["media_id"]
    assert (
        main(
            [
                "archive-verify",
                "--destination",
                str(b),
                "--media-id",
                identity_b,
                "--manifest",
                str(a / "Manifestes/manifeste.json"),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        main(
            [
                "archive-export",
                "--destination",
                str(b),
                "--media-id",
                identity_b,
                "--output",
                str(output),
            ]
        )
        == 0
    )
    capsys.readouterr()
    script = Path(__file__).resolve().parents[1] / "tools/verify_manifest.py"
    result = subprocess.run(
        [sys.executable, "-I", str(script), str(a / "Manifestes/manifeste.json"), str(b)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    (b / "Archives/Angelique/Documents/file").write_bytes(b"broken")
    assert main(["archive-verify", "--destination", str(b), "--media-id", identity_b]) == 1


def test_cli_configurable_categories_and_mixed_selection(tmp_path, capsys):
    disk = tmp_path / "A"
    disk.mkdir()
    assert (
        main(
            [
                "archive-init",
                "--destination",
                str(disk),
                "--category",
                "Famille",
                "--category",
                "Enfants",
            ]
        )
        == 0
    )
    media_id = json.loads(capsys.readouterr().out)["media_id"]
    folder = tmp_path / "Photos"
    folder.mkdir()
    (folder / "photo").write_bytes(b"photo")
    note = tmp_path / "note"
    note.write_bytes(b"note")
    assert (
        main(
            [
                "archive-import",
                "--destination",
                str(disk),
                "--media-id",
                media_id,
                "--item",
                str(folder),
                "--item",
                str(note),
                "--target",
                "Archives/Enfants",
                "--execute",
            ]
        )
        == 0
    )
    assert (disk / "Archives/Enfants/Photos/photo").read_bytes() == b"photo"
    assert (disk / "Archives/Enfants/note").read_bytes() == b"note"
    capsys.readouterr()
    assert (
        main(
            [
                "archive-categories",
                "--destination",
                str(disk),
                "--media-id",
                media_id,
                "--category",
                "Famille",
                "--category",
                "Enfants",
                "--category",
                "Projets",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["categories"] == ["Famille", "Enfants", "Projets"]
