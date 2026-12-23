"""Real Odoo servers started by odoo_matrix.sh, one parameter per version.

Tests are skipped unless $ODOO_MATRIX_STATE is the directory with the <version>.json files.
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from odoo_mcp_server.odoo.client import OdooClient

SUPPORTED = range(16, 21)

ADMIN = "admin"
BOB = "bob@example.com"
ALICE = "alice@example.com"
CAROL = "carol@example.com"
SERVICE = "svc-mcp@example.com"


@dataclass(frozen=True)
class MatrixOdoo:
    version: int
    url: str
    db: str
    users: dict[str, dict[str, Any]]
    employees: dict[str, int]

    def key(self, login: str) -> str:
        return self.users[login]["api_key"]

    def client(self, login: str = ADMIN, **options: Any) -> OdooClient:
        return OdooClient(self.url, db=self.db, username=login, api_key=self.key(login), **options)


def _versions() -> list[int]:
    state = os.environ.get("ODOO_MATRIX_STATE")
    if not state:
        return []
    return [version for version in SUPPORTED if (Path(state) / f"{version}.json").is_file()]


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "odoo" not in metafunc.fixturenames:
        return
    versions = _versions()
    if versions:
        params = [pytest.param(version, id=f"odoo{version}") for version in versions]
    else:
        params = [pytest.param(0, marks=pytest.mark.skip(reason="ODOO_MATRIX_STATE is not set"))]
    metafunc.parametrize("odoo", params, indirect=True, scope="session")


@pytest.fixture(scope="session")
def odoo(request: pytest.FixtureRequest) -> MatrixOdoo:
    version = request.param
    state = json.loads((Path(os.environ["ODOO_MATRIX_STATE"]) / f"{version}.json").read_text())
    return MatrixOdoo(
        version=version,
        url=f"http://127.0.0.1:80{version}",
        db=f"odoo{version}",
        users=state["users"],
        employees=state["employees"],
    )
