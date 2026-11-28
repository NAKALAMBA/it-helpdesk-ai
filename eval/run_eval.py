"""Run all test scenarios through the real pipeline and print PASS/FAIL per check.

Usage:
    python eval/run_eval.py                       # fresh temp DB, deterministic (no LLM)
    python eval/run_eval.py --db data/helpdesk.db # also populate the dashboard DB
    python eval/run_eval.py --llm                 # use the LLM if configured (non-deterministic phrasing)

Writes output/eval_results.md and output/eval_results.json. Exit code 1 if anything fails.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from helpdesk.assistant import HelpdeskAssistant  # noqa: E402
from helpdesk.llm import NoLLM, build_llm  # noqa: E402
from helpdesk.store import Store  # noqa: E402


def check_scenario(sc: dict, d, store: Store) -> list[tuple[str, bool, str]]:
    checks: list[tuple[str, bool, str]] = []
    exp = sc.get("expect", {})
    fields = {"outcome": d.outcome, "category": d.category, "priority": d.priority,
              "article": d.article_id, "ticket": d.ticket_id}
    for key, actual in fields.items():
        if key in exp:
            checks.append((key, actual == exp[key], f"expected {exp[key]!r}, got {actual!r}"))
    for flag in exp.get("flags", []):
        checks.append((f"flag:{flag}", flag in d.flags, f"flags={d.flags}"))
    reply = d.response.lower()
    for s in sc.get("must_contain", []):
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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", help="SQLite path (default: fresh temporary DB)")
    ap.add_argument("--llm", action="store_true", help="use the configured LLM")
    ap.add_argument("--scenarios", default=str(ROOT / "eval" / "scenarios.yaml"))
    args = ap.parse_args()

    scenarios = yaml.safe_load(Path(args.scenarios).read_text(encoding="utf-8"))["scenarios"]
    db = args.db or str(Path(tempfile.mkdtemp()) / "eval.db")
    store = Store(db)
    llm = build_llm() if args.llm else NoLLM()
    assistant = HelpdeskAssistant(store, llm=llm)

    results, total_checks, failed_checks = [], 0, 0
    for sc in scenarios:
        if sc.get("simulate_ticket_timeout"):
            assistant.ticket_service.fail_after_create = 1
        d = assistant.handle(sc["user"], sc["message"])
        checks = check_scenario(sc, d, store)
        ok = all(c[1] for c in checks)
        total_checks += len(checks)
        failed_checks += sum(1 for c in checks if not c[1])
        results.append({"id": sc["id"], "user": sc["user"], "message_masked": d.message_masked, "pass": ok,
                        "outcome": d.outcome, "category": d.category, "priority": d.priority,
                        "article": d.article_id, "ticket": d.ticket_id, "confidence": d.confidence,
                        "flags": d.flags, "response": d.response, "why_expected": sc.get("why", ""),
                        "checks": [{"check": c[0], "pass": c[1], "detail": c[2]} for c in checks]})
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] #{sc['id']:>2} {sc['user']:<9} -> {d.outcome:<24} {d.category or '-':<22} "
              f"{d.priority or '-':<7} {d.article_id or '-':<6} {d.ticket_id or '-':<9} {', '.join(d.flags)}")
        for name, passed, detail in checks:
            if not passed:
                print(f"         x {name} {detail}")

    passed = sum(r["pass"] for r in results)
    print(f"\n{passed}/{len(results)} scenarios passed, {total_checks - failed_checks}/{total_checks} checks passed "
          f"(LLM: {llm.name})")

    out = ROOT / "output"
    out.mkdir(exist_ok=True)
    (out / "eval_results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    write_markdown(out / "eval_results.md", results, passed, total_checks, failed_checks, llm.name)
    print(f"Wrote {out / 'eval_results.md'}")
    return 0 if passed == len(results) else 1


def write_markdown(path: Path, results, passed, total_checks, failed_checks, llm_name) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"# Evaluation results\n",
             f"Run: {ts} · LLM: `{llm_name}` · **{passed}/{len(results)} scenarios passed** · "
             f"{total_checks - failed_checks}/{total_checks} checks passed\n",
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
