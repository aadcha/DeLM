"""Build the frozen 12-instance micro subset + 2 smoke instances.

Selection rule (pre-registered, seed 42):
  1. Load princeton-nlp/SWE-bench_Verified, test split.
  2. Difficulty classes from the dataset's `difficulty` column:
       easy   = "<15 min fix"
       medium = "15 min - 1 hour"
       hard   = "1-4 hours" or ">4 hours"
  3. Main subset repos: the 3 repos with the most instances overall
     (ties broken alphabetically). Within their union, sample
     2 easy / 8 medium / 2 hard with rng(42), assigning instances
     round-robin across repos per stratum (sorted instance ids,
     shuffled once per stratum) so mediums spread over all 3 repos.
  4. Smoke: 2 easy instances from the 4th-largest repo with >=2 easy
     (excluded from all analysis).

This file must not change after the first real run.
"""
import json
import random
from collections import Counter, defaultdict

from datasets import load_dataset

SEED = 42
EASY, MEDIUM = "<15 min fix", "15 min - 1 hour"
HARD = {"1-4 hours", ">4 hours"}

ds = load_dataset("princeton-nlp/SWE-bench_Verified", split="test")

def diff_class(d):
    if d == EASY:
        return "easy"
    if d == MEDIUM:
        return "medium"
    if d in HARD:
        return "hard"
    return "other"

rows = [
    {"instance_id": r["instance_id"], "repo": r["repo"], "difficulty": diff_class(r["difficulty"]), "raw_difficulty": r["difficulty"]}
    for r in ds
]

repo_counts = Counter(r["repo"] for r in rows)
repos_ranked = sorted(repo_counts, key=lambda k: (-repo_counts[k], k))
main_repos = repos_ranked[:3]
print("repo counts (top 6):", repo_counts.most_common(6))
print("main repos:", main_repos)

by_stratum = defaultdict(list)
for r in rows:
    if r["repo"] in main_repos and r["difficulty"] in ("easy", "medium", "hard"):
        by_stratum[r["difficulty"]].append(r)

rng = random.Random(SEED)
QUOTA = {"easy": 2, "medium": 8, "hard": 2}
selected = []

for stratum, n in QUOTA.items():
    pool = sorted(by_stratum[stratum], key=lambda r: r["instance_id"])
    rng.shuffle(pool)
    # round-robin across repos so instances spread over the 3 repos
    by_repo = defaultdict(list)
    for r in pool:
        by_repo[r["repo"]].append(r)
    order = sorted(by_repo, key=lambda k: (-len(by_repo[k]), k))
    picked = []
    i = 0
    while len(picked) < n and any(by_repo.values()):
        repo = order[i % len(order)]
        if by_repo[repo]:
            picked.append(by_repo[repo].pop(0))
        i += 1
    assert len(picked) == n, f"stratum {stratum}: wanted {n}, got {len(picked)}"
    selected.extend(picked)

# smoke: 4th-largest repo with >=2 easy instances
smoke_repo = None
for repo in repos_ranked[3:]:
    easies = sorted(
        (r for r in rows if r["repo"] == repo and r["difficulty"] == "easy"),
        key=lambda r: r["instance_id"],
    )
    if len(easies) >= 2:
        smoke_repo = repo
        rng2 = random.Random(SEED)
        rng2.shuffle(easies)
        smoke = easies[:2]
        break
assert smoke_repo, "no 4th repo with >=2 easy instances"

out = {
    "dataset": "princeton-nlp/SWE-bench_Verified",
    "split": "test",
    "selection_seed": SEED,
    "selection_rule": (
        "3 largest repos by instance count (ties alphabetical); within union sample "
        "2 easy/8 medium/2 hard with rng(42), sorted-then-shuffled per stratum, "
        "round-robin across repos; smoke = 2 easy from 4th-largest repo with >=2 easy. "
        "easy='<15 min fix', medium='15 min - 1 hour', hard='1-4 hours' or '>4 hours'."
    ),
    "main_repos": main_repos,
    "smoke_repo": smoke_repo,
    "instances": [
        {k: r[k] for k in ("instance_id", "repo", "difficulty", "raw_difficulty")}
        for r in selected
    ],
    "smoke_instances": [
        {k: r[k] for k in ("instance_id", "repo", "difficulty", "raw_difficulty")}
        for r in smoke
    ],
}

with open("experiments/step_refresh/subset.json", "w") as f:
    json.dump(out, f, indent=2)

print(json.dumps(out, indent=2))
