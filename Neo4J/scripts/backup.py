"""Export, verify, then copy source, exports and raw to a dated folder in BACKUP_DIR."""

import shutil
from datetime import datetime
from pathlib import Path

import export
from common import EXPORTS, RAW, REPO, SOURCE, GraphError, cli, settings


def backup_root(configured: Path | None, repo: Path = REPO) -> Path:
    if configured is None:
        raise GraphError("BACKUP_DIR is not set in master.env or .env")
    root = configured.expanduser().resolve()
    if root == repo or repo in root.parents:
        raise GraphError("BACKUP_DIR must be outside this repository")
    return root


def main() -> int:
    root = backup_root(settings().backup_dir)
    export.main()  # also refuses to go on if Neo4j differs from the source
    target = root / datetime.now().strftime("graph-%Y%m%d-%H%M%S")  # noqa: DTZ005 - local folder name
    for folder in (SOURCE, EXPORTS, *([RAW] if RAW.exists() else [])):
        shutil.copytree(folder, target / folder.name)
        for original in (p for p in folder.rglob("*") if p.is_file()):
            copy = target / folder.name / original.relative_to(folder)
            if copy.read_bytes() != original.read_bytes():
                raise GraphError(f"the copy of {original.name} is not identical")
    print(f"Backed up to {target}")
    return 0


if __name__ == "__main__":
    cli(main)
