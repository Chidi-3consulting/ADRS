"""The repository holds SafeData's source, not scratch output, one-off scripts or another product's plans."""
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

GONE = (
    "graphify-out",                          # generated code-graph cache
    ".freebuff",
    "docs/design",                           # Africa Stablecoin Intelligence plans
    "SafeData_v2_MASTER_PACKAGE",            # archived under docs/archive/
    "retention_py/migrate_approval.py",      # one-off SQLite change, replaced by Alembic
    "retention_py/generate_safedata_presentation.py",  # deck generator, lives in Documents/
    "retention_py/tests/_write_e2e.py",      # read a file that no longer exists
)


def test_scratch_and_misplaced_files_stay_out():
    present = [rel for rel in GONE if (REPO / rel).exists()]
    assert present == []
