#!/usr/bin/env python3
"""Render, synchronize, and gate T2-Recovery-EFIs RC hardware test cycles."""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DROPPED_MODELS: list[tuple[str, str]] = [
    ("MacBookAir8,1", "2018 13\" Air (BCM4355)"),
    ("MacBookAir8,2", "2019 13\" Air (BCM4355)"),
    ("MacBookAir9,1", "2020 13\" Air (BCM4377b)"),
    ("MacBookPro15,1", "2018-2019 15\" Polaris (BCM4364)"),
    ("MacBookPro15,2", "2018-2019 13\" 4 TB3 (BCM4364)"),
    ("MacBookPro15,3", "2018-2019 15\" Vega 16/20 (BCM4364)"),
    ("MacBookPro15,4", "2019 13\" 2 TB3 (BCM4377b)"),
    ("MacBookPro16,3", "2020 13\" 2 TB3 (BCM4377b)"),
    ("Macmini8,1", "2018 Mac mini (BCM4364)"),
    ("iMacPro1,1", "2017 iMac Pro 5K Dual-DP (BCM4364B2)"),
]

DROPPED_MODEL_SET = {m[0] for m in DROPPED_MODELS}
DEFAULT_MIN_VERIFIED = 3
IGNORED_LABELS = {"invalid", "duplicate", "wontfix"}

CYCLE_META_RE = re.compile(r"<!--\s*t2recovery-cycle-meta:(\{.*?\})\s*-->")
CYCLE_TITLE_RE = re.compile(r"^Test Cycle:\s*(v[0-9]+\.[0-9]+\.[0-9]+-[0-9A-Za-z.-]+)\s*$")
TAG_RE = re.compile(r"^v([0-9]+\.[0-9]+\.[0-9]+)(?:-[0-9A-Za-z.-]+)?$")


def sanitize_md(text: str, max_len: int = 80) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", text or "").strip()
    cleaned = cleaned.replace("|", "/").replace("`", "'").replace("<", "").replace(">", "")
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3] + "..."
    return cleaned


def base_version_from_tag(tag: str) -> str:
    m = TAG_RE.match((tag or "").strip())
    return m.group(1) if m else ""


def parse_form_sections(body: str) -> dict[str, str]:
    sections: dict[str, str] = {}
    current_key: str | None = None
    buf: list[str] = []
    for line in (body or "").splitlines():
        if line.startswith("### "):
            if current_key is not None:
                sections[current_key] = "\n".join(buf).strip()
            current_key = line[4:].strip().lower()
            buf = []
        elif current_key is not None:
            buf.append(line)
    if current_key is not None:
        sections[current_key] = "\n".join(buf).strip()
    return sections


def normalize_model(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    for model, _ in DROPPED_MODELS:
        if text == model or text.startswith(model + " ") or text.startswith(model + "("):
            return model
    for model, _ in DROPPED_MODELS:
        if model.lower() in text.lower():
            return model
    return sanitize_md(text, 40)


def normalize_outcome(raw: str) -> str:
    lowered = (raw or "").strip().lower()
    if lowered.startswith("fail"):
        return "FAIL"
    if lowered.startswith("partial"):
        return "PARTIAL"
    if lowered.startswith("pass"):
        return "PASS"
    return "UNKNOWN"


def extract_tag_from_text(raw: str) -> str:
    m = re.search(r"\bv[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?\b", raw or "")
    return m.group(0) if m else ""


def extract_cycle_meta(issue: dict[str, Any]) -> dict[str, Any]:
    body = issue.get("body") or ""
    m = CYCLE_META_RE.search(body)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict) and obj.get("tag"):
                return obj
        except json.JSONDecodeError:
            pass
    title = (issue.get("title") or "").strip()
    tm = CYCLE_TITLE_RE.match(title)
    if tm:
        tag = tm.group(1)
        return {
            "tag": tag,
            "version": base_version_from_tag(tag),
            "min_verified": DEFAULT_MIN_VERIFIED,
        }
    return {}


@dataclass
class ParsedReport:
    number: int
    author: str
    tag: str
    model: str
    method: str
    macos_version: str
    outcome: str
    verified: bool
    closed_ignored: bool
    notes: str = ""


def parse_report_issue(issue: dict[str, Any]) -> ParsedReport | None:
    if issue.get("pull_request"):
        return None
    labels = {str(lbl.get("name", "")).lower() for lbl in (issue.get("labels") or []) if isinstance(lbl, dict)}
    if "hardware-test-report" not in labels:
        return None
    closed_ignored = bool(labels & IGNORED_LABELS)

    sections = parse_form_sections(issue.get("body") or "")
    tag = extract_tag_from_text(sections.get("release / rc tag", "") or (issue.get("title") or ""))
    model = normalize_model(sections.get("mac model", ""))
    method = sanitize_md(sections.get("test method", "") or "USB / Recovery", 36)
    macos_version = sanitize_md(sections.get("macos tahoe version / build", ""), 32)
    outcome = normalize_outcome(sections.get("overall result", ""))
    notes = sanitize_md(sections.get("observations / notes", ""), 80)

    return ParsedReport(
        number=int(issue["number"]),
        author=sanitize_md((issue.get("user") or {}).get("login", "unknown"), 32),
        tag=tag,
        model=model,
        method=method,
        macos_version=macos_version,
        outcome=outcome,
        verified="verified-report" in labels,
        closed_ignored=closed_ignored,
        notes=notes,
    )


