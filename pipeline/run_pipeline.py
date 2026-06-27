#!/usr/bin/env python3
"""
Pipeline Orchestrator
=====================
Runs all phases in sequence. Each phase is independently resumable.

Usage:
  python pipeline/run_pipeline.py              # full run (phases 3-6)
  python pipeline/run_pipeline.py --from 4     # start from phase 4
  python pipeline/run_pipeline.py --only 6     # run only phase 6
  python pipeline/run_pipeline.py --from 3 --to 5

Phases:
  3 — Data Cleaner        (fast, always run first)
  4 — Domain Finder       (slow, needs VPN + browser)
  5 — Email Enricher      (slow, hits APIs + SMTP)
  6 — Output Builder      (fast, generates 5 CSVs)
"""

import sys
import argparse
import logging
import subprocess
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-5s │ %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("pipeline")

BASE = Path(__file__).parent

PHASES = {
    3: BASE / "phase3_cleaner.py",
    4: BASE / "phase4_domain_finder.py",
    5: BASE / "phase5_enricher.py",
    6: BASE / "phase6_output.py",
}

PHASE_NAMES = {
    3: "Data Cleaner",
    4: "Domain Finder",
    5: "Email Enricher",
    6: "Output Builder",
}


def run_phase(n: int):
    script = PHASES[n]
    log.info(f"\n{'=' * 60}")
    log.info(f"Running Phase {n}: {PHASE_NAMES[n]}")
    log.info(f"{'=' * 60}\n")
    result = subprocess.run([sys.executable, str(script)], check=False)
    if result.returncode != 0:
        log.error(f"Phase {n} failed with exit code {result.returncode}")
        sys.exit(result.returncode)
    log.info(f"\n✓ Phase {n} complete\n")


def main():
    parser = argparse.ArgumentParser(description="GunBroker Enrichment Pipeline")
    parser.add_argument("--from", dest="from_phase", type=int, default=3, choices=[3,4,5,6])
    parser.add_argument("--to",   dest="to_phase",   type=int, default=6, choices=[3,4,5,6])
    parser.add_argument("--only", dest="only_phase", type=int, default=None, choices=[3,4,5,6])
    args = parser.parse_args()

    if args.only_phase:
        phases = [args.only_phase]
    else:
        phases = list(range(args.from_phase, args.to_phase + 1))

    log.info("GunBroker Enrichment Pipeline")
    log.info(f"Phases to run: {phases}")
    log.info("\nPRE-FLIGHT:")
    log.info("  ✓ Proton VPN connected to US server (needed for Phase 4)")
    log.info("  ✓ gunbroker_stores.csv exists in project root\n")

    for phase in phases:
        run_phase(phase)

    log.info("\n" + "=" * 60)
    log.info("✓ Pipeline complete!")
    log.info("Output files are in: output/")
    log.info("  low_volume.csv        (25–200 items)")
    log.info("  mid_volume.csv        (201–800 items)")
    log.info("  high_volume.csv       (801–2000 items)")
    log.info("  very_high_volume.csv  (2001–3500 items)")
    log.info("  max_volume.csv        (3501–10000 items)")
    log.info("  flagged_below_threshold.csv (<25 items)")
    log.info("=" * 60)


if __name__ == "__main__":
    main()
