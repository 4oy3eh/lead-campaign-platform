#!/bin/sh
# Judge each variant on golden dev and multi dev, one after the other.
# Variants whose file name contains "pool" go through run_pools.py.
# usage: sh research/wz2025/retrieval/run_many.sh variant.json ...   (from the repository root)
for v in "$@"; do
  runner=research/wz2025/harness/run.py
  case "$v" in *pool*) runner=research/wz2025/retrieval/run_pools.py ;; esac
  for ds in golden multi; do
    PYTHONUTF8=1 python $runner "$v" $ds dev --agent retrieval --workers 4 --max-usd 1.5 2>&1 | grep -v Warning
  done
done
