"""주어진 두 차례의 심사 기록으로 한국어 Markdown 보고서를 만든다."""

import re
from dataclasses import dataclass
from fractions import Fraction

from submission import RUBRIC as _RUBRIC


_REVIEWERS = {
    "neon": ("Neon", "agy Gemini 4 Neon xhigh"),
    "astra": ("Astra", "Codex 6.3 max"),
    "fable": ("Fable", "Claude Code 5.2 xhigh"),
    "opus": ("Opus", "Claude Code 5.6 xhigh"),
}
_FAMILIES = (("neon",), ("astra",), ("fable", "opus"))
_TEAMS = ("ag_toy", "ag_toy_dist_run")
_CONFIDENCE = {"high": "높음", "medium": "보통", "low": "낮음"}
_ESCAPES = str.maketrans({
    **{ch: "\\" + ch for ch in r"\`*_{}[]()#+!|~=^$:@"},
    "&": "&amp;", "<": "&lt;", ">": "&gt;",
})


def _md(value: str) -> str:
    """한 줄짜리 일반 텍스트로 제한한다. 표와 목록에서도 같은 규칙을 쓴다."""
    text = " ".join(value.split()).translate(_ESCAPES)
    if text.startswith("-"):
        text = "\\" + text
    return re.sub(r"(?i)(^\d{1,9}|\bwww)\.", r"\1\\.", text) or "—"


def _names(keys):
    return "·".join(_REVIEWERS[k][0] for k in keys)


def _total(review):
    return sum(review["scores"])


@dataclass(frozen=True)
class _Tally:
    first: dict[str, dict]
    second: dict[str, dict]
    counted: dict[str, dict]
    totals: dict[str, int]
    equal: Fraction | None
    family: Fraction | None
    family_count: int
    weights: dict[str, Fraction]

    @property
    def joined(self):
        return self.counted.keys() - self.first.keys()

    @property
    def spread(self):
        values = self.totals.values()
        return max(values) - min(values) if len(values) >= 2 else None

    def cautions(self):
        flags = []
        if len(self.counted) < 4:
            missing = _names(k for k in _REVIEWERS if k not in self.counted)
            flags.append(f"4표 미달 ({missing} 미반영) · {self.family_count}개 계열 반영")
        fatal = _names(k for k, review in self.counted.items() if review["fatal"])
        if fatal:
            flags.append(f"치명적 결함 제기 ({fatal})")
        previous = _names(k for k, review in self.first.items()
                          if review["fatal"] and not self.counted[k]["fatal"])
        if previous:
            flags.append(f"1차 치명적 결함 제기 ({previous}, 2차 미제기)")
        if self.spread is not None and self.spread >= 15:
            flags.append(f"최고·최저 차이 {self.spread}점")
        return " · ".join(flags) or "점수 수렴"


def _tally(cid, rounds, joined):
    first, second = (
        {k: stage[k][cid] for k in _REVIEWERS if cid in stage.get(k, {})}
        for stage in rounds
    )
    # 1차가 없으면 이 위원과 후보에 대해 합류가 확인된 2차만 반영한다.
    counted = {
        k: second[k] if k in second else first[k]
        for k in _REVIEWERS
        if k in first or (k in second and cid in joined.get(k, ()))
    }
    totals = {k: _total(review) for k, review in counted.items()}
    equal = Fraction(sum(totals.values()), len(totals)) if totals else None
    # Give each represented family one share, even if only one Claude voted.
    groups = [[key for key in group if key in totals] for group in _FAMILIES]
    present = [group for group in groups if group]
    weights = {k: Fraction(1, len(present) * len(group)) for group in present for k in group}
    family = sum(totals[k] * weight for k, weight in weights.items()) if weights else None
    return _Tally(first, second, counted, totals, equal, family, len(present), weights)


def _mean(value):
    return "—" if value is None else f"{float(value):.2f}"


def _sensitivity(tallies):
    """두 집계의 비교 집단을 맞추고 동점 및 상대 순서의 변화도 감지한다."""
    eligible = {cid: t for cid, t in tallies.items() if t.counted}
    if len(eligible) < 2:
        return {cid: "비교 대상 부족" for cid in eligible}

    def standing(scores, cid):
        above = {k for k, score in scores.items() if score > scores[cid]}
        tied = {k for k, score in scores.items() if score == scores[cid]}
        label = ("공동 " if len(tied) > 1 else "") + f"{len(above) + 1}위"
        return label, (above, tied)

    equal = {cid: t.equal for cid, t in eligible.items()}
    family = {cid: t.family for cid, t in eligible.items()}
    labels = {}
    for cid in eligible:
        before, a = standing(equal, cid)
        after, b = standing(family, cid)
        change = "민감" if a != b else "유지"
        if a != b and before == after:
            change += " (상대 순서 변경)"
        labels[cid] = f"{before} → {after} · {change}"
    return labels


