# tests/test_wave3_infra_hardening.py
"""Regression tests pinning Wave 3 supply-chain & infrastructure hardening.

Verifies:
- Item 13: python-jobspy pinned to an immutable 40-char commit SHA, valid
  requirements.txt constraints file, and -c requirements.txt used in both
  Dockerfile and GitHub Actions CI (including dev install).
- Item 14: Dockerfile sets PLAYWRIGHT_BROWSERS_PATH=/ms-playwright before
  playwright install, creates non-root appuser (UID/GID 1001), chowns /app
  and /ms-playwright, and switches to USER appuser.
- Item 15: docker-compose.yml never binds bare 0.0.0.0 ports for postgres,
  mcp-server, or dashboard (loopback-only for MCP/dashboard behind cloudflared,
  loopback + Tailscale for postgres).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_pyproject_pins_jobspy_to_immutable_commit_sha():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "refs/heads/main" not in text
    assert re.search(
        r"python-jobspy\s*@\s*https://github\.com/speedyapply/JobSpy/archive/[0-9a-f]{40}\.tar\.gz",
        text,
    )


def test_requirements_constraints_file_is_valid_and_pinned():
    req_path = ROOT / "requirements.txt"
    assert req_path.exists()
    lines = [
        line.strip()
        for line in req_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert len(lines) >= 30
    for line in lines:
        assert " @ " not in line, f"pip -c constraints cannot contain URLs: {line}"
        assert "==" in line, f"unpinned requirement in requirements.txt: {line}"
        assert not line.startswith("-"), f"flags disallowed in constraints file: {line}"
    names = {line.split("==", 1)[0].lower() for line in lines}
    for required in ("starlette", "uvicorn", "pydantic", "psycopg", "fastmcp", "mcp", "ragas", "torch"):
        assert required in names, f"{required} missing from requirements.txt"


def test_dockerfile_runs_non_root_and_uses_constraints():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    pw_env_idx = dockerfile.index("PLAYWRIGHT_BROWSERS_PATH=/ms-playwright")
    pw_install_idx = dockerfile.index("playwright install chromium")
    assert pw_env_idx < pw_install_idx
    assert "-c requirements.txt" in dockerfile
    assert "torch==2.15.0+cpu" in dockerfile
    assert "ARG APP_UID=1001" in dockerfile
    assert "chown -R ${APP_UID}:${APP_GID} /app /ms-playwright" in dockerfile
    assert "\nUSER appuser\n" in dockerfile


def test_docker_compose_has_no_wildcard_port_bindings():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    for svc_name in ("mcp-server", "dashboard"):
        ports = services[svc_name]["ports"]
        assert ports, f"{svc_name} must define loopback ports"
        for mapping in ports:
            assert str(mapping).startswith("127.0.0.1:"), f"{svc_name} exposes non-loopback port: {mapping}"

    pg_ports = [str(p) for p in services["postgres"]["ports"]]
    assert "5432:5432" not in pg_ports
    assert any(p.startswith("127.0.0.1:5432:") for p in pg_ports)
    assert any("100.118.69.90" in p and p.endswith(":5432:5432") for p in pg_ports)


def test_ci_workflow_enforces_constraints_on_app_and_dev_installs():
    ci_text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "torch==2.15.0+cpu --index-url https://download.pytorch.org/whl/cpu" in ci_text
    assert "-c requirements.txt --extra-index-url https://download.pytorch.org/whl/cpu ." in ci_text
    assert '-c requirements.txt --extra-index-url https://download.pytorch.org/whl/cpu -e ".[dev]"' in ci_text
