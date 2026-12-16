"""Setuptools entrypoint supporting PEP 621 (`pyproject.toml`) and legacy setuptools (<61) fallback."""

from __future__ import annotations

from pathlib import Path
import sys

import setuptools

ROOT = Path(__file__).resolve().parent


def _setuptools_major() -> int:
    head = str(getattr(setuptools, "__version__", "0")).split(".", 1)[0]
    digits = "".join(ch for ch in head if ch.isdigit())
    return int(digits) if digits else 0


if _setuptools_major() >= 61:
    setuptools.setup()
else:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from omnicli.cli import _load_toml

    meta = _load_toml((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj = meta.get("project") or {}
    scripts = proj.get("scripts") or {}
    console_scripts = [f"{name} = {target}" for name, target in scripts.items()]
    pkg_data = ((meta.get("tool") or {}).get("setuptools") or {}).get("package-data") or {}
    readme_name = proj.get("readme") or "README.md"
    readme_path = ROOT / str(readme_name)
    authors = proj.get("authors") or []
    author_name = authors[0].get("name", "") if authors and isinstance(authors[0], dict) else ""
    lic_raw = proj.get("license")
    license_text = lic_raw.get("text", "MIT") if isinstance(lic_raw, dict) else str(lic_raw or "MIT")
    urls = proj.get("urls") or {}

    setuptools.setup(
        name=proj.get("name", "omnicli"),
        version=proj.get("version", "2.0.0"),
        description=proj.get("description", ""),
        long_description=readme_path.read_text(encoding="utf-8") if readme_path.is_file() else "",
        long_description_content_type="text/markdown",
        author=author_name,
        license=license_text,
        url=urls.get("Homepage", "https://github.com/Kartik-99999/mniCLI"),
        project_urls=urls,
        python_requires=proj.get("requires-python", ">=3.9"),
        classifiers=proj.get("classifiers") or [],
        packages=setuptools.find_packages(include=["omnicli*"]),
        package_data=pkg_data,
        include_package_data=True,
        entry_points={"console_scripts": console_scripts},
    )
