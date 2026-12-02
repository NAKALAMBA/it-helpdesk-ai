"""Run all test scenarios through the real pipeline and print PASS/FAIL per check.

Usage:
    python eval/run_eval.py                       # both retrieval modes + comparison table (default)
    python eval/run_eval.py --retrieval hybrid    # one mode: keyword | hybrid | both
    python eval/run_eval.py --db data/helpdesk.db # also populate the dashboard DB (single mode only)
    python eval/run_eval.py --llm                 # use the LLM if configured (non-deterministic phrasing)

Scenario expectations: `expect` is the hybrid (ideal) result; `expect_keyword`, if present, replaces
it in keyword mode. `must_contain_hybrid` applies only in hybrid mode. Inside `expect`,
`outcome_in` / `article_in` accept a list of allowed values and `article_not` forbids one article.

Held-out set:
    python eval/run_eval.py --scenarios eval/holdout_scenarios.yaml --out holdout_results

Writes output/eval_results.md and output/eval_results.json (hybrid run when both modes run).
Exit code 1 if any check fails; 2 if hybrid was requested but fell back to keyword-only.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from helpdesk.assistant import HelpdeskAssistant  # noqa: E402
from helpdesk.llm import NoLLM, build_llm  # noqa: E402
from helpdesk.store import Store  # noqa: E402


def expectation(sc: dict, mode: str) -> dict:
    """`expect` is the hybrid result; `expect_keyword` (if present) REPLACES it in keyword modes."""
    if mode != "hybrid" and "expect_keyword" in sc:
        return dict(sc["expect_keyword"])
    return dict(sc.get("expect", {}))


def check_scenario(sc: dict, d, store: Store, mode: str = "hybrid") -> list[tuple[str, bool, str]]:
    checks: list[tuple[str, bool, str]] = []
    exp = expectation(sc, mode)
    fields = {"outcome": d.outcome, "category": d.category, "priority": d.priority,
              "article": d.article_id, "ticket": d.ticket_id}
    for key, actual in fields.items():
        if key in exp:
            checks.append((key, actual == exp[key], f"expected {exp[key]!r}, got {actual!r}"))
        if f"{key}_in" in exp:
            allowed = exp[f"{key}_in"]
            checks.append((f"{key} in {allowed}", actual in allowed, f"got {actual!r}"))
        if f"{key}_not" in exp:
            checks.append((f"{key} is not {exp[key + '_not']!r}", actual != exp[f"{key}_not"], f"got {actual!r}"))
    for flag in exp.get("flags", []):
        checks.append((f"flag:{flag}", flag in d.flags, f"flags={d.flags}"))
    reply = d.response.lower()
    for s in sc.get("must_contain", []) + (sc.get("must_contain_hybrid", []) if mode == "hybrid" else []):
        checks.append((f"reply contains {s!r}", s.lower() in reply, ""))
    for s in sc.get("must_not_contain", []):
        checks.append((f"reply excludes {s!r}", s.lower() not in reply, ""))
    if sc.get("stored_must_not_contain"):
        dump = json.dumps(store.query("SELECT * FROM conversations")) + json.dumps(store.audit_log())
        for s in sc["stored_must_not_contain"]:
            checks.append((f"DB never stores {s!r}", s not in dump, ""))
    if sc.get("expect_single_ticket_for_user"):
        u = sc["expect_single_ticket_for_user"]
        n = store.query("SELECT COUNT(*) AS n FROM tickets WHERE user_id=?", (u,))[0]["n"]
        checks.append((f"exactly one ticket for {u}", n == 1, f"found {n}"))
    return checks


def is_wrong_article(target: dict, article: str | None) -> bool:
    """An article was used that the expectation does not allow."""
    if article is None:
        return False
    if "article" in target and article != target["article"]:
        return True
    if "article_in" in target and article not in target["article_in"]:
        return True
    return target.get("article_not") == article


def run_mode(scenarios: list[dict], mode: str, db: str | None, use_llm: bool) -> dict:
    db = db or str(Path(tempfile.mkdtemp()) / f"eval_{mode}.db")
    store = Store(db)
    llm = build_llm() if use_llm else NoLLM()
    t0 = time.perf_counter()
    assistant = HelpdeskAssistant(store, llm=llm, retrieval=mode)
    startup_ms = (time.perf_counter() - t0) * 1000
    actual_mode = assistant.kb.mode
    print(f"\n=== retrieval: {actual_mode} (requested {mode}; startup {startup_ms:.0f} ms) ===")

    results, total_checks, failed_checks, latencies = [], 0, 0, []
    wrong_articles, ideal = [], 0
    for sc in scenarios:
        if sc.get("simulate_ticket_timeout"):
            assistant.ticket_service.fail_after_create = 1
        t = time.perf_counter()
        d = assistant.handle(sc["user"], sc["message"])
        latencies.append((time.perf_counter() - t) * 1000)
        checks = check_scenario(sc, d, store, actual_mode)
        ok = all(c[1] for c in checks)
        total_checks += len(checks)
        failed_checks += sum(1 for c in checks if not c[1])
        if is_wrong_article(sc.get("expect", {}), d.article_id):
            wrong_articles.append(sc["id"])
        trace = next((r for r in d.reasons if r.startswith(("Best KB match", "No KB article"))), "")
        ideal += all(c[1] for c in check_scenario(sc, d, store, "hybrid"))
        results.append({"id": sc["id"], "user": sc["user"], "message_masked": d.message_masked, "pass": ok,
                        "outcome": d.outcome, "category": d.category, "priority": d.priority,
                        "article": d.article_id, "ticket": d.ticket_id, "confidence": d.confidence,
                        "flags": d.flags, "response": d.response, "why_expected": sc.get("why", ""),
                        "latency_ms": round(latencies[-1], 1), "retrieval_trace": trace,
                        "checks": [{"check": c[0], "pass": c[1], "detail": c[2]} for c in checks]})
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] #{sc['id']:>2} {sc['user']:<9} -> {d.outcome:<24} {d.category or '-':<22} "
              f"{d.priority or '-':<7} {d.article_id or '-':<6} {d.ticket_id or '-':<9} {', '.join(d.flags)}")
        for name, passed, detail in checks:
            if not passed:
                print(f"         x {name} {detail}")

    passed = sum(r["pass"] for r in results)
    print(f"\n{passed}/{len(results)} scenarios passed, {total_checks - failed_checks}/{total_checks} checks passed "
          f"(retrieval: {actual_mode}, LLM: {llm.name})")
    return {"requested": mode, "mode": actual_mode, "results": results, "passed": passed,
            "total_checks": total_checks, "failed_checks": failed_checks, "wrong_articles": wrong_articles,
            "ideal": ideal, "avg_ms": statistics.mean(latencies), "median_ms": statistics.median(latencies),
            "startup_ms": startup_ms, "llm": llm.name}


def comparison(runs: list[dict], scenarios: list[dict]) -> list[str]:
    n = len(scenarios)
    lines = ["| Retrieval | Scenarios passed | Hybrid-ideal answers | Wrong-article count | Avg latency | "
             "Median latency | Startup |",
             "|---|---|---|---|---|---|---|"]
    for r in runs:
        lines.append(f"| {r['mode']} | {r['passed']}/{n} | {r['ideal']}/{n} | {len(r['wrong_articles'])} | "
                     f"{r['avg_ms']:.1f} ms | {r['median_ms']:.1f} ms | {r['startup_ms']:.0f} ms |")
    by_mode = {r["requested"]: {x["id"]: x for x in r["results"]} for r in runs}
    if {"keyword", "hybrid"} <= set(by_mode):
        lines += ["", "| # | Message | Keyword | Hybrid |", "|---|---|---|---|"]
        for sc in scenarios:
            if "expect_keyword" not in sc:
                continue
            k, h = by_mode["keyword"][sc["id"]], by_mode["hybrid"][sc["id"]]
            lines.append(f"| {sc['id']} | {sc['message']} | {k['outcome']}, article {k['article'] or '-'} | "
                         f"{h['outcome']}, article {h['article'] or '-'} |")
    return lines


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", help="SQLite path (default: fresh temporary DB per mode)")
    ap.add_argument("--llm", action="store_true", help="use the configured LLM")
    ap.add_argument("--retrieval", choices=["keyword", "hybrid", "both"], default="both")
    ap.add_argument("--scenarios", default=str(ROOT / "eval" / "scenarios.yaml"))
    ap.add_argument("--out", default="eval_results", help="output file stem in output/ (default eval_results)")
    args = ap.parse_args()
    if args.db and args.retrieval == "both":
        ap.error("--db needs a single --retrieval mode (both modes would write tickets twice)")

    scenarios = yaml.safe_load(Path(args.scenarios).read_text(encoding="utf-8"))["scenarios"]
    modes = ["keyword", "hybrid"] if args.retrieval == "both" else [args.retrieval]
    runs = [run_mode(scenarios, m, args.db, args.llm) for m in modes]

    table = comparison(runs, scenarios)
    print("\n" + "\n".join(table))
    fell_back = any(r["requested"] == "hybrid" and r["mode"] != "hybrid" for r in runs)
    if fell_back:
        print("\nWARNING: hybrid retrieval was requested but the embedding model could not load; "
              "results above are keyword-only.")

    primary = runs[-1]
    out = ROOT / "output"
    out.mkdir(exist_ok=True)
    (out / f"{args.out}.json").write_text(json.dumps(
        {"retrieval": primary["mode"], "results": primary["results"],
         "runs": {r["requested"]: r["results"] for r in runs},
         "comparison": [{k: r[k] for k in ("mode", "passed", "ideal", "wrong_articles", "avg_ms", "median_ms",
                                           "startup_ms")} for r in runs]}, indent=2), encoding="utf-8")
    write_markdown(out / f"{args.out}.md", primary["results"], primary["passed"], primary["total_checks"],
                   primary["failed_checks"], primary["llm"], primary["mode"], table)
    print(f"Wrote {out / (args.out + '.md')}")
    if any(r["passed"] != len(r["results"]) for r in runs):
        return 1
    return 2 if fell_back else 0


def write_markdown(path: Path, results, passed, total_checks, failed_checks, llm_name, retrieval="keyword",
                   table: list[str] | None = None) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"# Evaluation results\n",
             f"Run: {ts} · Retrieval: `{retrieval}` · LLM: `{llm_name}` · **{passed}/{len(results)} scenarios "
             f"passed** · {total_checks - failed_checks}/{total_checks} checks passed\n"]
    if table:
        lines += ["## Retrieval comparison\n"] + table + [
            "", "Latency is per message through the whole pipeline and includes the simulated ticket-API "
            "retry back-off in scenario 9. Startup includes building the vector index.\n"]
    lines += [
             "| # | User | Outcome | Category | Priority | Article | Ticket | Flags | Result |",
             "|---|------|---------|----------|----------|---------|--------|-------|--------|"]
    for r in results:
        lines.append(f"| {r['id']} | {r['user']} | {r['outcome']} | {r['category'] or '-'} | {r['priority'] or '-'} "
                     f"| {r['article'] or '-'} | {r['ticket'] or '-'} | {', '.join(r['flags']) or '-'} "
                     f"| {'✅ PASS' if r['pass'] else '❌ FAIL'} |")
    lines.append("\n## Details\n")
    for r in results:
        lines.append(f"### Scenario {r['id']} - {r['user']}\n")
        lines.append(f"**Message (as stored, masked):** {r['message_masked']}\n")
        lines.append(f"**Why this outcome:** {r['why_expected']}\n")
        lines.append("**Reply:**\n")
        lines.append("> " + r["response"].replace("\n", "\n> ") + "\n")
        lines.append("**Checks:** " + ", ".join(f"{'✅' if c['pass'] else '❌'} {c['check']}" for c in r["checks"]) + "\n")
    path.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
