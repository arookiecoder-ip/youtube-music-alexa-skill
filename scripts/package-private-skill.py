#!/usr/bin/env python3
"""Generate or verify the standalone Alexa distribution from the private skill tree."""

import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
DISTRIBUTION = ROOT / "alexa-private-skill"
LAMBDA_FILES = (
    ".env.example",
    "README.md",
    "data.py",
    "lambda_function.py",
    "mediaUtils/__init__.py",
    "mediaUtils/player.py",
    "models/__init__.py",
    "models/player_models.py",
    "requirements.lock",
    "requirements.txt",
    "skill_security.py",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify without writing files")
    args = parser.parse_args()

    sources = [Path("lambda") / name for name in LAMBDA_FILES]
    sources.append(Path("skill-package-multiuser/skill.json"))
    for locale in ("en-IN", "en-US", "en-GB", "en-CA", "en-AU"):
        path = Path("skill-package-multiuser/interactionModels/custom") / (locale + ".json")
        model = json.loads((DISTRIBUTION / path).read_text())["interactionModel"]["languageModel"]
        if model["invocationName"] != "music box":
            parser.error(f"Unexpected private invocation for {locale}")
        sources.append(path)
    # Hosted Lambda uses bootstrap/relay files that do not belong to this deployment.
    # Never recursively collect a developer's private configuration or credentials.
    entries = {path.as_posix(): (DISTRIBUTION / path).read_bytes() for path in sources}
    different = []
    entries["README.md"] = (DISTRIBUTION / "README.md").read_bytes()
    for doc in sorted((DISTRIBUTION / "docs/multi-user").glob("*.md")):
        entries[doc.relative_to(DISTRIBUTION).as_posix()] = doc.read_bytes()

    archive = DISTRIBUTION / "musicbox-private-skill.zip"
    if args.check:
        with ZipFile(archive) as package:
            names = [info.filename for info in package.infolist() if not info.is_dir()]
            if sorted(names) != sorted(entries):
                different.append("ZIP inventory")
            for name in entries.keys() & set(names):
                if package.read(name) != entries[name]:
                    different.append(f"ZIP: {name}")
        if different:
            parser.exit(1, "Private skill package differs: " + ", ".join(sorted(different)) + "\n")
        print(f"Private skill package verified ({len(entries)} files)")
        return

    temporary = archive.with_suffix(".zip.tmp")
    with ZipFile(temporary, "w") as package:
        for name, data in sorted(entries.items()):
            info = ZipInfo(name)
            info.external_attr = 0o100644 << 16
            package.writestr(info, data, compress_type=ZIP_DEFLATED)
    temporary.replace(archive)


if __name__ == "__main__":
    main()
