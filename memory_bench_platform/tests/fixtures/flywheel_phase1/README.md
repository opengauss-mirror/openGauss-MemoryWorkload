# Phase 1 CLI archives

Generated with unmodified platform code at `92fa71b5f42a8a6a62794c7492da64899a799133`.
To reproduce in an isolated checkout of that revision, copy only freeze.py into this directory.
Run from the repository root:

```sh
PYTHONPATH=memory_bench_platform:memory_bench_platform/tests python3.11 -m pytest -q memory_bench_platform/tests/fixtures/flywheel_phase1/freeze.py
```

The generator refuses to overwrite archives.zip. SHA256SUMS covers every extracted file.
New runs have different clocks and IDs. Never regenerate these golden inputs with later code.
Each side has three synthetic runs. Reference recall/ingest is 100/100 ms.
Discovery pairs are 80/100 (improved), 80/120 (mixed), 100/100 (inconclusive).
The promoted folder contains an improved confirmation and its discovery. The registry is
the post-promotion state. No real benchmark results are implied.
