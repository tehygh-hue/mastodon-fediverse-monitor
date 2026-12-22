"""Local end-to-end tests for the Mastodon Actor.

Runs the real Actor (`python -m src`) against the live public Mastodon API,
using the Apify SDK's local storage, and checks the datasets it produces.

Usage (from the actor folder):
    python3 tests/test_actor.py

Outputs:
    test_results/test_report.json   – pass/fail + measured numbers
    test_results/sample_output.json – 10 real normalized records
    test_results/<scenario>/        – raw local Apify storage per scenario
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ACTOR_DIR = Path(__file__).resolve().parent.parent
RESULTS_DIR = ACTOR_DIR / "test_results"

SCHEMA = json.loads((ACTOR_DIR / ".actor" / "output_schema.json").read_text())
SCHEMA_FIELDS = set(SCHEMA["fields"].keys())

REQUIRED_TOP_LEVEL = SCHEMA_FIELDS  # every documented field must be present on each record


def prepare_scenario(name: str, input_data: dict) -> Path:
    scenario_dir = RESULTS_DIR / name
    if scenario_dir.exists():
        shutil.rmtree(scenario_dir)
    kv = scenario_dir / "key_value_stores" / "default"
    kv.mkdir(parents=True)
    (kv / "INPUT.json").write_text(json.dumps(input_data, ensure_ascii=False, indent=2))
    return scenario_dir


def run_actor(scenario_dir: Path) -> tuple[int, str, float]:
    env = dict(os.environ)
    env["APIFY_LOCAL_STORAGE_DIR"] = str(scenario_dir)
    env["APIFY_LOG_LEVEL"] = "INFO"
    t0 = time.time()
    proc = subprocess.run(
        [sys.executable, "-m", "src"],
        cwd=str(ACTOR_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or ""), time.time() - t0


def read_items(scenario_dir: Path) -> list[dict]:
    ds = scenario_dir / "datasets" / "default"
    if not ds.exists():
        return []
    items = []
    for f in sorted(ds.glob("0*.json")):
        items.append(json.loads(f.read_text()))
    return items


def read_kv(scenario_dir: Path, key: str, store: str = "default"):
    for name in (key + ".json", key):
        p = scenario_dir / "key_value_stores" / store / name
        if p.exists():
            return json.loads(p.read_text())
    return None


def validate_records(items: list[dict]) -> list[str]:
    problems: list[str] = []
    for idx, it in enumerate(items):
        missing = REQUIRED_TOP_LEVEL - set(it.keys())
        extra = set(it.keys()) - REQUIRED_TOP_LEVEL
        if missing:
            problems.append(f"item {idx}: missing fields {sorted(missing)}")
        if extra:
            problems.append(f"item {idx}: unexpected fields {sorted(extra)}")
        if not isinstance(it.get("author"), dict) or "acct" not in it.get("author", {}):
            problems.append(f"item {idx}: bad author object")
        if not isinstance(it.get("stats"), dict) or not all(
            k in it["stats"] for k in ("replies", "reblogs", "favourites", "quotes")
        ):
            problems.append(f"item {idx}: bad stats object")
        if not it.get("uri") or not it.get("url"):
            problems.append(f"item {idx}: missing uri/url")
        for key in ("tags", "mentions", "media", "links"):
            if not isinstance(it.get(key), list):
                problems.append(f"item {idx}: {key} is not a list")
        if it.get("source_type") not in {"hashtag", "account", "trending", "public_timeline"}:
            problems.append(f"item {idx}: unknown source_type {it.get('source_type')}")
    return problems


def main() -> int:
    RESULTS_DIR.mkdir(exist_ok=True)
    report: dict = {"run_at_kst": time.strftime("%Y-%m-%d %H:%M:%S"), "actor": "mastodon-fediverse-scraper", "scenarios": {}}
    all_ok = True

    # ------------------------------------------------------------------ #
    # A. hashtags across two instances (cross-instance dedupe check)
    # ------------------------------------------------------------------ #
    a_dir = prepare_scenario(
        "scenario_a_hashtags_multi_instance",
        {
            "hashtags": ["python"],
            "instances": ["mastodon.social", "fosstodon.org"],
            "maxItemsPerSource": 15,
            "requestDelaySecs": 0.3,
        },
    )
    rc, log, elapsed = run_actor(a_dir)
    a_items = read_items(a_dir)
    a_uris = [i["uri"] for i in a_items]
    a_summary = read_kv(a_dir, "SUMMARY") or {}
    a_ok = (
        rc == 0
        and len(a_items) > 0
        and len(a_uris) == len(set(a_uris))
        and all(i["source_type"] == "hashtag" and i["source_value"] == "python" for i in a_items)
        and not validate_records(a_items)
    )
    report["scenarios"]["A_hashtags_multi_instance"] = {
        "pass": a_ok,
        "exit_code": rc,
        "elapsed_secs": round(elapsed, 1),
        "items": len(a_items),
        "unique_uris": len(set(a_uris)),
        "instances_seen": sorted({i["source_instance"] for i in a_items}),
        "summary": a_summary,
        "schema_problems": validate_records(a_items)[:5],
        "log_tail": log.strip().splitlines()[-3:],
    }
    all_ok &= a_ok

    # ------------------------------------------------------------------ #
    # B. account + trending + public timeline (3 source types in one run)
    # ------------------------------------------------------------------ #
    b_dir = prepare_scenario(
        "scenario_b_account_trending_public",
        {
            "accounts": ["Gargron@mastodon.social"],
            "instances": ["fosstodon.org"],
            "includeTrending": True,
            "includePublicTimeline": True,
            "localTimelineOnly": True,
            "maxItemsPerSource": 10,
            "requestDelaySecs": 0.3,
        },
    )
    rc, log, elapsed = run_actor(b_dir)
    b_items = read_items(b_dir)
    b_types = sorted({i["source_type"] for i in b_items})
    b_summary = read_kv(b_dir, "SUMMARY") or {}
    b_ok = (
        rc == 0
        and {"account", "trending", "public_timeline"}.issubset(set(b_types))
        and not validate_records(b_items)
        and all(
            isinstance(i["author"]["followers_count"], int) and isinstance(i["stats"]["favourites"], int)
            for i in b_items
        )
    )
    report["scenarios"]["B_account_trending_public"] = {
        "pass": b_ok,
        "exit_code": rc,
        "elapsed_secs": round(elapsed, 1),
        "items": len(b_items),
        "source_types": b_types,
        "summary": b_summary,
        "schema_problems": validate_records(b_items)[:5],
        "log_tail": log.strip().splitlines()[-3:],
    }
    all_ok &= b_ok

    # ------------------------------------------------------------------ #
    # C. onlyNew monitor mode: first run delivers, immediate second run
    #    delivers only what appeared in between (normally 0)
    # ------------------------------------------------------------------ #
    c_input = {
        "hashtags": ["fediverse"],
        "instances": ["mastodon.social"],
        "maxItemsPerSource": 20,
        "onlyNew": True,
        "requestDelaySecs": 0.3,
    }
    c_dir = prepare_scenario("scenario_c_only_new", c_input)
    rc1, log1, el1 = run_actor(c_dir)
    c_run1 = read_items(c_dir)
    state1 = read_kv(c_dir, "MASTODON_SCRAPER_STATE", store="mastodon-monitor-state") or {}
    # second run: same storage -> same state. Move dataset #1 aside so we can count run #2 alone.
    first_ds = c_dir / "datasets" / "default"
    moved = c_dir / "run1_dataset"
    if first_ds.exists():
        shutil.move(str(first_ds), str(moved))
    rc2, log2, el2 = run_actor(c_dir)
    c_run2 = read_items(c_dir)
    state2 = read_kv(c_dir, "MASTODON_SCRAPER_STATE", store="mastodon-monitor-state") or {}
    c_ok = (
        rc1 == 0
        and rc2 == 0
        and len(c_run1) > 0
        and len(state1.get("seen_uris", [])) == len(c_run1)
        and len(c_run2) <= 1  # only a post that appeared in the seconds between runs may slip in
        and not (set(i["uri"] for i in c_run1) & set(i["uri"] for i in c_run2))
    )
    report["scenarios"]["C_only_new_monitor"] = {
        "pass": bool(c_ok),
        "exit_code_run1": rc1,
        "exit_code_run2": rc2,
        "run1_items": len(c_run1),
        "run2_items_after_rerun": len(c_run2),
        "state_seen_uris_after_run1": len(state1.get("seen_uris", [])),
        "state_last_run_at": state2.get("last_run_at"),
        "elapsed_secs": [round(el1, 1), round(el2, 1)],
        "log_tail_run2": log2.strip().splitlines()[-3:],
    }
    all_ok &= bool(c_ok)

    # ------------------------------------------------------------------ #
    # D. filters: English + >= 5 favourites + media only
    # ------------------------------------------------------------------ #
    d_dir = prepare_scenario(
        "scenario_d_filters",
        {
            "hashtags": ["photography"],
            "instances": ["mastodon.social"],
            "maxItemsPerSource": 40,
            "languages": ["en"],
            "minFavourites": 5,
            "onlyWithMedia": True,
            "requestDelaySecs": 0.3,
        },
    )
    rc, log, elapsed = run_actor(d_dir)
    d_items = read_items(d_dir)
    d_summary = read_kv(d_dir, "SUMMARY") or {}
    d_ok = (
        rc == 0
        and all(
            (i.get("language") == "en") and i["stats"]["favourites"] >= 5 and len(i["media"]) > 0 for i in d_items
        )
        and not validate_records(d_items)
    )
    report["scenarios"]["D_filters"] = {
        "pass": d_ok,
        "exit_code": rc,
        "elapsed_secs": round(elapsed, 1),
        "items_after_filters": len(d_items),
        "raw_before_filters": d_summary.get("raw"),
        "filtered_out": d_summary.get("filtered"),
        "summary": d_summary,
        "schema_problems": validate_records(d_items)[:5],
    }
    all_ok &= d_ok

    report["all_passed"] = bool(all_ok)

    (RESULTS_DIR / "test_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))

    # Sample output: 12 real records (3 hashtag, 5 account, 2 trending, 2 public) trimmed
    sample_pool = []
    if b_items:
        for st in ("account", "trending", "public_timeline"):
            sample_pool += [i for i in b_items if i["source_type"] == st][:4]
    sample_pool += [i for i in a_items if i["source_type"] == "hashtag"][:3]
    sample_pool += [i for i in d_items][:2]
    (RESULTS_DIR / "sample_output.json").write_text(json.dumps(sample_pool[:12], ensure_ascii=False, indent=2))

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