@dataclass
class Evaluation:
    tag: str
    version: str
    min_verified: int
    matching_reports: list[ParsedReport] = field(default_factory=list)
    verified_pass_models: set[str] = field(default_factory=set)
    unverified_pass_models: set[str] = field(default_factory=set)
    blocking_reports: list[ParsedReport] = field(default_factory=list)
    ready: bool = False


def evaluate_cycle(
    tag: str,
    reports: list[dict[str, Any]],
    *,
    min_verified: int = DEFAULT_MIN_VERIFIED,
) -> Evaluation:
    ev = Evaluation(tag=tag, version=base_version_from_tag(tag), min_verified=min_verified)
    for raw in reports:
        parsed = parse_report_issue(raw)
        if parsed is None or parsed.closed_ignored or parsed.tag != tag:
            continue
        ev.matching_reports.append(parsed)
        if parsed.model in DROPPED_MODEL_SET:
            if parsed.outcome == "PASS":
                if parsed.verified:
                    ev.verified_pass_models.add(parsed.model)
                else:
                    ev.unverified_pass_models.add(parsed.model)
            elif parsed.outcome in ("FAIL", "PARTIAL"):
                ev.blocking_reports.append(parsed)
    ev.ready = (len(ev.verified_pass_models) >= min_verified) and (len(ev.blocking_reports) == 0)
    return ev


def render_cycle_body(repo: str, tag: str, ev: Evaluation, baseline: dict[str, Any] | None = None) -> str:
    meta = {
        "tag": tag,
        "version": ev.version,
        "min_verified": ev.min_verified,
    }
    if baseline and isinstance(baseline.get("source"), dict):
        meta["baseline_tag"] = baseline["source"].get("release_tag", "")
        meta["baseline_commit"] = baseline["source"].get("commit", "")

    status_text = (
        f"READY ({len(ev.verified_pass_models)}/{ev.min_verified} verified dropped T2 models, 0 blockers)"
        if ev.ready
        else f"TESTING ({len(ev.verified_pass_models)}/{ev.min_verified} verified dropped T2 models, {len(ev.blocking_reports)} blocker(s))"
    )

    by_model: dict[str, list[ParsedReport]] = {}
    for rep in ev.matching_reports:
        by_model.setdefault(rep.model, []).append(rep)

    rows = []
    for model, desc in DROPPED_MODELS:
        m_reps = by_model.get(model, [])
        if not m_reps:
            rows.append(f"| `{model}` | {desc} | Pending | - | - |")
            continue
        best = sorted(
            m_reps,
            key=lambda r: (
                0 if r.outcome == "FAIL" else 1 if r.outcome == "PARTIAL" else 2 if r.verified else 3,
                -r.number,
            ),
        )[0]
        badge = f"{best.outcome} (verified)" if best.verified and best.outcome == "PASS" else best.outcome
        refs = ", ".join(f"#{r.number} (@{r.author})" for r in m_reps[:3])
        rows.append(f"| `{model}` | {desc} | {badge} | {best.method} | {refs} |")

    baseline_line = ""
    if meta.get("baseline_tag"):
        baseline_line = f"- **Pinned BridgePatcher baseline:** `{meta['baseline_tag']}` (`{str(meta.get('baseline_commit', ''))[:12]}`)\n"

    lines = [
        f"<!-- t2recovery-cycle-meta:{json.dumps(meta, separators=(',', ':'))} -->",
        f"# Hardware Test Cycle: `{tag}`",
        "",
        f"- **Release:** https://github.com/{repo}/releases/tag/{tag}",
        f"- **Gate Status:** {status_text}",
        baseline_line.rstrip("\n"),
        f"- **Promotion requirement:** At least **{ev.min_verified} distinct dropped T2 models** with maintainer-verified (`verified-report` label) PASS reports and zero unresolved FAIL/PARTIAL reports.",
        "",
        "## How to Test",
        "",
        f"1. Download `T2-Recovery-EFI-<Model>.zip` and `SHA256SUMS.txt` from `{tag}` (or test `Restore-T2-EFI.command --tag {tag}` from macOS Recovery Terminal).",
        "2. Verify SHA-256 checksums, boot your existing macOS Tahoe volume via the recovery EFI (USB drop-in and/or Recovery Terminal restore), and verify desktop boot, graphics, Wi-Fi, and clean restart.",
        f"3. Submit a report using the [Hardware Test Report](https://github.com/{repo}/issues/new?template=hardware_test_report.yml) form targeting `{tag}`.",
        "",
        "## Dropped T2 Model Matrix",
        "",
        "| Model | Notes | Status | Method | Reports |",
        "| :--- | :--- | :--- | :--- | :--- |",
        *rows,
    ]
    return "\n".join(line for line in lines if line is not None) + "\n"


