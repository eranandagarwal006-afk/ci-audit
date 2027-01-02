#!/usr/bin/env python3
"""ci-audit embedded: Yocto / firmware / C-C++ CI waste, from logs.

Any-CI by design: it reads plain log text (GitHub Actions, GitLab CI,
Jenkins, Buildkite, a serial console capture -- anything), plus two
optional Yocto artefacts:

- a buildstats directory (tmp/buildstats/<timestamp>/<recipe>/<task>,
  files containing "Elapsed time: N seconds"), and
- a task-depends.dot from `bitbake -g` (dependency graph shape).

Every finding carries the evidence line it came from (secrets redacted),
a severity, a confidence, and the check/fix to try next. It never
claims a saving: pair it with ci_verify.py before/after timings to
prove one. A pattern in one log is a lead, not a measurement -- cache
state, machine and commit all move these numbers.

Usage:
    python3 embedded_audit.py ci.log
    python3 embedded_audit.py ci.log --buildstats tmp/buildstats/<ts>
    python3 embedded_audit.py ci.log --task-depends task-depends.dot
    python3 ci_audit.py embedded ci.log --format markdown

Exit codes: 0 = audit done; 1 = --fail-on severity reached;
2 = input error. No network, no credentials, standard library only.
Original code; contains no employer code, data or references.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

SEVERITIES = ("info", "low", "medium", "high")


@dataclass
class Finding:
    id: str
    title: str
    severity: str          # info|low|medium|high
    confidence: str        # PROVEN (measured in log) | LIKELY | CHECK
    evidence: str          # redacted, truncated log line / metric
    suggestion: str
    metric: float | None = None


_SECRET_PATTERNS = [
    # Bearer first: "Authorization: Bearer <token>" must lose the token,
    # not just the word Bearer.
    (re.compile(r"(?i)\bBearer\s+\S+"), "Bearer [redacted]"),
    (re.compile(r"(?i)[\w-]*(?:token|secret|password|passwd|api[_-]?key|"
                r"access[_-]?key|private[_-]?key)[\w-]*\s*[:=]\s*\S+"),
     "[redacted]"),
    (re.compile(r"(?i)--(?:token|password|api-key)\s+\S+"),
     "--credential [redacted]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[redacted]"),
    (re.compile(r"\bglpat-[\w-]{15,}\b"), "[redacted]"),
    (re.compile(r"\bxox[baprs]-[\w-]{10,}\b"), "[redacted]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[redacted]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\."
                r"[A-Za-z0-9_-]{5,}\b"), "[redacted-jwt]"),
    (re.compile(r"\b[a-z][a-z0-9+.-]*://[^/@\s]+:[^/@\s]+@"),
     "[redacted]@"),
]


def redact(text: str, limit: int = 220) -> str:
    """Evidence lines come from CI logs, which leak secrets. Redact
    common credential shapes before a finding is printed anywhere."""
    out = text.strip()
    for pattern, replacement in _SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    return out[:limit] + ("…" if len(out) > limit else "")


def _first(lines, pattern):
    rx = re.compile(pattern, re.IGNORECASE)
    for line in lines:
        if rx.search(line):
            return line
    return None


def _count(lines, pattern) -> int:
    rx = re.compile(pattern, re.IGNORECASE)
    return sum(1 for line in lines if rx.search(line))


# --- individual checks: each returns Finding | None --------------------

def check_sstate(lines):
    # Real format: "Sstate summary: Wanted 2113 Local 75 Mirrors 0
    # Missed 2038 Current 0 (3% match, 0% complete)"
    rx = re.compile(r"Sstate summary:\s*Wanted\s+(\d+)\s+Local\s+(\d+)"
                    r"\s+Mirrors\s+(\d+)\s+Missed\s+(\d+)", re.IGNORECASE)
    worst = None
    for line in lines:
        m = rx.search(line)
        if m:
            wanted, local, mirrors, missed = (int(g) for g in m.groups())
            if wanted and (worst is None or missed / wanted > worst[0]):
                worst = (missed / wanted, wanted, missed, line)
    if not worst:
        return None
    rate, wanted, missed, line = worst
    if wanted < 20:
        return Finding("sstate-miss",
                       f"sstate summary on only {wanted} wanted tasks "
                       f"({missed} missed) -- too small to judge",
                       "low", "CHECK", redact(line),
                       "Judge sstate reuse on a full image build, not "
                       "a small target.", round(100 * rate, 1))
    if rate < 0.05:
        return Finding("sstate-reuse", "sstate reuse is healthy", "info",
                       "PROVEN", redact(line),
                       "Keep SSTATE_DIR/SSTATE_MIRRORS shared as-is; "
                       "re-check after layer/distro changes.",
                       round(100 * (1 - rate), 1))
    severity = "high" if rate >= 0.5 else "medium" if rate >= 0.2 else "low"
    return Finding(
        "sstate-miss",
        f"sstate miss rate {100 * rate:.0f}% ({missed} of {wanted} tasks "
        "rebuilt instead of restored)",
        severity, "PROVEN", redact(line),
        "Share SSTATE_DIR (and DL_DIR) across CI jobs or publish an "
        "SSTATE_MIRRORS feed; then hunt volatile inputs (build stamps, "
        "dates, hostnames in task signatures) with bitbake-diffsigs. "
        "Verify with ci_verify.py before/after medians.",
        round(100 * rate, 1))


def check_ccache(lines):
    hits = misses = 0
    evidence = None
    for line in lines:
        m = re.search(r"cache hit \((?:direct|preprocessed)\)\s+(\d+)",
                      line, re.IGNORECASE)
        if m:
            hits += int(m.group(1)); evidence = evidence or line
        m = re.search(r"cache miss\s+(\d+)\s*$", line.strip(),
                      re.IGNORECASE)
        if m:
            misses += int(m.group(1)); evidence = evidence or line
        # Newer format: "Hits: 3214 / 3562 (90.23 %)" + "Misses: 348".
        # Only the first Hits line (summary) to avoid double counting
        # the per-storage repeats.
        m = re.search(r"^\s*Hits:\s+(\d+)\s*/\s*(\d+)", line)
        if m and hits == 0 and misses == 0:
            hits, total = int(m.group(1)), int(m.group(2))
            misses = max(total - hits, 0)
            evidence = evidence or line
        m = re.search(r"Cache hits\s+(\d+)\s*$", line.strip())
        if m and hits == 0:
            hits = int(m.group(1)); evidence = evidence or line
        m = re.search(r"Cache misses\s+(\d+)\s*$", line.strip())
        if m and misses == 0:
            misses = int(m.group(1)); evidence = evidence or line
    total = hits + misses
    if total < 20:
        if _first(lines, r"CCACHE_DISABLE\s*=\s*1|"
                         r"ccache(?!\s+is\s+not)[^\n]*\bdisabled\b"):
            return Finding("ccache-disabled", "ccache is disabled",
                           "medium", "PROVEN",
                           redact(_first(lines, r"ccache")),
                           "Enable ccache/sccache and persist its "
                           "directory across CI runs; measure hit rate "
                           "after warm-up, not on the first run.")
        return None
    rate = hits / total
    if rate >= 0.5:
        return Finding("ccache-hit-rate",
                       f"compiler-cache hit rate {100 * rate:.0f}% "
                       f"({hits}/{total})", "info", "PROVEN",
                       redact(evidence or ""),
                       "Healthy. Watch for drops after toolchain or "
                       "flag changes.", round(100 * rate, 1))
    return Finding(
        "ccache-hit-rate",
        f"compiler-cache hit rate only {100 * rate:.0f}% ({hits}/{total})",
        "high" if rate < 0.2 else "medium", "PROVEN",
        redact(evidence or ""),
        "Persist the cache directory across runs (ephemeral runners "
        "start cold), check the cache is not evicting (size limit), "
        "and look for volatile flags/paths (__DATE__, absolute build "
        "paths) poisoning hashes. Note: counters are cumulative -- "
        "zero stats before the measured run.",
        round(100 * rate, 1))


def check_parallelism(lines):
    # Last assignment wins in config; a commented-out old value above
    # the real one must not fire. Comment lines are ignored.
    config = [ln for ln in lines if not ln.lstrip().startswith("#")]
    assignments = [ln for ln in config if re.search(
        r"\b(BB_NUMBER_THREADS|PARALLEL_MAKE)\s*[:=]", ln)]
    line = None
    if assignments:
        last = assignments[-1]
        if re.search(r"\b(BB_NUMBER_THREADS|PARALLEL_MAKE)\s*[:=]\s*"
                     r"\"?(?:-j\s*)?([12])\b", last):
            line = last
    if line:
        return Finding("low-parallelism",
                       "build parallelism is capped at 1-2 jobs",
                       "medium", "PROVEN", redact(line),
                       "Raise BB_NUMBER_THREADS / PARALLEL_MAKE toward "
                       "the runner's core count, watching RAM per "
                       "compile job (linking is the usual limit); "
                       "verify with before/after medians.")
    line = _first(lines, r"\b(make|ninja|cmake\s+--build[^\n]*--parallel)"
                         r"\b[^\n]*\s-j\s*1\b")
    if line:
        return Finding("serial-make", "serial build invocation (-j1)",
                       "medium", "LIKELY", redact(line),
                       "If -j1 is for a race, fix the race; otherwise "
                       "parallelise. A single -j1 in a sub-make may be "
                       "intentional -- check before changing.")
    return None


def check_fetch_and_setup(lines):
    findings = []
    apt = _count(lines, r"\bapt(-get)?\s+install\b")
    if apt:
        findings.append(Finding(
            "apt-install-in-ci",
            f"apt install lines in CI log/workflow ({apt})",
            "medium" if apt >= 3 else "low", "LIKELY",
            redact(_first(lines, r"\bapt(-get)?\s+install\b") or ""),
            "Bake build dependencies into the CI image / use the "
            "Yocto buildtools tarball; apt mirrors are a queue, a "
            "network dependency and a reproducibility risk."))
    downloads = _count(lines, r"\b(wget|curl)\b[^\n]*https?://|"
                              r"Downloading[^\n]*(toolchain|sdk|gcc)")
    if downloads >= 3:
        findings.append(Finding(
            "repeated-downloads",
            f"{downloads} download lines (toolchain/SDK fetched in CI?)",
            "medium", "LIKELY",
            redact(_first(lines, r"\b(wget|curl)\b|Downloading") or ""),
            "Cache DL_DIR / prefetch the toolchain into the image; "
            "downloads on the critical path are pure waiting."))
    fetch_fail = _count(lines, r"Fetcher failure|do_fetch[^\n]*fail|"
                               r"Unable to fetch")
    if fetch_fail:
        findings.append(Finding(
            "fetch-failures", f"{fetch_fail} fetch failure line(s)",
            "medium", "PROVEN",
            redact(_first(lines, r"Fetcher failure|Unable to fetch") or ""),
            "Mirror sources (PREMIRRORS / a DL_DIR mirror) so upstream "
            "outages and moved tarballs stop breaking builds."))
    return findings


def check_generic_ci(lines):
    # Log-error patterns must not fire on workflow-definition lines
    # (a step named "Free Disk Space" is not a disk-full error).
    lines = [ln for ln in lines
             if not re.match(r"\s*(-\s*)?(name\s*:|#)", ln)]
    findings = []
    line = _first(lines, r"Cache not found for input keys|"
                         r"Failed to restore cache|cache.*not found.*key")
    if line:
        findings.append(Finding(
            "ci-cache-miss", "CI cache restore missed", "low", "PROVEN",
            redact(line),
            "Check the cache key includes what actually changes "
            "(lockfiles, layer revisions) and that a restore-keys "
            "fallback exists; a cache that never hits still costs "
            "upload time."))
    line = _first(lines, r"fetch-depth:\s*0\b")
    if line:
        findings.append(Finding(
            "full-history-checkout", "full-history checkout (fetch-depth: 0)",
            "low", "LIKELY", redact(line),
            "Needed for version-from-git schemes; otherwise a shallow "
            "checkout is faster, especially on large embedded trees."))
    line = _first(lines, r"No space left on device|disk quota exceeded")
    if line:
        findings.append(Finding(
            "disk-full", "build ran out of disk", "high", "PROVEN",
            redact(line),
            "Enable rm_work (INHERIT += \"rm_work\") if work dirs are "
            "not needed for debugging, prune sstate/DL_DIR growth, "
            "and size the runner disk for image + sstate + downloads."))
    hil = _count(lines, r"waiting for (device|board|target)|"
                        r"flashing[^\n]*timeout|reboot[^\n]*timeout")
    if hil >= 2:
        findings.append(Finding(
            "hil-wait", f"{hil} hardware-wait/timeout lines", "medium",
            "LIKELY",
            redact(_first(lines, r"waiting for|timeout") or ""),
            "Hardware-in-the-loop waits serialise pipelines: pool "
            "boards, split flashing from testing, and record queue "
            "time separately from test time."))
    return findings


def check_recipe_rebuilds(lines):
    recipes = set()
    for line in lines:
        m = re.search(r"recipe\s+([\w.+-]+)[^\n]*task\s+do_compile(?![\w])"
                      r"[^\n]*Started", line)
        if m:
            recipes.add(m.group(1))
    if len(recipes) >= 25:
        return Finding(
            "many-compiles",
            f"{len(recipes)} recipes ran do_compile in this build",
            "medium", "PROVEN",
            f"{len(recipes)} distinct do_compile tasks started",
            "On an incremental CI build this usually means sstate is "
            "not being reused (see sstate finding) or a common "
            "dependency changed signature. Compare against a "
            "no-change rebuild: it should compile almost nothing.",
            float(len(recipes)))
    return None


def analyse_log(text: str) -> list[Finding]:
    lines = text.splitlines()
    findings: list[Finding] = []
    for check in (check_sstate, check_ccache, check_parallelism,
                  check_recipe_rebuilds):
        finding = check(lines)
        if finding:
            findings.append(finding)
    findings += check_fetch_and_setup(lines)
    findings += check_generic_ci(lines)
    order = {name: i for i, name in enumerate(reversed(SEVERITIES))}
    return sorted(findings, key=lambda f: order[f.severity])


# --- Yocto buildstats ----------------------------------------------------

def analyse_buildstats(root: Path, top_n: int = 10) -> dict:
    """Parse tmp/buildstats/<ts>/<recipe>/<task> elapsed times.

    Accepts the timestamp dir itself or its parent (newest subdir
    wins). build_stats (the whole-build file) is excluded from task
    totals. Returns totals + longest tasks; raises ValueError when no
    task files are found, rather than reporting a fake empty build.
    """
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f"buildstats path is not a directory: {root}")
    # A timestamp dir contains recipe dirs with task files directly
    # inside them; a parent contains timestamp dirs. Scanning a
    # parent with rglob would merge every past build into one fake
    # total, and scanning recipe dirs as "timestamps" finds one
    # recipe only -- distinguish by structure, not by name.
    def direct_tasks(base):
        found = []
        for recipe in sorted(base.iterdir()):
            if not recipe.is_dir():
                continue
            for path in sorted(recipe.iterdir()):
                if not path.is_file() or path.name == "build_stats":
                    continue
                try:
                    text = path.read_text(encoding="utf-8",
                                          errors="replace")
                except OSError:
                    continue
                m = re.search(r"Elapsed time:\s*([\d.]+)\s*seconds",
                              text)
                if m:
                    found.append({"recipe": recipe.name,
                                  "task": path.name,
                                  "elapsed_s": float(m.group(1))})
        return found

    tasks = direct_tasks(root)
    if not tasks:
        for sub in sorted((p for p in root.iterdir() if p.is_dir()),
                          reverse=True):
            tasks = direct_tasks(sub)
            if tasks:
                break
    if not tasks:
        raise ValueError(
            f"no buildstats task files with 'Elapsed time' under {root}; "
            "is the buildstats class inherited (USER_CLASSES)?")
    tasks.sort(key=lambda t: -t["elapsed_s"])
    total = sum(t["elapsed_s"] for t in tasks)
    by_recipe: Counter = Counter()
    for t in tasks:
        by_recipe[t["recipe"]] += t["elapsed_s"]
    return {
        "tasks": len(tasks),
        # Sum of task elapsed times: with parallel tasks this exceeds
        # wall-clock; it ranks where CPU/time went, nothing more.
        "sum_task_elapsed_s": total,
        "top_tasks": tasks[:top_n],
        "top_task_share_pct": (100.0 * tasks[0]["elapsed_s"] / total
                               if total else 0.0),
        "top_recipes": [{"recipe": r, "elapsed_s": s}
                        for r, s in by_recipe.most_common(5)],
        "note": "Sum of task elapsed times exceeds wall-clock when "
                "tasks run in parallel; use it to rank, not to bill.",
    }


def buildstats_findings(stats: dict) -> list[Finding]:
    findings = []
    top = stats["top_tasks"][0] if stats["top_tasks"] else None
    if top and top["elapsed_s"] >= 600:
        findings.append(Finding(
            "long-task",
            f"longest task {top['recipe']} {top['task']} took "
            f"{top['elapsed_s']:.0f}s "
            f"({stats['top_task_share_pct']:.0f}% of summed task time)",
            "medium", "PROVEN",
            f"{top['recipe']}/{top['task']}: {top['elapsed_s']:.1f}s",
            "A single long task bounds the critical path: check its "
            "sstate reuse first, then its internal parallelism "
            "(PARALLEL_MAKE, link memory), then whether it can be "
            "split or moved off the merge path.",
            top["elapsed_s"]))
    return findings


# --- bitbake -g task-depends.dot -----------------------------------------

def analyse_task_depends(text: str) -> dict:
    edges = sorted(set(re.findall(r'"([^"]+)"\s*->\s*"([^"]+)"', text)))
    if not edges:
        raise ValueError("no \"a\" -> \"b\" edges found; is this "
                         "task-depends.dot from `bitbake -g`?")
    nodes = {n for edge in edges for n in edge}
    deps: dict[str, set[str]] = {n: set() for n in nodes}
    for src, dst in edges:      # src depends on dst in bitbake -g output
        deps[src].add(dst)
    # Iterative post-order DP: real Yocto graphs are thousands of
    # nodes deep and recursion would crash with RecursionError.
    memo: dict[str, int] = {}
    cycle = False
    for start in nodes:
        if start in memo:
            continue
        stack = [(start, iter(sorted(deps[start])))]
        on_path = {start}
        while stack:
            node, it = stack[-1]
            advanced = False
            for dep in it:
                if dep in on_path:
                    cycle = True
                    continue
                if dep not in memo:
                    stack.append((dep, iter(sorted(deps[dep]))))
                    on_path.add(dep)
                    advanced = True
                    break
            if not advanced:
                memo[node] = 1 + max((memo[d] for d in deps[node]
                                      if d in memo), default=0)
                on_path.discard(node)
                stack.pop()
    fan_out = Counter(src for src, _ in edges)
    return {
        "nodes": len(nodes),
        "edges": len(edges),
        # With a cycle the longest chain is undefined; say so.
        "longest_chain_tasks": None if cycle else max(memo.values()),
        "cycle_detected": cycle,
        "widest_depends_on": [{"node": n, "depends_on": c}
                              for n, c in fan_out.most_common(5)],
        "note": "Chain length is in tasks, not seconds; combine with "
                "buildstats elapsed times for a critical path.",
    }


# --- rendering / CLI ------------------------------------------------------

def render_text(findings, stats=None, graph=None) -> str:
    if not findings:
        lines = ["No embedded-CI waste patterns found in this log. "
                 "That is absence of evidence, not proof of a fast "
                 "pipeline -- check ci_audit.py timings for slow/"
                 "variable/flaky jobs."]
    else:
        lines = [f"{len(findings)} finding(s), worst first. "
                 "Leads, not measurements: prove savings with "
                 "ci_verify.py before/after timings."]
        for f in findings:
            lines.append(f"\n[{f.severity.upper()}/{f.confidence}] "
                         f"{f.title}\n  evidence: {f.evidence}\n"
                         f"  next: {f.suggestion}")
    if stats:
        lines.append(f"\nbuildstats: {stats['tasks']} tasks, summed "
                     f"elapsed {stats['sum_task_elapsed_s']:.0f}s "
                     f"({stats['note']})")
        lines += [f"  {t['elapsed_s']:8.0f}s  {t['recipe']} {t['task']}"
                  for t in stats["top_tasks"]]
    if graph:
        chain = graph["longest_chain_tasks"]
        lines.append(f"\ntask graph: {graph['nodes']} nodes, "
                     f"{graph['edges']} edges, longest chain "
                     + (f"{chain} tasks" if chain is not None
                        else "undefined (CYCLE detected)")
                     + f". {graph['note']}")
    return "\n".join(lines)


def render_markdown(findings, stats=None, graph=None) -> str:
    lines = ["| Severity | Confidence | Finding | Evidence | Next check |",
             "|---|---|---|---|---|"]
    for f in findings:
        def cell(text):
            return (text.replace("|", "\\|").replace("\r", " ")
                    .replace("\n", " "))
        lines.append(f"| {f.severity} | {f.confidence} | {cell(f.title)} "
                     f"| {cell(f.evidence)} | {cell(f.suggestion)} |")
    if not findings:
        lines.append("| info | CHECK | No patterns found | - | Check "
                     "ci_audit.py timings |")
    if stats:
        lines += ["", f"buildstats: {stats['tasks']} tasks, summed "
                  f"elapsed {stats['sum_task_elapsed_s']:.0f}s. "
                  f"{stats['note']}", "",
                  "| Elapsed (s) | Recipe | Task |", "|---:|---|---|"]
        lines += [f"| {t['elapsed_s']:.0f} | {t['recipe']} | {t['task']} |"
                  for t in stats["top_tasks"]]
    if graph:
        chain = graph["longest_chain_tasks"]
        lines += ["", f"Task graph: {graph['nodes']} nodes, "
                  f"{graph['edges']} edges, longest chain "
                  + (f"{chain} tasks" if chain is not None
                     else "undefined (cycle)")
                  + f". {graph['note']}"]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Embedded/Yocto CI waste patterns from any CI log")
    parser.add_argument("log_file", nargs="?",
                        help="CI log text file (any CI system)")
    parser.add_argument("--buildstats",
                        help="Yocto tmp/buildstats/<timestamp> directory")
    parser.add_argument("--task-depends",
                        help="task-depends.dot from `bitbake -g`")
    parser.add_argument("--format", choices=["text", "markdown", "json"],
                        default="text")
    parser.add_argument("--fail-on", choices=SEVERITIES, default=None,
                        help="exit 1 if a finding at/above this severity")
    args = parser.parse_args(argv)
    if not (args.log_file or args.buildstats or args.task_depends):
        parser.error("give a log file, --buildstats, or --task-depends")
    try:
        findings, stats, graph = [], None, None
        if args.log_file:
            if Path(args.log_file).stat().st_size > 20_000_000:
                raise ValueError(
                    f"{args.log_file}: log over 20MB; grep/tail the "
                    "relevant section first (findings need lines, "
                    "not the whole archive)")
            text = Path(args.log_file).read_text(
                encoding="utf-8", errors="replace")
            if not text.strip():
                raise ValueError(f"{args.log_file}: log is empty")
            findings = analyse_log(text)
        if args.buildstats:
            stats = analyse_buildstats(Path(args.buildstats))
            findings += buildstats_findings(stats)
            order = {n: i for i, n in enumerate(reversed(SEVERITIES))}
            findings.sort(key=lambda f: order[f.severity])
        if args.task_depends:
            graph = analyse_task_depends(Path(args.task_depends).read_text(
                encoding="utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps({"findings": [asdict(f) for f in findings],
                          "buildstats": stats, "task_graph": graph},
                         indent=2))
    elif args.format == "markdown":
        print(render_markdown(findings, stats, graph))
    else:
        print(render_text(findings, stats, graph))
    if args.fail_on:
        threshold = SEVERITIES.index(args.fail_on)
        if any(SEVERITIES.index(f.severity) >= threshold
               for f in findings):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