def _status(tallies, errors, final, joined_count):
    n = len(tallies)
    if not n:
        return "후보 0건 · 심사 대상 없음"
    votes = sum(len(t.counted) for t in tallies.values())
    fallback = sum(len(t.first.keys() - t.second.keys()) for t in tallies.values())
    excluded = sum(len(t.second.keys() - t.counted.keys()) for t in tallies.values())
    if not votes:
        state = "유효표 없음 · 집계 불가"
    elif final and joined_count and votes == 4 * n and not fallback and not errors[1]:
        state = "심사 완료 (2차 합류로 전원 반영)"
    elif any(errors):
        state = "일부 실패"
    elif votes < 4 * n or fallback:
        state = "일부 누락" if final else "심사 진행 중"
    else:
        state = "심사 완료" if final else "잠정 집계"
    joins = f"2차 합류 {joined_count}표 · " if joined_count else ""
    return (f"{state} · 후보 {n}건 · 유효 {votes}/{4 * n}표 · "
            f"1차 반영 {fallback}표 · {joins}2차 단독 제외 {excluded}건")


def _summary(tallies, candidates):
    sensitivity = _sensitivity(tallies)
    yield "## 후보별 요약"
    yield ""
    yield "| 후보 | 제출팀 | 유효표 | 동일 평균 | 계열별 평균 | 순위 민감도 | 판단 유의점 |"
    yield "| --- | --- | ---: | ---: | ---: | --- | --- |"
    for cid, t in tallies.items():
        c = candidates[cid]
        owner = c["owner"]
        team = f"`{owner}`" if owner in _TEAMS else _md(owner)
        yield (f"| {_md(cid)} · {_md(c['title'])} | {team} | {len(t.counted)}/4 "
               f"| {_mean(t.equal)} | {_mean(t.family)} | {sensitivity.get(cid, '비교 불가')} "
               f"| {t.cautions()} |")
    yield ""
    yield ("- 동일 평균은 유효표를 한 표씩 반영합니다. 계열별 평균은 Neon, Astra, Claude의 "
           "계열별 점수에 같은 가중치를 줍니다. Claude는 Fable과 Opus 중 유효한 점수의 평균입니다.")
    yield ("- 후보별로 유효표가 있는 계열만 반영합니다. 한 표라도 있으면 두 평균과 순위를 다시 계산하고 "
           "유효표가 없는 후보는 순위에서 제외합니다.")
    yield ("- 동일 평균 순위 → 계열별 평균 순위를 비교합니다. "
           "다른 후보와의 순서나 동점 관계가 바뀌면 민감으로 표시합니다.")
    if len({frozenset(t.counted) for t in tallies.values() if t.counted}) > 1:
        yield "- 후보마다 참여 위원이 다릅니다. 위원 구성 차이도 순위에 영향을 줄 수 있습니다."
    yield "- 4표 미달, 치명적 결함 제기, 최고·최저 차이 15점 이상은 각각 표시합니다."
    yield "- 점수로 연구 방향을 자동 변경하지 않습니다. 두 팀이 근거와 반론을 검토해 다음 실험을 결정합니다."
    yield ""


def _disagreement(t):
    if t.spread is None:
        return "유효표가 2표 미만이라 비교할 수 없습니다."

    def extreme(fn):
        score = fn(t.totals.values())
        names = _names(k for k, value in t.totals.items() if value == score)
        return f"{score}점 ({names})"

    if t.spread:
        totals = f"최고 {extreme(max)} · 최저 {extreme(min)} · {t.spread}점 차이"
    else:
        totals = f"반영 총점 모두 {next(iter(t.totals.values()))}점"
    columns = zip(*(review["scores"] for review in t.counted.values()))
    gaps = [max(scores) - min(scores) for scores in columns]
    largest = max(gaps)
    if not largest:
        return totals + " · 항목별 점수도 동일"
    names = "·".join(name for (name, _), gap in zip(_RUBRIC, gaps) if gap == largest)
    return f"{totals} · 항목별 최대 원점수 차이 {largest}점 ({names})"


def _score_table(t):
    def row(label, cells):
        return f"| {label} | " + " | ".join(cells) + " |"

    def pair(key, read):
        return " → ".join(str(read(stage[key])) if key in stage else "—"
                          for stage in (t.first, t.second))

    def counted(key):
        if key not in t.counted:
            return "2차 단독 제외" if key in t.second else "—"
        if key in t.joined:
            stage = "2차 합류"
        else:
            stage = "2차" if key in t.second else "1차"
        return f"**{t.totals[key]}점** ({stage})"

    yield row("원점수 (1차 → 2차)", (v[0] for v in _REVIEWERS.values()))
    yield row("---", ["---:"] * 4)
    for i, (name, weight) in enumerate(_RUBRIC):
        yield row(f"{name} ({weight})", (pair(k, lambda r: r["scores"][i]) for k in _REVIEWERS))
    yield row("합계 (100)", (pair(k, _total) for k in _REVIEWERS))
    yield row("확신도", (pair(k, lambda r: _CONFIDENCE[r["confidence"]]) for k in _REVIEWERS))
    yield row("치명적 결함", (pair(k, lambda r: "제기" if r["fatal"] else "없음") for k in _REVIEWERS))
    yield row("**반영 점수**", (counted(k) for k in _REVIEWERS))
    yield row("계열별 평균 가중치", (str(t.weights.get(k, "—")) for k in _REVIEWERS))
    yield ""


