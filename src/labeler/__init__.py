import os
from pathlib import Path

REPO_ROOT = Path(os.environ.get("LABELER_HOME", Path(__file__).resolve().parents[2]))
DATA_DIR = REPO_ROOT / "data"
ARTIFACTS_DIR = REPO_ROOT / "artifacts"
POLICIES_DIR = REPO_ROOT / "policies"
EVALUATION_DIR = REPO_ROOT / "evaluation"
