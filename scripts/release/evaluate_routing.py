"""Offline routing evaluation over a fixture suite (evaluation protocol v1, R21).

Reads a fixture suite of recorded synthetic attempts, scores them, simulates the frozen
routing policies and writes report.json and report.md. No network, no provider traffic.
"""

from pitwall.agents.evaluation import main

if __name__ == "__main__":
    raise SystemExit(main())