def _comments(t, key):
    first, second = t.first.get(key), t.second.get(key)
    if first is None and second is None:
        return
    if key in t.joined:
        note = "2차 합류 (1차 없음 · 독립 평가)"
    elif first is None:
        note = "2차 단독 평가 제외 (독립 1차 없음)"
    elif second is None:
        note = "1차 반영 (2차 없음)"
    else:
        delta = _total(second) - _total(first)
        note = f"2차 반영 · 총점 변화 {delta:+d}점" if delta else "2차 반영 · 총점 변화 없음"
    yield f"#### {_REVIEWERS[key][0]} · {note}"
    yield ""
    if second is not None and "revision" in second:
        label = "독립 평가 메모" if key in t.joined else "2차 변경 이유"
        yield f"- **{label}** {_md(second['revision'])}"
    latest = second if second is not None else first
    for field, label in (("strength", "근거"), ("objection", "중요 반론"), ("test", "판별 실험")):
        yield f"- **{label}** {_md(latest[field])}"
        if first is not None and second is not None and first[field] != second[field]:
            yield f"  - **1차 {label}** {_md(first[field])}"
    yield ""


def _detail(cid, candidate, t):
    yield f"### {_md(cid)} · {_md(candidate['title'])}"
    yield ""
    if "track" in candidate:
        yield f"- **기여 트랙** {_md(candidate['track'])}"
    for field, label in (("question", "연구 질문"), ("evidence", "공개 근거"),
                         ("limits", "한계"), ("overlap", "출처 중복"),
                         ("source", "원자료 위치"), ("request", "후속 질문")):
        yield f"- **{label}** {_md(candidate[field])}"
    yield ""
    yield f"**이견** {_disagreement(t)}"
    yield ""
    if not t.first and not t.second:
        yield "접수된 심사가 없습니다."
        yield ""
        return
    yield from _score_table(t)
    for key in _REVIEWERS:
        yield from _comments(t, key)


def render(day, slot, candidates, rounds, errors, notices, *, final=True, joined=None) -> str:
    """joined는 위원별로 2차 독립 평가 합류가 확인된 후보 ID 모음이다. final은 보고 단계만 바꾼다."""
    joined = joined or {}
    tallies = {cid: _tally(cid, rounds, joined) for cid in sorted(candidates)}
    joined_count = sum(len(t.joined) for t in tallies.values())
    lines = [
        f"# AG2 독립 심사 보고서 · {_md(day)}",
        "",
        f"**{'최종본' if final else '중간본'}** · 공유 시각 {_md(slot)} (한국 시간)",
        "",
        f"**심사 상태** {_status(tallies, errors, final, joined_count)}",
        "",
    ]
    if notices:
        lines.extend(["## 운영·제출 메모", ""])
        lines.extend(f"- {_md(note)}" for note in notices)
        lines.append("")
    if any(errors):
        lines.extend(["## 심사 오류", ""])
        for stage, failures in enumerate(errors, 1):
            for key, (name, _) in _REVIEWERS.items():
                if key in failures:
                    lines.append(f"- **{stage}차 {name}** {_md(failures[key])}")
        lines.append("")
    if not tallies:
        return "\n".join(lines)

    lines.extend(_summary(tallies, candidates))
    lines.extend([
        "## 심사위원과 반영 기준",
        "",
        "AG2를 공통 연구 축으로 다섯 트랙을 동등하게 평가합니다. 트랙을 생략하면 제안 내용에 따라 판단합니다. "
        "실증 근거와 독립 검증 가능성은 각각 최대 10점입니다. AG2가 도움이 되지 않는 조건을 밝히는 연구도 인정합니다.",
        "",
    ])
    lines.extend(f"- **{name}** {model}" for name, model in _REVIEWERS.values())
    rule = "2차가 없으면 1차를 쓰고 2차 단독 평가는 집계에서 제외합니다."
    if joined_count:
        rule = ("2차가 없으면 1차를 씁니다. 1차가 없는 경우에는 해당 후보에 대해 2차 합류가 승인된 "
                "위원이 다른 위원의 점수를 보지 않고 제출한 독립 평가만 반영합니다.")
    lines.extend([
        "",
        "후보별로 독립 1차가 있는 위원의 2차를 우선 반영합니다. "
        f"{rule} "
        "원점수 표는 1차 → 2차 순서이며 —는 값이 없다는 뜻입니다.",
        "",
    ])
    for team in _TEAMS:
        lines.extend([f"## `{team}` · 다음 판단", ""])
        ids = [cid for cid in tallies if candidates[cid]["owner"] == team]
        if not ids:
            lines.extend(["제출 후보가 없습니다.", ""])
        for cid in ids:
            lines.extend(_detail(cid, candidates[cid], tallies[cid]))
    return "\n".join(lines)
