#!/usr/bin/env python3
"""由 config/user_config.yaml 生成 environment/settings.json（不含硬编码路径或凭据）。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def generate_settings(user_config_path: Path, output_path: Path) -> None:
    if not user_config_path.exists():
        raise FileNotFoundError(
            f"User config not found: {user_config_path}. "
            "Copy config/user_config.example.yaml to config/user_config.yaml first."
        )

    raw = yaml.safe_load(user_config_path.read_text(encoding="utf-8")) or {}
    provider = raw.get("model_provider") or {}
    agent = raw.get("codeagent") or {}

    settings = {
        "model": {
            "base_url": provider.get("base_url", ""),
            "api_key": provider.get("api_key", ""),
            "model_name": provider.get("model_name", ""),
            "judge_model_name": provider.get("judge_model_name", ""),
        },
        "permissions": {
            "denied_tools": agent.get("denied_tools") or [],
        },
        "extra_resources": agent.get("extra_resources") or [],
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Generated {output_path}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate environment/settings.json from user_config.yaml"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=PROJECT_ROOT / "config" / "user_config.yaml",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "environment" / "settings.json",
    )
    args = parser.parse_args()
    generate_settings(args.config, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
