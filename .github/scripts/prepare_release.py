"""Generate a standalone Compose asset for the published image."""

import argparse
from pathlib import Path
import re


def prepare_release(image_version, output_dir):
    # Use metadata-action's version so prerelease tags match the published image.
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", image_version):
        raise ValueError(f"Invalid Docker image version: {image_version!r}")

    compose = f"""# Downloaded from the GAPS 2 release. Start with: docker compose up -d
services:
  gaps2:
    image: ghcr.io/primetime43/gaps-2:{image_version}
    ports:
      - "${{GAPS_BIND_ADDRESS:-127.0.0.1}}:${{GAPS_PORT:-4277}}:4277"
    environment:
      FLASK_ENV: production
      GAPS_BIND_ADDRESS: ${{GAPS_BIND_ADDRESS:-127.0.0.1}}
      GAPS_HTTP_PASSWORD: ${{GAPS_HTTP_PASSWORD:-}}
      PUID: ${{PUID:-1000}}
      PGID: ${{PGID:-1000}}
    volumes:
      - gaps2-data:/app/data
    restart: unless-stopped

volumes:
  gaps2-data:
    name: ${{GAPS_DATA_VOLUME:-gaps2-data}}
"""
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "compose.yml").write_text(compose, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image-version", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    prepare_release(args.image_version, args.output_dir)
