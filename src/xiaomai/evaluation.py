"""Offline evaluation harness for memory recall, skill selection and answers.

A golden set is JSONL: one case per line with a question and expected signals.
Retrieval metrics are deterministic and never call the model or record usage hits;
``with_answers=True`` additionally asks the configured LLM (without tools or session
persistence) and checks expected/forbidden answer terms.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .domain import read_lock
from .errors import EvaluationError
from .paths import InstancePaths
from .util import atomic_write_text, normalize_space, truncate_chars, utc_now, utc_now_compact

if TYPE_CHECKING:
    from .runtime import Runtime

MAX_EVAL_CASES = 1000
METRIC_KEYS = (
    "memory_recall",
    "memory_pass_rate",
    "skill_hit_rate",
    "skill_mrr",
    "answer_pass_rate",
    "overall_pass_rate",
)


@dataclass(frozen=True)
class EvalCase:
    """One golden-set question and its expected retrieval/answer signals."""

    id: str
    question: str
    expected_memory_ids: tuple[str, ...] = ()
    expected_memory_terms: tuple[str, ...] = ()
    expected_skill: str | None = None
    expected_answer_terms: tuple[str, ...] = ()
    forbidden_answer_terms: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any, *, source: str) -> EvalCase:
        if not isinstance(data, dict):
            raise EvaluationError(f"评测用例必须是 JSON 对象：{source}")
        case_id = data.get("id")
        question = data.get("question")
        if not isinstance(case_id, str) or not case_id.strip():
            raise EvaluationError(f"评测用例缺少 id：{source}")
        if not isinstance(question, str) or not question.strip():
            raise EvaluationError(f"评测用例 {case_id.strip()} 缺少 question")
        expected_skill = data.get("expected_skill")
        if expected_skill is not None:
            if not isinstance(expected_skill, str) or not expected_skill.strip():
                raise EvaluationError(f"评测用例 {case_id.strip()} 的 expected_skill 非法")
            expected_skill = expected_skill.strip()
        case = cls(
            id=case_id.strip(),
            question=question.strip(),
            expected_memory_ids=_string_tuple(
                data, "expected_memory_ids", case_id=case_id.strip()
            ),
            expected_memory_terms=_string_tuple(
                data, "expected_memory_terms", case_id=case_id.strip()
            ),
            expected_skill=expected_skill,
            expected_answer_terms=_string_tuple(
                data, "expected_answer_terms", case_id=case_id.strip()
            ),
            forbidden_answer_terms=_string_tuple(
                data, "forbidden_answer_terms", case_id=case_id.strip()
            ),
            tags=_string_tuple(data, "tags", case_id=case_id.strip()),
        )
        has_signal = bool(
            case.expected_memory_ids
            or case.expected_memory_terms
            or case.expected_skill
            or case.expected_answer_terms
        )
        if not has_signal:
            raise EvaluationError(
                f"评测用例 {case.id} 至少需要一项预期：memory_ids/memory_terms/"
                "expected_skill/expected_answer_terms"
            )
        return case


def _string_tuple(data: dict[str, Any], key: str, *, case_id: str) -> tuple[str, ...]:
    raw = data.get(key, [])
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise EvaluationError(f"评测用例 {case_id} 的 {key} 必须是字符串数组")
    return tuple(dict.fromkeys(item.strip() for item in raw if item.strip()))


def load_eval_set(path: Path) -> list[EvalCase]:
    """Parse and validate a JSONL golden set; raise ``EvaluationError`` on bad input."""
    path = Path(path).expanduser()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise EvaluationError(f"无法读取评测集 {path}：{exc}") from exc
    cases: list[EvalCase] = []
    seen: set[str] = set()
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as exc:
            raise EvaluationError(f"评测集第 {line_no} 行不是合法 JSON：{exc.msg}") from exc
        case = EvalCase.from_dict(data, source=f"{path}:{line_no}")
        if case.id in seen:
            raise EvaluationError(f"评测集第 {line_no} 行 id 重复：{case.id}")
        seen.add(case.id)
        cases.append(case)
        if len(cases) > MAX_EVAL_CASES:
            raise EvaluationError(f"评测集最多 {MAX_EVAL_CASES} 条用例")
    if not cases:
        raise EvaluationError(f"评测集为空：{path}")
    return cases


def load_eval_report(path: Path) -> dict[str, Any]:
    """Load a saved evaluation report used as a baseline."""
    path = Path(path).expanduser()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EvaluationError(f"无法读取评测报告 {path}：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("metrics"), dict):
        raise EvaluationError(f"评测报告格式错误：{path}")
    return data


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _answer_question(runtime: Runtime, system_prompt: str, question: str) -> str:
    response = runtime.llm.chat(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": question},
        ],
        temperature=0.0,
        max_tokens=max(runtime.config.llm.max_tokens, 800),
    )
    return response.content.strip()


def _score_memory(case: EvalCase, runtime: Runtime, top_k: int) -> dict[str, Any]:
    matches = runtime.memory.search(case.question, limit=top_k)
    matched_ids = {entry.id for entry in matches}
    haystack = normalize_space(
        "\n".join(f"{entry.text} {' '.join(entry.tags)}" for entry in matches)
    )
    id_hits = sum(1 for entry_id in case.expected_memory_ids if entry_id in matched_ids)
    term_hits = sum(
        1
        for term in case.expected_memory_terms
        if normalize_space(term) and normalize_space(term) in haystack
    )
    expected = len(case.expected_memory_ids) + len(case.expected_memory_terms)
    if expected == 0:
        recall: float | None = None
        passed: bool | None = None
    else:
        recall = round((id_hits + term_hits) / expected, 4)
        passed = id_hits + term_hits == expected
    return {
        "ids": [entry.id for entry in matches],
        "recall": recall,
        "pass": passed,
    }


def _score_skill(case: EvalCase, runtime: Runtime, top_k: int) -> dict[str, Any]:
    names = [skill.name for skill in runtime.skills.search(case.question, limit=top_k)]
    if case.expected_skill is None:
        return {"names": names, "rank": None, "pass": None}
    rank = names.index(case.expected_skill) + 1 if case.expected_skill in names else None
    return {"names": names, "rank": rank, "pass": rank is not None}


def _score_answer(
    case: EvalCase,
    runtime: Runtime,
    system_prompt: str,
    *,
    with_answers: bool,
) -> dict[str, Any]:
    has_expectation = bool(case.expected_answer_terms or case.forbidden_answer_terms)
    if not with_answers or not has_expectation:
        return {"pass": None, "preview": "", "missing": [], "forbidden": []}
    answer = _answer_question(runtime, system_prompt, case.question)
    normalized = normalize_space(answer)
    missing = [
        term
        for term in case.expected_answer_terms
        if normalize_space(term) not in normalized
    ]
    forbidden = [
        term
        for term in case.forbidden_answer_terms
        if normalize_space(term) in normalized
    ]
    return {
        "pass": not missing and not forbidden,
        "preview": truncate_chars(answer, 300),
        "missing": missing,
        "forbidden": forbidden,
    }


def evaluate_runtime(
    runtime: Runtime,
    cases: list[EvalCase],
    *,
    top_k: int = 5,
    with_answers: bool = False,
    set_path: Path | None = None,
) -> dict[str, Any]:
    """Run a golden set against an open runtime; no state is mutated."""
    if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= 10:
        raise EvaluationError("top_k 必须是 1 到 10 的整数")
    if not cases:
        raise EvaluationError("评测集为空")
    system_prompt = runtime.agent.system_prompt(channel="eval")
    results: list[dict[str, Any]] = []
    for case in cases:
        memory = _score_memory(case, runtime, top_k)
        skill = _score_skill(case, runtime, top_k)
        answer = _score_answer(
            case, runtime, system_prompt, with_answers=with_answers
        )
        checks = [
            value
            for value in (memory["pass"], skill["pass"], answer["pass"])
            if value is not None
        ]
        overall = all(checks) if checks else None
        results.append(
            {
                "id": case.id,
                "question": case.question,
                "memory": memory,
                "skill": skill,
                "answer": answer,
                "pass": overall,
            }
        )
    memory_recall = _mean(
        [item["memory"]["recall"] for item in results if item["memory"]["recall"] is not None]
    )
    memory_passes = [
        item["memory"]["pass"] for item in results if item["memory"]["pass"] is not None
    ]
    skill_passes = [
        item["skill"]["pass"] for item in results if item["skill"]["pass"] is not None
    ]
    skill_mrr_values = [
        1.0 / item["skill"]["rank"]
        for item in results
        if item["skill"]["rank"] is not None
    ]
    answer_passes = [
        item["answer"]["pass"] for item in results if item["answer"]["pass"] is not None
    ]
    overall_passes = [item["pass"] for item in results if item["pass"] is not None]
    lock = read_lock(runtime.paths)
    return {
        "meta": {
            "created_at": utc_now(),
            "set": str(set_path) if set_path is not None else None,
            "cases": len(cases),
            "top_k": top_k,
            "with_answers": with_answers,
            "domain": runtime.genome.slug,
            "domain_hash": str(lock.get("domain_hash", "")),
            "model": runtime.config.llm.model,
        },
        "metrics": {
            "memory_recall": memory_recall,
            "memory_pass_rate": _mean([1.0 if item else 0.0 for item in memory_passes]),
            "skill_hit_rate": _mean([1.0 if item else 0.0 for item in skill_passes]),
            "skill_mrr": _mean(skill_mrr_values),
            "answer_pass_rate": _mean([1.0 if item else 0.0 for item in answer_passes]),
            "overall_pass_rate": _mean([1.0 if item else 0.0 for item in overall_passes]),
        },
        "cases": results,
    }


def save_eval_report(
    paths: InstancePaths, report: dict[str, Any], *, output: Path | None = None
) -> Path:
    """Persist an evaluation report; default name is timestamped under evals/."""
    if output is None:
        stamp = utc_now_compact()
        target = paths.evals_dir / f"eval-{stamp}-{secrets.token_hex(2)}.json"
    else:
        target = Path(output).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        atomic_write_text(target, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    except OSError as exc:
        raise EvaluationError(f"无法写入评测报告 {target}：{exc}") from exc
    return target


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def compare_reports(
    current: dict[str, Any], baseline: dict[str, Any]
) -> dict[str, dict[str, float | None]]:
    """Return per-metric current/baseline/delta values for the shared metrics."""
    current_metrics = current.get("metrics", {})
    baseline_metrics = baseline.get("metrics", {})
    comparison: dict[str, dict[str, float | None]] = {}
    for key in METRIC_KEYS:
        cur = current_metrics.get(key) if isinstance(current_metrics, dict) else None
        base = baseline_metrics.get(key) if isinstance(baseline_metrics, dict) else None
        cur_value = _as_float(cur)
        base_value = _as_float(base)
        delta = (
            round(cur_value - base_value, 4)
            if cur_value is not None and base_value is not None
            else None
        )
        comparison[key] = {"current": cur_value, "baseline": base_value, "delta": delta}
    return comparison


def evaluate_gate(
    baseline: dict[str, Any], candidate: dict[str, Any], *, tolerance: float = 0.0
) -> dict[str, Any]:
    """Decide whether a candidate eval report beats a baseline.

    The gate is deliberately conservative: at least one metric must improve and no
    comparable metric may regress. Missing metrics (``None``) are ignored so a
    deterministic retrieval run can still gate memory/skill changes when answer
    metrics are unavailable.
    """
    if tolerance < 0:
        raise EvaluationError("评测门容忍度不能为负数")
    comparison = compare_reports(candidate, baseline)
    improvements: list[str] = []
    regressions: list[str] = []
    epsilon = 1e-9
    for key in METRIC_KEYS:
        delta = comparison[key].get("delta")
        if delta is None:
            continue
        if delta > tolerance + epsilon:
            improvements.append(key)
        elif delta < -tolerance - epsilon:
            regressions.append(key)
    passed = bool(improvements) and not regressions
    if not improvements:
        reason = "没有指标提升"
    elif regressions:
        reason = "指标回退：" + "、".join(regressions)
    else:
        reason = "指标提升：" + "、".join(improvements)
    return {
        "passed": passed,
        "improvements": improvements,
        "regressions": regressions,
        "tolerance": tolerance,
        "comparison": comparison,
        "reason": reason,
    }
