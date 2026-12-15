"""Region clustering must not depend on Python's per-process string hashing.

Pyodide starts each page load with a new random PYTHONHASHSEED, so any
clustering step that iterates a set or dict of BA names in hash order gives
different regions for identical inputs. These tests run the clustering entry
points in subprocesses under different hash seeds and require identical output.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

WEB_DIR = Path(__file__).resolve().parents[1] / "web"
DATA_DIR = WEB_DIR / "data"

# Runs the same clustering calls the web app makes from run_clustering()
# with all BAs selected and prints the resulting partitions as JSON.
SCRIPT = r"""
import json
import sys

import pandas as pd

web_dir, data_dir = sys.argv[1], sys.argv[2]
sys.path.insert(0, web_dir)

from clustering_algorithms import (
    build_transmission_graph,
    calculate_modularity,
    find_optimal_clusters,
    generate_cluster_names,
    hierarchical_cluster,
)

hierarchy = pd.read_csv(f"{data_dir}/hierarchy.csv")
transmission = pd.concat(
    [
        pd.read_csv(f"{data_dir}/transmission_capacity_reeds.csv"),
        pd.read_csv(f"{data_dir}/dummy_transmission_capacity.csv")
        .query("zone_set == 'z134'")
        .drop(columns="zone_set"),
    ],
    ignore_index=True,
)
rectable = pd.read_csv(f"{data_dir}/state_policies/rectable.csv", index_col=0)

# The app keeps selected BAs in a set, as here.
cluster_bas = set(hierarchy["ba"])
graph = build_transmission_graph(transmission, cluster_bas)


def describe(clusters):
    names = generate_cluster_names(clusters, hierarchy)
    return {
        "regions": {names[label]: sorted(nodes) for label, nodes in clusters.items()},
        "modularity": round(calculate_modularity(graph, clusters), 12),
    }


results = {}
for method in ["spectral", "hierarchical-sum", "hierarchical-average"]:
    for esr in [True, False]:
        clusters = hierarchical_cluster(
            hierarchy,
            transmission,
            cluster_bas,
            "nercr-latest",
            16,
            method=method,
            esr_rectable_df=rectable if esr else None,
        )
        results[f"{method}-esr{esr}"] = describe(clusters)

# Fewer regions than groups: groups themselves are merged.
results["spectral-merge-groups"] = describe(
    hierarchical_cluster(
        hierarchy, transmission, cluster_bas, "nercr-latest", 4, method="spectral"
    )
)

# Louvain (fixed-target and auto-optimize modes).
for lo, hi in [(16, 16), (10, 30)]:
    clusters, _, _, _, optimal = find_optimal_clusters(
        hierarchy, transmission, cluster_bas, "nercr-latest", lo, hi
    )
    results[f"louvain-{lo}-{hi}"] = describe(clusters)
    results[f"louvain-{lo}-{hi}-optimal"] = sorted(
        sorted(nodes) for nodes in optimal.values()
    )

print(json.dumps(results, sort_keys=True))
"""


def _run_with_hash_seed(seed):
    env = dict(os.environ, PYTHONHASHSEED=str(seed))
    proc = subprocess.run(
        [sys.executable, "-c", SCRIPT, str(WEB_DIR), str(DATA_DIR)],
        capture_output=True,
        text=True,
        env=env,
        timeout=600,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.skipif(
    not (DATA_DIR / "hierarchy.csv").exists(), reason="web data files not present"
)
def test_region_clustering_independent_of_hash_seed():
    baseline = _run_with_hash_seed(0)
    for seed in (1, 12345):
        result = _run_with_hash_seed(seed)
        for key in baseline:
            assert (
                result[key] == baseline[key]
            ), f"{key} differs between PYTHONHASHSEED=0 and PYTHONHASHSEED={seed}"
