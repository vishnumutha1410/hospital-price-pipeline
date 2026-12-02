"""Settings come from environment variables so no secret is ever written in code."""
import os
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
USER_AGENT = "hospital-price-pipeline/0.1 (portfolio project; github.com/vishnumutha1410)"


@dataclass
class Settings:
    bucket: str
    region: str
    systems_file: Path


def load_settings() -> Settings:
    return Settings(
        bucket=os.environ.get("S3_BUCKET", ""),
        region=os.environ.get("AWS_REGION", "us-east-2"),
        systems_file=Path(os.environ.get("SYSTEMS_FILE", ROOT / "config" / "systems.yaml")),
    )


def load_systems(path: Path) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)
