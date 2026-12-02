# src/ingestion/career_sites/__init__.py
"""Career-site scraper: config-driven adapters for public ATS job boards.

Adding a COMPANY on an existing ATS = one entry in config/career_sites.yaml.
Adding a NEW ATS = one adapter file (subclass CareerSiteAdapter) + one
line in ADAPTERS below.
"""
from src.ingestion.career_sites.base import CareerSiteAdapter, CompanyConfig
from src.ingestion.career_sites.config import (
    CareerSitesConfig,
    load_career_sites_config,
)
from src.ingestion.career_sites.eightfold import EightfoldAdapter
from src.ingestion.career_sites.workday import WorkdayAdapter

ADAPTERS: dict[str, type[CareerSiteAdapter]] = {
    WorkdayAdapter.ats_name: WorkdayAdapter,
    EightfoldAdapter.ats_name: EightfoldAdapter,
}


def get_adapter(company: CompanyConfig) -> CareerSiteAdapter:
    """Instantiate the adapter for a company. Raises ValueError (naming
    the company and its ATS) when no adapter is registered — this is how
    a misconfigured or not-yet-built ATS surfaces instead of silently
    skipping the company."""
    adapter_cls = ADAPTERS.get((company.ats or "").lower())
    if adapter_cls is None:
        raise ValueError(
            f"No adapter registered for ATS '{company.ats}' "
            f"(company '{company.name}'). Add one under "
            f"src/ingestion/career_sites/ and register it in ADAPTERS, "
            f"or set enabled: false for this company."
        )
    return adapter_cls(company)


__all__ = [
    "ADAPTERS",
    "CareerSiteAdapter",
    "CareerSitesConfig",
    "CompanyConfig",
    "EightfoldAdapter",
    "WorkdayAdapter",
    "get_adapter",
    "load_career_sites_config",
]
