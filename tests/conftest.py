from pathlib import Path

import pytest

from emmylua_render.raw_models import Index
from emmylua_render.type_parser import TypeParser

# emmylua_doc_cli versions we have dumps of the demo project (tests/files/api) for
API_VERSIONS = ("0.17.0", "0.25.1")


@pytest.fixture
def files() -> Path:
    files_dir = Path(__file__).parent / "files"
    return files_dir.resolve()


@pytest.fixture(params=API_VERSIONS)
def api_dump(request, files: Path) -> Path:
    """Dump of the demo project by each supported emmylua_doc_cli version."""
    return files / "api" / f"doc-{request.param}.json"


@pytest.fixture
def api_index(api_dump: Path) -> Index:
    return Index.model_validate_json(api_dump.read_text())


@pytest.fixture
def api_parser(api_index: Index) -> TypeParser:
    return TypeParser(api_index)
