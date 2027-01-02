#!/usr/bin/env python3
"""ci-audit --parallel-plan: DAG + timing simulator for GitHub Actions.

Reads a workflow YAML and optional per-job median durations (CSV
job,duration_s). Finds false dependencies: `needs:` edges with no
artifact download, no needs.<job>.outputs reference. Simulates wall
time (critical path, unlimited runners) before/after removing PROVEN
false deps. Never edits the workflow. Independence is never inferred
from log gaps; only declared data flow counts.
"""
from __future__ import annotations
import argparse, csv, json, sys
from collections import defaultdict

def load_workflow(path):
    text = open(path, encoding="utf-8").read()
    try:
        import yaml
    except ImportError:
        raise SystemExit("parallel-plan needs PyYAML: pip install pyyaml")
    doc = yaml.safe_load(text)
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
        raise ValueError("no jobs: mapping in workflow")
    return doc

def job_info(doc):
    jobs = {}
    for name, spec in doc["jobs"].items():
        spec = spec or {}
        needs = spec.get("needs") or []
        if isinstance(needs, str): needs = [needs]
        steps = spec.get("steps") or []
        uploads, downloads, text = set(), set(), json.dumps(spec, default=str)
        cache = any("actions/cache" in str(s.get("uses","")) for s in steps if isinstance(s,dict))
        for s in steps:
            if not isinstance(s, dict): continue
            uses = str(s.get("uses", ""))
            nm = (s.get("with") or {}).get("name")
            if "upload-artifact" in uses and nm: uploads.add(str(nm))
            if "download-artifact" in uses:
                downloads.add(str(nm) if nm else "*")
        jobs[name] = dict(needs=list(needs), uploads=uploads,
                          downloads=downloads, text=text,
                          matrix=bool((spec.get("strategy") or {}).get("matrix")),
                          environment=bool(spec.get("environment")),
                          reusable=bool(spec.get("uses")), cache=cache,
                          steps=len(steps))
    return jobs

def classify(jobs, pred, succ):
    s = jobs[succ]
    if s["reusable"] or jobs[pred]["reusable"]:
        return "UNKNOWN", "reusable workflow opacity"
    if f"needs.{pred}.outputs" in s["text"] or f"needs.{pred}.result" in s["text"]:
        return "REAL", "uses needs outputs/result"
    if s["downloads"] and (jobs[pred]["uploads"] & s["downloads"] or "*" in s["downloads"]):
        return "REAL", "downloads artifact from predecessor"
    if any(k in (pred+" "+succ) for k in ("publish","deploy","release","push-tag","tag")):
        return "LIKELY", "release ordering may be intentional policy"
    if any(k in succ for k in ("gate","status","all-required","required-green")) or len(s["needs"])>=4:
        return "LIKELY", "aggregate gate job: needs is the policy"
    if any(k in pred for k in ("lint","quick","smoke","fast-fail","fastfail")):
        return "LIKELY", "fast-fail gate: cheap check before expensive job may be intentional"
    if jobs[pred].get("cache"):
        return "LIKELY", "predecessor warms cache successor may read"
    if s["environment"]:
        return "LIKELY", "deploy/environment gate may be policy"
    if s["matrix"] or jobs[pred]["matrix"]:
        return "LIKELY", "matrix fan-out/fan-in"
    return "PROVEN", "no artifact/output flow declared"

def critical_path(jobs, durations, removed=frozenset()):
    memo, visiting = {}, set()
    def finish(name):
        if name in memo: return memo[name]
        if name in visiting: raise ValueError(f"cycle at {name}")
        visiting.add(name)
        start = 0.0
        for p in jobs[name]["needs"]:
            if p in jobs and (p, name) not in removed:
                start = max(start, finish(p))
        visiting.discard(name)
        memo[name] = start + durations.get(name, 1.0)
        return memo[name]
    wall = max((finish(n) for n in jobs), default=0.0)
    # reconstruct one critical chain
    chain, cur = [], max(jobs, key=lambda n: memo[n]) if jobs else None
    while cur:
        chain.append(cur)
        preds = [p for p in jobs[cur]["needs"] if p in jobs and (p, cur) not in removed]
        cur = max(preds, key=lambda p: memo[p]) if preds and memo[preds[0]] > 0 else None
        if cur and memo[cur] == 0: break
    return wall, list(reversed(chain)), memo

def analyse(doc, durations=None):
    jobs = job_info(doc)
    durations = durations or {}
    unit = not durations
    edges = []
    for succ, info in jobs.items():
        for pred in info["needs"]:
            if pred not in jobs:
                edges.append(dict(pred=pred, succ=succ, verdict="UNKNOWN",
                                  reason="needs unknown job"))
                continue
            v, r = classify(jobs, pred, succ)
            edges.append(dict(pred=pred, succ=succ, verdict=v, reason=r))
    removed = frozenset((e["pred"], e["succ"]) for e in edges if e["verdict"] == "PROVEN")
    before, chain, _ = critical_path(jobs, durations)
    after, chain2, _ = critical_path(jobs, durations, removed)
    return dict(jobs=len(jobs), unit_durations=unit,
                edges=edges, proven_removed=len(removed),
                before=before, after=after,
                saving=before - after,
                saving_pct=(100*(before-after)/before if before else 0.0),
                critical_path_before=chain, critical_path_after=chain2)

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("workflow")
    ap.add_argument("--timings", help="CSV job,duration_s (median per job)")
    ap.add_argument("--format", choices=["text", "json"], default="text")
    a = ap.parse_args(argv)
    durations = {}
    if a.timings:
        for row in csv.DictReader(open(a.timings)):
            durations[row["job"].strip()] = float(row["duration_s"])
    r = analyse(load_workflow(a.workflow), durations)
    if a.format == "json":
        print(json.dumps(r, indent=2)); return 0
    unit = "job-units (no timings supplied)" if r["unit_durations"] else "seconds"
    print(f"jobs={r['jobs']} before={r['before']:.1f} after={r['after']:.1f} "
          f"saving={r['saving']:.1f} ({r['saving_pct']:.1f}%) [{unit}]")
    print("critical path:", " -> ".join(r["critical_path_before"]))
    for e in r["edges"]:
        print(f"  {e['pred']} -> {e['succ']}: {e['verdict']} ({e['reason']})")
    return 0

if __name__ == "__main__":
    sys.exit(main())
