"""Fetch pinned public references and extract data/rules without executing notebooks."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
from pathlib import Path
import urllib.request

from .provenance import ASSETS

REPOS = {
    "eoh": ("FeiLiu36/EoH", "4b2338fc2317c743cec50c5c7a2e4684707af973"),
    "reevo": ("ai4co/reevo", "6dce18257da5e11db2d138e417a2fffc5c72d05f"),
    "funsearch": ("google-deepmind/funsearch", "cc53f274237d7ab05c19df939edbc1f9616a7c19"),
}
FILES = {
    "eoh": ["LICENSE", "eoh/src/eoh/problems/optimization/bp_online/get_instance.py",
            "eoh/src/eoh/problems/optimization/bp_online/run.py", "eoh/src/eoh/problems/optimization/bp_online/prompts.py",
            "eoh/src/eoh/methods/eoh/eoh.py", "eoh/src/eoh/methods/eoh/eoh_evolution.py",
            "eoh/src/eoh/methods/selection/prob_rank.py", "examples/bp_online/evaluation/evaluation.py",
            "examples/bp_online/evaluation/testingdata/generate_instances.py",
            *[f"docs/Results/Prob1_OnlineBinPacking/run{i}/population_generation_20.json" for i in (1, 2, 3)]],
    "reevo": ["LICENSE", "problems/bpp_online/LICENSE", "reevo.py", "problems/bpp_online/eval.py",
              "problems/bpp_online/gen_inst.py", "prompts/bpp_online/func_desc.txt",
              "prompts/bpp_online/func_signature.txt", "prompts/bpp_online/seed_func.txt"],
    "funsearch": ["LICENSE", "bin_packing/bin_packing.ipynb"],
}


def prepare(cache: Path | None = None) -> None:
    manifest = []
    for name, paths in FILES.items():
        repo, revision = REPOS[name]
        for path in paths:
            url = f"https://raw.githubusercontent.com/{repo}/{revision}/{path}"
            cached = cache / name / path if cache else None
            if cached and cached.exists():
                content = cached.read_bytes()
            else:
                with urllib.request.urlopen(url, timeout=30) as response:
                    content = response.read()
            local = ASSETS / "reference" / name / path
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(content)
            manifest.append({"repository": f"https://github.com/{repo}", "revision": revision,
                             "source_path": path, "url": url, "license": f"reference/{name}/LICENSE",
                             "local_path": local.relative_to(ASSETS).as_posix(),
                             "sha256": hashlib.sha256(content).hexdigest()})
    rules = {}
    for i in (1, 2, 3):
        source = f"reference/eoh/docs/Results/Prob1_OnlineBinPacking/run{i}/population_generation_20.json"
        best = json.loads((ASSETS / source).read_text())[0]
        rules[f"eoh_saved_run{i}"] = {"thought": best["algorithm"], "code": best["code"],
                                       "source": source, "selection": "upstream first saved individual",
                                       "upstream_recorded_objective": best["objective"],
                                       "adaptation": "none; finite-score policy evaluated separately"}
    notebook_path = "reference/funsearch/bin_packing/bin_packing.ipynb"
    notebook = json.loads((ASSETS / notebook_path).read_text())
    for index, cell in enumerate(notebook["cells"]):
        text = "".join(cell["source"])
        if cell["cell_type"] == "code" and "Heuristic discovered for the Weibull" in text:
            node = next(n for n in ast.parse(text).body if isinstance(n, ast.FunctionDef) and n.name == "priority")
            code = ast.get_source_segment(text, node)
            # Function symbol adaptation only; preserve the complete original notebook.
            rules["funsearch_saved_weibull"] = {"thought": ast.get_docstring(node),
                                               "code": code.replace("def priority(", "def score(", 1) + "\n",
                                               "source": notebook_path, "cell_index": index,
                                               "adaptation": "priority renamed score; annotations stripped by numeric loader"}
    data_path = ASSETS / "reference/eoh/eoh/src/eoh/problems/optimization/bp_online/get_instance.py"
    tree = ast.parse(data_path.read_text())
    data = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Subscript):
            if isinstance(node.targets[0].slice, ast.Constant) and node.targets[0].slice.value == "Weibull 5k":
                data = ast.literal_eval(node.value)
    if not isinstance(data, dict) or len(data) != 5:
        raise ValueError("original_training_data_not_found")
    train = [{"id": f"eoh-v01-{key}", "capacity": value["capacity"], "items": value["items"],
              "source": data_path.relative_to(ASSETS).as_posix()} for key, value in data.items()]
    for filename, value in (("eoh_train.json", train), ("published_rules.json", rules)):
        path = ASSETS / filename
        path.write_text(json.dumps(value, indent=2), encoding="utf-8")
        manifest.append({"repository": "derived from pinned references", "revision": "derived-v1",
                         "source_path": filename, "license": "see referenced upstream licenses",
                         "local_path": filename, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    (ASSETS / "sources.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path)
    args = parser.parse_args()
    prepare(args.cache)
