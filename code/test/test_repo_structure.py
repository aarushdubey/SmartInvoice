"""Repo-structure guard: fails if organiser material is edited or the required layout is broken.

The organisers' files (submission.yaml, docs/ material, self-check) must stay exactly as delivered, and the
template layout must hold: source in code/src, tests in code/test, deck in docs/, artifacts in artifacts/.
Hashes ignore line endings so the guard gives the same answer on Windows and Linux. Files that are not
copied into the Docker image are skipped there (the guard is for developer machines and CI).
"""
import hashlib
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

ORGANISER_FILES = {
    "submission.yaml": "abfb2276fff03b4649bfdd972fe62dda10a7507d0145b3ef220d2abf87a3e199",
    "USE_CASE.md": "4a6d8dbb5ba08820caeb5c1f27475d8ae601473ac105a4af7818df1608143826",
    "docs/README.md": "8bf693ac32a49a7a01b3527d1edda3973d6b20a90db08d0f1001a8a5d2e0b7aa",
    "docs/Data and FAQs/FAQ.md": "452f808fd2688d17b313df83fdcb91b6086062199226108567c36aea01e1184f",
    "docs/Data and FAQs/README.md": "3afcec0b26df0c340a35002c8683edddcb9e5ebab12942473fd4771149f3fea5",
    "docs/Data and FAQs/data.zip": "99ba85ac1909d864a19819ac3ca767658e4aa49f5463296ad7a6a8513dae6166",
    "docs/Data and FAQs/outcome.xlsx": "7a2c74a7e998380c56ec19eeebbfce74e210b7da183d21bd656f6176cd7ce94b",
    "docs/Data and FAQs/payment-request-template.json": "4ef1745ed9e4658c75980a409c66b74ee9bb40040cec2a2ed2870b4c16080e3b",
    "docs/Use case/UC05_SmartInvoice_Problem_Statement.pdf": "017c8fde069acdb73b53f18544fd43f1899c70a2c94e9a1e8f3ea4c59f6925bb",
    "docs/Presentation template/CodeItOn_LT_Demo_UC_Team_2026.pptx": "ea7f662f91785e1f2d6785de4390549927331ddb96d7efb5f4eb24f0ce74734f",
    ".github/scripts/self-check.sh": "026b03a73bb6e2e7cd4bde7cc6d52332369b161e3d81ce3127a279baa64d9393",
    ".github/workflows/self-check.yml": "708fa5acfab10d46d289dfab771684f838af2afa7005c5d65e450e8ec823e388",
}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


@pytest.mark.parametrize("rel", sorted(ORGANISER_FILES))
def test_organiser_file_is_unchanged(rel):
    path = ROOT / rel
    if not path.exists():
        pytest.skip(f"{rel} not present here (e.g. inside the Docker image)")
    assert _sha(path) == ORGANISER_FILES[rel], f"{rel} was modified: organiser material must stay as delivered"


def test_source_and_tests_live_where_the_template_says():
    if not (ROOT / ".github").exists():
        pytest.skip("layout check runs on a full checkout")
    assert (ROOT / "code" / "src").is_dir() and (ROOT / "code" / "test").is_dir()
    stray = [p.name for p in (ROOT / "code").iterdir() if p.is_file() and p.suffix == ".py"]
    assert not stray, f"source files belong in code/src, found in code/: {stray}"


def test_no_placeholder_readmes_left_in_code():
    for folder in ("code/src", "code/test"):
        readme = ROOT / folder / "README.md"
        assert not (readme.exists() and "Delete this file" in readme.read_text(errors="ignore")), folder


def test_deck_name_follows_the_organiser_pattern():
    decks = [p.name for p in (ROOT / "docs").glob("*.pptx")] if (ROOT / "docs").exists() else []
    for name in decks:
        assert re.fullmatch(r"CodeItOn_LT_Demo_UC\d{2}_Team\d{2}_2026\.pptx", name), name


def test_env_example_has_no_real_secrets():
    env = ROOT / ".env.example"
    if not env.exists():
        pytest.skip(".env.example not present here")
    for line in env.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            if re.search(r"KEY|TOKEN|SECRET|PASSWORD", key, re.I):
                assert value.strip() in ("", "changeme", "change-me", "dummy", "your-key-here"), key
