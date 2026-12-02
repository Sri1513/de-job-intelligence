# src/ingestion/career_sites/config.py
"""Load + validate config/career_sites.yaml.

The loader validates structure only (required fields, slug shape, sane
rate limits, no duplicate slugs). Whether an enabled company's ATS has a
registered adapter is checked by the registry at run time
(get_adapter raises a clear error naming the company), so a disabled
company may name an ATS whose adapter does not exist yet — that is how
pending companies (Starbucks/Eightfold, Herc Rentals) are represented.
"""
import logging
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from src.ingestion.career_sites.base import CompanyConfig

logger = logging.getLogger("de-job-intelligence.career_sites.config")

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[3] / "config" / "career_sites.yaml"

DEFAULT_TITLE_MATCH = (
    "data engineer",
    "data analyst",
    "data scientist",
    "analytics engineer",
    "data platform",
    "data architect",
    "etl",
    "business intelligence",
    "bi engineer",
    "data engineering",
)


@dataclass
class CareerSitesConfig:
    """The whole career_sites.yaml: companies + title filter."""

    companies: list[CompanyConfig] = field(default_factory=list)
    title_match: tuple[str, ...] = DEFAULT_TITLE_MATCH


def load_career_sites_config(path: str | Path | None = None) -> CareerSitesConfig:
    """Load the YAML config. Validates structure (required fields, slug
    shape, sane rate limits, no duplicate slugs)."""
    config_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not config_path.is_file():
        raise FileNotFoundError(f"Career-site config not found: {config_path}")
    with open(config_path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    companies = data.get("companies")
    if not isinstance(companies, list) or not companies:
        raise ValueError(f"{config_path} must contain a non-empty 'companies' list")

    title_match = data.get("title_match") or list(DEFAULT_TITLE_MATCH)
    if not isinstance(title_match, list) or not all(
        isinstance(t, str) and t.strip() for t in title_match
    ):
        raise ValueError(f"{config_path} 'title_match' must be a non-empty list of strings")

    seen_slugs: set[str] = set()
    parsed: list[CompanyConfig] = []
    for i, entry in enumerate(companies):
        if not isinstance(entry, dict):
            raise ValueError(f"companies[{i}] must be a mapping, got {type(entry).__name__}")
        name = str(entry.get("name") or "").strip()
        slug = str(entry.get("slug") or "").strip()
        ats = str(entry.get("ats") or "").strip().lower()
        if not name:
            raise ValueError(f"companies[{i}] is missing 'name'")
        if not slug:
            raise ValueError(f"companies[{i}] ({name}) is missing 'slug'")
        if slug in seen_slugs:
            raise ValueError(f"Duplicate company slug '{slug}' in {config_path}")
        seen_slugs.add(slug)
        if not ats:
            raise ValueError(f"companies[{i}] ({name}) is missing 'ats'")
        search_text = str(entry.get("search_text") or "Data Engineer").strip()
        if not search_text:
            raise ValueError(f"companies[{i}] ({name}) has an empty 'search_text'")
        try:
            rate_limit = float(entry.get("rate_limit_seconds", 5))
        except (TypeError, ValueError):
            raise ValueError(
                f"companies[{i}] ({name}) has a non-numeric 'rate_limit_seconds'"
            ) from None
        if rate_limit < 0:
            raise ValueError(
                f"companies[{i}] ({name}) has a negative 'rate_limit_seconds'"
            )
        params = entry.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError(f"companies[{i}] ({name}) 'params' must be a mapping")
        parsed.append(
            CompanyConfig(
                name=name,
                slug=slug,
                ats=ats,
                enabled=bool(entry.get("enabled", True)),
                search_text=search_text,
                rate_limit_seconds=rate_limit,
                params=params,
                comment=str(entry.get("comment") or ""),
            )
        )
    logger.info("Loaded %d career-site companies from %s", len(parsed), config_path)
    return CareerSitesConfig(
        companies=parsed,
        title_match=tuple(t.lower() for t in title_match),
    )
