"""Structured findings and human/JSON reporting for the independent regression.

Every failure is tagged with one of three product-facing root-cause classes plus
two suite-internal classes, so a red run can be localised without re-running
anything:

* ``ARTIFACT_COORD``          -- the serialized bytes themselves carry the wrong
                                 absolute grid point / axis / command stream.
* ``CONFIG_ATTRIBUTION``      -- the bytes are internally plausible but belong to
                                 a different per-layer option/extent/convention
                                 than the case declared (option leakage or
                                 mis-attribution between layers).
* ``READBACK_INTERPRETATION`` -- the artifact and the independent wire parse are
                                 consistent, but another interpretation path (the
                                 product decoder witness, or a second protobuf
                                 read port) disagrees about meaning.
* ``HARNESS_READER``          -- the regression's own independent reader/oracle
                                 is at fault (caught by the pb2 cross-check or
                                 the hand-built wire fixture).
* ``ENVIRONMENT``             -- the suite could not run (missing dependency,
                                 bad interpreter, ...).
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import platform
import sys
from typing import Any, Dict, List, Optional


class Class:
    ARTIFACT_COORD = "ARTIFACT_COORD"
    CONFIG_ATTRIBUTION = "CONFIG_ATTRIBUTION"
    READBACK_INTERPRETATION = "READBACK_INTERPRETATION"
    HARNESS_READER = "HARNESS_READER"
    ENVIRONMENT = "ENVIRONMENT"


class Severity:
    FAIL = "FAIL"
    WARN = "WARN"
    INFO = "INFO"


@dataclasses.dataclass
class Finding:
    case_id: str
    check: str
    klass: str
    severity: str = Severity.FAIL
    message: str = ""
    expected: Any = None
    actual: Any = None
    evidence: Dict[str, Any] = dataclasses.field(default_factory=dict)
    hint: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class CaseResult:
    case_id: str
    title: str
    group: str
    status: str = "PASS"  # PASS / FAIL / ERROR / SKIP
    findings: List[Finding] = dataclasses.field(default_factory=list)
    observations: Dict[str, Any] = dataclasses.field(default_factory=dict)
    duration_ms: float = 0.0

    def add(self, finding: Finding) -> None:
        self.findings.append(finding)
        if finding.severity == Severity.FAIL and self.status != "ERROR":
            self.status = "FAIL"

    def fail(
        self,
        check: str,
        klass: str,
        message: str,
        expected: Any = None,
        actual: Any = None,
        evidence: Optional[Dict[str, Any]] = None,
        hint: str = "",
    ) -> Finding:
        finding = Finding(
            case_id=self.case_id,
            check=check,
            klass=klass,
            severity=Severity.FAIL,
            message=message,
            expected=expected,
            actual=actual,
            evidence=evidence or {},
            hint=hint,
        )
        self.add(finding)
        return finding

    def warn(self, check: str, klass: str, message: str, **kwargs: Any) -> Finding:
        finding = Finding(
            case_id=self.case_id, check=check, klass=klass, severity=Severity.WARN, message=message, **kwargs
        )
        self.findings.append(finding)
        return finding

    def info(self, check: str, message: str, **kwargs: Any) -> Finding:
        finding = Finding(
            case_id=self.case_id, check=check, klass="INFO", severity=Severity.INFO, message=message, **kwargs
        )
        self.findings.append(finding)
        return finding

    def to_dict(self) -> Dict[str, Any]:
        return {
            "case_id": self.case_id,
            "title": self.title,
            "group": self.group,
            "status": self.status,
            "duration_ms": round(self.duration_ms, 2),
            "findings": [f.to_dict() for f in self.findings],
            "observations": self.observations,
        }


def environment_info() -> Dict[str, str]:
    info = {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "platform": platform.platform(),
        "cwd": _safe_cwd(),
    }
    try:
        import google.protobuf

        info["protobuf_runtime"] = google.protobuf.__version__
    except Exception:
        info["protobuf_runtime"] = "unavailable"
    try:
        import shapely

        info["shapely"] = shapely.__version__
    except Exception:
        info["shapely"] = "unavailable"
    try:
        import mapbox_vector_tile

        info["mvt_package"] = str(getattr(mapbox_vector_tile, "__file__", "unknown"))
        info["mvt_version"] = getattr(mapbox_vector_tile, "__version__", "unknown")
    except Exception as exc:  # pragma: no cover - environment reporting
        info["mvt_package"] = f"import-failed: {type(exc).__name__}: {exc}"
    return info


def _safe_cwd() -> str:
    import os

    try:
        return os.getcwd()
    except Exception:
        return ""


def build_report(results: List[CaseResult], suite_name: str = "mvt-independent-grid-regression") -> Dict[str, Any]:
    all_findings = [f for r in results for f in r.findings]
    failures = [f for f in all_findings if f.severity == Severity.FAIL]
    by_class: Dict[str, List[str]] = {}
    for f in failures:
        by_class.setdefault(f.klass, []).append(f.case_id)
    passed = sum(1 for r in results if r.status == "PASS")
    failed = sum(1 for r in results if r.status == "FAIL")
    errored = sum(1 for r in results if r.status == "ERROR")
    skipped = sum(1 for r in results if r.status == "SKIP")
    return {
        "suite": suite_name,
        "generated_at_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "environment": environment_info(),
        "summary": {
            "cases": len(results),
            "passed": passed,
            "failed": failed,
            "errored": errored,
            "skipped": skipped,
            "failures": len(failures),
            "warnings": sum(1 for f in all_findings if f.severity == Severity.WARN),
            "exit_code": 1 if failures or errored else 0,
            "failures_by_class": {k: sorted(set(v)) for k, v in sorted(by_class.items())},
        },
        "triage_legend": {
            Class.ARTIFACT_COORD: "Serialized tile coordinates/axis/command stream disagree with the contract.",
            Class.CONFIG_ATTRIBUTION: "Option/layer convention mismatch or per-layer option leakage.",
            Class.READBACK_INTERPRETATION: "Artifact is readable; an interpretation port disagrees.",
            Class.HARNESS_READER: "The regression's own reader/oracle is defective.",
            Class.ENVIRONMENT: "Runtime/dependency problem prevents execution.",
        },
        "cases": [r.to_dict() for r in results],
    }


def render_text(report: Dict[str, Any]) -> str:
    lines: List[str] = []
    bar = "=" * 78
    thin = "-" * 78
    lines.append(bar)
    lines.append(f" MVT INDEPENDENT GRID REGRESSION  ::  {report['suite']}")
    lines.append(f" generated {report['generated_at_utc']}")
    env = report["environment"]
    lines.append(
        f" python {env.get('python')} | protobuf {env.get('protobuf_runtime')} | "
        f" shapely {env.get('shapely')}"
    )
    lines.append(f" mvt: {env.get('mvt_package')}")
    lines.append(bar)
    s = report["summary"]
    lines.append(
        f" cases={s['cases']} passed={s['passed']} failed={s['failed']} "
        f" errored={s['errored']} skipped={s['skipped']} "
        f" findings={s['failures']} fail-classes={s['failures_by_class']}"
    )
    lines.append(thin)

    for case in report["cases"]:
        mark = {"PASS": "PASS ", "FAIL": "FAIL ", "ERROR": "ERROR", "SKIP": "SKIP "}.get(
            case["status"], case["status"]
        )
        lines.append(f"[{mark}] {case['case_id']}  — {case['title']} ({case['group']})")
        for finding in case["findings"]:
            if finding["severity"] == "INFO":
                lines.append(f"    i  [{finding['check']}] {finding['message']}")
                continue
            icon = "!!" if finding["severity"] == "FAIL" else "??"
            lines.append(
                f"    {icon} [{finding['klass']}] {finding['check']}: {finding['message']}"
            )
            if finding.get("expected") is not None or finding.get("actual") is not None:
                lines.append(f"       expected: {_short(finding.get('expected'))}")
                lines.append(f"       actual  : {_short(finding.get('actual'))}")
            ev = finding.get("evidence") or {}
            for key, value in ev.items():
                lines.append(f"       evidence.{key} = {_short(value)}")
            if finding.get("hint"):
                lines.append(f"       hint: {finding['hint']}")
        obs = case.get("observations") or {}
        if obs.get("wire_summary"):
            lines.append(f"    · wire: {_short(obs['wire_summary'])}")

    lines.append(bar)
    lines.append(" ROOT-CAUSE TRIAGE")
    if not s["failures_by_class"]:
        lines.append("  No failures: every layer's absolute grid, axis and degeneracy convention")
        lines.append("  was confirmed through the independent protobuf read port.")
    else:
        legend = report["triage_legend"]
        for klass, ids in s["failures_by_class"].items():
            lines.append(f"  * {klass}: {', '.join(ids)}")
            lines.append(f"      -> {legend.get(klass, '')}")
    lines.append(bar)
    return "\n".join(lines)


def _short(value: Any, limit: int = 220) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str) if not isinstance(value, str) else value
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def write_json(report: Dict[str, Any], path: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, default=str)
        handle.write("\n")
