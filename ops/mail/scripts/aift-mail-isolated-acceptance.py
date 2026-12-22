#!/usr/bin/env python3
"""Superseded.

The unfinished isolated acceptance scaffold has been removed.
Canonical acceptance is the proven Bash harness:
  bash ops/mail/scripts/aift-mail-s05-acceptance.sh

Set AIFT_QA_REF to the exact candidate SHA. Do not rely on historical defaults.
"""
import sys
print("ERROR: this entry point is removed. Use ops/mail/scripts/aift-mail-s05-acceptance.sh", file=sys.stderr)
sys.exit(2)
