from __future__ import annotations

import argparse
import json

from src.silver.pipeline import SilverPipeline


def main() -> int:
    parser = argparse.ArgumentParser(description="Normalise les données Bronze vers Silver (Parquet ZSTD)")
    parser.add_argument("--input", default="data/bronze", help="Racine Bronze")
    parser.add_argument("--output", default="data/silver", help="Racine Silver")
    args = parser.parse_args()
    stats = SilverPipeline(args.input, args.output).run()
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
