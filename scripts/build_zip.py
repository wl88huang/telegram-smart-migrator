import hashlib
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
NAME = "Telegram-Travel-Migrator-V1.1.1"
FILES = (
    "LICENSE",
    ".gitignore", "README.md", "requirements.txt", "requirements-ocr.txt", "install.bat",
    "start.bat", "update.bat", "install-ocr.bat", "acceptance.bat", "build-zip.bat",
    "scripts/build_zip.py", "docs/API-RESEARCH.zh-TW.md", "docs/ACCEPTANCE.zh-TW.md",
    "docs/TEST-REPORT.zh-TW.md",
    "travel_migrator/__init__.py", "travel_migrator/__main__.py", "travel_migrator/classify.py",
    "travel_migrator/engine.py", "travel_migrator/extract.py", "travel_migrator/gui.py",
    "travel_migrator/model.py", "travel_migrator/report.py", "travel_migrator/store.py",
    "travel_migrator/telegram.py", "tests/test_adapter.py", "tests/test_engine.py", "tests/test_local_data.py",
    "README.en.md", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md", "requirements-semantic.txt",
    ".github/ISSUE_TEMPLATE/bug-report.md", ".github/ISSUE_TEMPLATE/feature-request.md", ".github/workflows/checks.yml",
    "docs/BUGS-AND-UX.zh-TW.md", "docs/SECURITY-REVIEW.zh-TW.md", "docs/THIRD-PARTY.md",
    "docs/UPGRADE.zh-TW.md", "docs/screenshots/synthetic-review.png", "scripts/synthetic_screenshot.py",
    "tests/test_v11.py", "tests/test_login.py", "tests/classification_cases.json",
    "travel_migrator/backup.py", "travel_migrator/geography.py", "travel_migrator/login.py",
    "travel_migrator/semantic.py", "travel_migrator/storage.py",
    "travel_migrator/reclassify.py", "travel_migrator/reclass_dialog.py", "tests/test_reclassify.py",
    "tests/test_reclass_gui.py", "docs/UPGRADE-1.1.1.zh-TW.md",
)


def main():
    output = Path(sys.argv[1]) if len(sys.argv) == 2 else ROOT / "dist" / f"{NAME}-Windows.zip"
    output.parent.mkdir(parents=True, exist_ok=True)
    files = [ROOT / name for name in FILES]
    for path in files:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing or unexpected input: {path.name}")
    with ZipFile(output, "w") as archive:
        for path in files:
            member = ZipInfo(f"{NAME}/{path.relative_to(ROOT).as_posix()}")
            member.compress_type = ZIP_DEFLATED
            member.external_attr = 0o100644 << 16
            data = path.read_bytes()
            if path.suffix == ".bat":
                data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            archive.writestr(member, data)
    with output.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    output.with_suffix(".zip.sha256").write_text(f"{digest}  {output.name}\n", encoding="ascii")
    print(f"{output}\nSHA-256 {digest}")


if __name__ == "__main__":
    main()
