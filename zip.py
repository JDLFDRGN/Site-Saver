from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

# Project folder (the directory containing this script)
PROJECT_DIR = Path(__file__).resolve().parent

# ZIP will be created one level above the project folder
ZIP_PATH = PROJECT_DIR.parent / f"{PROJECT_DIR.name}.zip"

EXCLUDED_DIRS = {
    ".venv",
    "venv",
    "__pycache__",
    ".git",
    ".pytest_cache",
    ".mypy_cache",
    "saved",
}

EXCLUDED_SUFFIXES = {".pyc", ".pyo"}


def create_zip():
    project_root_name = PROJECT_DIR.name

    with ZipFile(ZIP_PATH, "w", ZIP_DEFLATED) as zip_file:
        for path in PROJECT_DIR.rglob("*"):
            if not path.is_file():
                continue

            relative_path = path.relative_to(PROJECT_DIR)

            # Skip files inside excluded directories
            if any(part in EXCLUDED_DIRS for part in relative_path.parts):
                continue

            # Skip compiled Python files
            if path.suffix in EXCLUDED_SUFFIXES:
                continue

            # Skip the output archive if it happens to be inside the project
            if path.resolve() == ZIP_PATH.resolve():
                continue

            archive_name = Path(project_root_name) / relative_path
            zip_file.write(path, archive_name)

    print(f"ZIP created successfully: {ZIP_PATH}")


if __name__ == "__main__":
    create_zip()