def cmd_render_cycle(args: argparse.Namespace) -> int:
    reports = json.loads(Path(args.reports_json).read_text(encoding="utf-8"))
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8")) if args.baseline else None
    ev = evaluate_cycle(args.tag, reports, min_verified=args.min_verified)
    body = render_cycle_body(args.repo, args.tag, ev, baseline)
    Path(args.out).write_text(body, encoding="utf-8")
    return 0


def cmd_sync_cycles(args: argparse.Namespace) -> int:
    cycles = json.loads(Path(args.cycles_json).read_text(encoding="utf-8"))
    reports = json.loads(Path(args.reports_json).read_text(encoding="utf-8"))
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8")) if args.baseline else None

    plan = []
    for cyc in cycles:
        if cyc.get("pull_request"):
            continue
        meta = extract_cycle_meta(cyc)
        tag = meta.get("tag", "")
        if not tag:
            continue
        if args.tag and tag != args.tag:
            continue
        min_v = int(meta.get("min_verified") or DEFAULT_MIN_VERIFIED)
        ev = evaluate_cycle(tag, reports, min_verified=min_v)
        new_body = render_cycle_body(args.repo, tag, ev, baseline)
        changed = (cyc.get("body") or "").strip() != new_body.strip()
        plan.append(
            {
                "number": cyc["number"],
                "tag": tag,
                "ready": ev.ready,
                "verified_count": len(ev.verified_pass_models),
                "min_verified": min_v,
                "changed": changed,
                "body": new_body,
            }
        )
    Path(args.plan_out).write_text(json.dumps(plan, indent=2), encoding="utf-8")
    return 0


def cmd_check_gate(args: argparse.Namespace) -> int:
    if args.skip:
        print("Hardware test-cycle gate overridden via --skip.")
        return 0

    cycles = json.loads(Path(args.cycles_json).read_text(encoding="utf-8"))
    reports = json.loads(Path(args.reports_json).read_text(encoding="utf-8"))

    matching_tags: list[str] = []
    for cyc in cycles:
        if cyc.get("pull_request"):
            continue
        meta = extract_cycle_meta(cyc)
        tag = meta.get("tag", "")
        if tag and base_version_from_tag(tag) == args.version:
            matching_tags.append(tag)

    if not matching_tags:
        print(f"ERROR: No RC test-cycle tracking issue found for version {args.version}.", file=sys.stderr)
        return 1

    # Check the latest matching RC tag (highest RC lexicographically / numerically).
    latest_tag = sorted(matching_tags)[-1]
    ev = evaluate_cycle(latest_tag, reports, min_verified=args.min_verified)

    summary_lines = [
        f"### Hardware Test-Cycle Gate (`v{args.version}` via `{latest_tag}`)",
        f"- Verified dropped T2 PASS models: `{len(ev.verified_pass_models)}/{ev.min_verified}` ({', '.join(sorted(ev.verified_pass_models)) or 'none'})",
        f"- Unverified PASS models: `{len(ev.unverified_pass_models)}`",
        f"- Unresolved FAIL/PARTIAL reports: `{len(ev.blocking_reports)}`",
        f"- Gate result: `{'PASS' if ev.ready else 'BLOCKED'}`",
    ]
    if args.summary:
        with Path(args.summary).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(summary_lines) + "\n\n")

    print("\n".join(summary_lines))
    if not ev.ready:
        print(
            f"ERROR: Release v{args.version} blocked — require at least {ev.min_verified} distinct "
            f"dropped T2 models with verified PASS reports on {latest_tag} and 0 FAIL/PARTIAL blockers.",
            file=sys.stderr,
        )
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_render = sub.add_parser("render-cycle")
    p_render.add_argument("--repo", required=True)
    p_render.add_argument("--tag", required=True)
    p_render.add_argument("--reports-json", required=True)
    p_render.add_argument("--baseline", default=None)
    p_render.add_argument("--min-verified", type=int, default=DEFAULT_MIN_VERIFIED)
    p_render.add_argument("--out", required=True)

    p_sync = sub.add_parser("sync-cycles")
    p_sync.add_argument("--repo", required=True)
    p_sync.add_argument("--cycles-json", required=True)
    p_sync.add_argument("--reports-json", required=True)
    p_sync.add_argument("--baseline", default=None)
    p_sync.add_argument("--tag", default="")
    p_sync.add_argument("--plan-out", required=True)

    p_gate = sub.add_parser("check-gate")
    p_gate.add_argument("--version", required=True)
    p_gate.add_argument("--cycles-json", required=True)
    p_gate.add_argument("--reports-json", required=True)
    p_gate.add_argument("--min-verified", type=int, default=DEFAULT_MIN_VERIFIED)
    p_gate.add_argument("--summary", default="")
    p_gate.add_argument("--skip", action="store_true")

    args = parser.parse_args()
    if args.command == "render-cycle":
        return cmd_render_cycle(args)
    if args.command == "sync-cycles":
        return cmd_sync_cycles(args)
    if args.command == "check-gate":
        return cmd_check_gate(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
