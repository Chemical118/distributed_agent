"""모든 후보와 심사 기록은 이 파일 안에서 만드는 가상 자료다."""

import unittest
from copy import deepcopy
from itertools import product

from reporting import render


KEYS = ("neon", "astra", "fable", "opus")
DAY, SLOT = "2042-07-15", "20420715T0000"


def candidate(owner="ag_toy", **fields):
    return {
        "owner": owner,
        "title": "종이별",
        "question": "별의 색을 구별할 수 있는가",
        "evidence": "가상 색상표",
        "limits": "밤 색상 없음",
        "overlap": "같은 그림 두 장",
        "request": "다른 조명에서도 보이는가",
        "source": "notes/paper.md",
        **fields,
    }


def review(total, **fields):
    scores = []
    for limit in (25, 20, 10, 10, 15, 10, 10):
        value = min(limit, total)
        scores.append(value)
        total -= value
    return {
        "scores": scores,
        "strength": "색이 선명하다",
        "objection": "밝기에 따라 달라진다",
        "test": "조명만 바꾼다",
        "fatal": False,
        "confidence": "medium",
        "revision": "없음",
        **fields,
    }


def stage(**totals):
    return {
        key: {cid: review(values[i]) for cid, values in totals.items() if values[i] is not None}
        for i, key in enumerate(KEYS)
    }


def report(first, second, **kwargs):
    candidates = kwargs.pop("candidates", {"C01": candidate()})
    return render(DAY, SLOT, candidates, [first, second],
                  kwargs.pop("errors", [{}, {}]), kwargs.pop("notices", []), **kwargs)


def summary(text, cid="C01"):
    return next(line for line in text.splitlines() if line.startswith(f"| {cid} · "))


class AggregationTests(unittest.TestCase):
    def test_effective_weights_follow_the_valid_reviewers(self):
        for scores, weights in [
            ([61, 63, 55, 70], "1/3 | 1/3 | 1/6 | 1/6"),
            ([61, 63, 55, None], "1/3 | 1/3 | 1/3 | —"),
            ([None, 63, 55, 70], "— | 1/2 | 1/4 | 1/4"),
            ([61, 63, None, None], "1/2 | 1/2 | — | —"),
            ([None, None, 0, None], "— | — | 1 | —"),
        ]:
            with self.subTest(scores=scores):
                self.assertIn(f"| 계열별 평균 가중치 | {weights} |", report(stage(C01=scores), {}))

    def test_all_round_presence_combinations(self):
        # 위원별 미제출, 1차만, 2차만, 양쪽 제출을 모두 조합한다.
        initial = (0, 33, 67, 92)
        revised = (100, 91, 58, 7)
        for states in product(("none", "first", "second", "both"), repeat=4):
            with self.subTest(states=states):
                first, second, valid = {}, {}, {}
                for key, state, before, after in zip(KEYS, states, initial, revised):
                    if state in ("first", "both"):
                        first[key] = {"C01": review(before)}
                        valid[key] = before if state == "first" else after
                    if state in ("second", "both"):
                        second[key] = {"C01": review(after)}

                # Fable과 Opus가 모두 유효할 때만 Neon과 Astra의 유효표를 두 번씩 센다.
                weighted = list(valid.values())
                if "fable" in valid and "opus" in valid:
                    weighted.extend(valid[k] for k in ("neon", "astra") if k in valid)
                equal = f"{sum(valid.values()) / len(valid):.2f}" if valid else "—"
                family = f"{sum(weighted) / len(weighted):.2f}" if weighted else "—"
                rank = "비교 대상 부족" if valid else "비교 불가"
                text = report(first, second)
                row = summary(text)
                self.assertIn(f"| {len(valid)}/4 | {equal} | {family} | {rank} |", row)
                self.assertEqual("4표 미달" in row, len(valid) < 4)
                self.assertIn(f"1차 반영 {states.count('first')}표", text)
                self.assertIn(f"2차 단독 제외 {states.count('second')}건", text)

    def test_first_round_is_required_for_the_same_candidate(self):
        first = stage(C01=[80, 65, None, None], C02=[None, None, 50, None])
        second = stage(C01=[90, None, 100, None], C02=[None, None, 55, None])
        second["fable"]["C01"]["fatal"] = True
        text = report(first, second, candidates={"C01": candidate(), "C02": candidate("ag_toy_dist_run")})
        row = summary(text)
        self.assertIn("| 2/4 | 77.50 | 77.50 | 1위 → 1위 · 유지 |", row)
        self.assertNotIn("치명적 결함", row)
        self.assertIn("최고 90점 (Neon) · 최저 65점 (Astra)", text)
        self.assertIn("Fable · 2차 단독 평가 제외 (독립 1차 없음)", text)
        self.assertIn("Astra · 1차 반영 (2차 없음)", text)
        self.assertIn("| **90점** (2차) | **65점** (1차) | 2차 단독 제외 | — |", text)
        self.assertIn("| 1/4 | 55.00 | 55.00 | 2위 → 2위 · 유지 |", summary(text, "C02"))

    def test_second_round_admission_is_specific_to_reviewer_and_candidate(self):
        first = stage(C01=[80, None, 30, None], C02=[80, None, 50, None])
        second = stage(C01=[90, 100, None, 60], C02=[None, 65, None, 0])
        second["opus"]["C01"]["fatal"] = True
        second["opus"]["C02"]["fatal"] = True
        text = report(first, second, candidates={"C01": candidate(), "C02": candidate()},
                      joined={"opus": {"C01"}, "astra": ["C02"]})
        self.assertIn("유효 6/8표 · 1차 반영 3표", text)
        self.assertIn("2차 합류 2표", text)
        self.assertIn("2차 단독 제외 2건", text)
        row = summary(text)
        self.assertIn("| 3/4 | 60.00 | 67.50 | 2위 → 1위 · 민감 |", row)
        self.assertIn("Astra 미반영) · 2개 계열 반영", row)
        self.assertIn("치명적 결함 제기 (Opus)", row)
        self.assertIn("최고 90점 (Neon) · 최저 30점 (Fable) · 60점 차이", text)
        other = summary(text, "C02")
        self.assertIn("| 3/4 | 65.00 | 65.00 | 1위 → 2위 · 민감 |", other)
        self.assertIn("Opus 미반영) · 3개 계열 반영", other)
        self.assertNotIn("치명적 결함", other)
        self.assertIn("최고·최저 차이 30점", other)
        self.assertIn("Opus · 2차 단독 평가 제외", text)

    def test_admission_cannot_duplicate_or_replace_an_ordinary_vote(self):
        first = stage(C01=[60, 70, None, None])
        second = stage(C01=[80, None, 90, None])
        text = report(first, second, joined={"fable": {"C01"}})
        self.assertIn("| 3/4 | 80.00 | 80.00 |", summary(text))
        self.assertIn("유효 3/4표 · 1차 반영 1표", text)
        self.assertIn("2차 합류 1표", text)
        self.assertIn("Neon · 2차 반영 · 총점 변화 +20점", text)
        self.assertIn("Astra · 1차 반영 (2차 없음)", text)
        self.assertEqual(text, report(first, second, joined={k: ["C01", "C01"] for k in KEYS}))

    def test_recovered_full_ballots_retain_the_original_error(self):
        text = report(stage(C01=[50,60,70,None]),stage(C01=[51,61,71,81]),
                      joined={"opus":["C01"]},errors=[{"opus":"응답 형식 오류"},{}])
        self.assertIn("심사 완료 (2차 합류로 전원 반영)",text)
        self.assertIn("유효 4/4표",text)
        self.assertIn("2차 합류 1표",text)
        self.assertIn("**1차 Opus** 응답 형식 오류",text)

    def test_no_matching_admission_preserves_legacy_report(self):
        first = stage(C01=[60, 70, 80, None])
        second = stage(C01=[65, 75, 85, 100])
        second["opus"]["C01"]["joined"] = True
        text = report(first, second)
        self.assertIn("2차 단독 제외 1건", text)
        self.assertNotIn("2차 합류", text)
        for joined in (None, {}, {"opus": []}, {"opus": {"C02"}, "neon": {"C01"}}):
            with self.subTest(joined=joined):
                self.assertEqual(text, report(first, second, joined=joined))

    def test_fifteen_point_boundary_and_independent_flags(self):
        for gap in (14, 15, 16):
            for fatal, missing in product((False, True), repeat=2):
                with self.subTest(gap=gap, fatal=fatal, missing=missing):
                    first = stage(C01=[80, 80 + gap, 80, None if missing else 80])
                    first["neon"]["C01"]["fatal"] = fatal
                    row = summary(report(first, {}))
                    self.assertEqual("4표 미달" in row, missing)
                    self.assertEqual("치명적 결함 제기 (Neon)" in row, fatal)
                    self.assertEqual(f"최고·최저 차이 {gap}점" in row, gap >= 15)
                    self.assertEqual("점수 수렴" in row, not (missing or fatal or gap >= 15))

    def test_first_round_objection_history_is_visible(self):
        first = stage(C01=[75] * 4)
        first["opus"]["C01"]["fatal"] = True
        second = stage(C01=[75] * 4)
        second["neon"]["C01"]["fatal"] = True
        text = report(first, second)
        self.assertIn("1차 치명적 결함 제기 (Opus, 2차 미제기)", summary(text))
        self.assertIn("치명적 결함 제기 (Neon)", summary(text))
        self.assertIn("| 치명적 결함 | 없음 → 제기 | 없음 → 없음 | 없음 → 없음 | 제기 → 없음 |", text)

    def test_both_rankings_include_candidates_missing_opus(self):
        first = stage(C01=[90, 90, 50, 50], C02=[72] * 4,
                      C03=[80] * 4, C04=[100, 100, 100, None])
        text = report(first, {}, candidates={f"C0{i}": candidate() for i in range(1, 5)})
        self.assertIn("| 후보 | 제출팀 | 유효표 | 동일 평균 | 계열별 평균 | 순위 민감도 | 판단 유의점 |", text)
        self.assertIn("| 70.00 | 76.67 | 4위 → 3위 · 민감 |", summary(text))
        self.assertIn("| 72.00 | 72.00 | 3위 → 4위 · 민감 |", summary(text, "C02"))
        self.assertIn("2위 → 2위 · 유지", summary(text, "C03"))
        self.assertIn("| 3/4 | 100.00 | 100.00 | 1위 → 1위 · 유지 |", summary(text, "C04"))
        self.assertIn("4표 미달", summary(text, "C04"))

    def test_averaging_present_families_can_reverse_partial_vote_ranks(self):
        # C01은 Neon 90점과 Fable·Opus 평균 45점, C02는 세 계열이 각 한 표다.
        first = stage(C01=[90, None, 30, 60], C02=[80, 65, 50, None])
        text = report(first, {}, candidates={"C01": candidate(), "C02": candidate()})
        self.assertIn("| 3/4 | 60.00 | 67.50 | 2위 → 1위 · 민감 |", summary(text))
        self.assertIn("| 3/4 | 65.00 | 65.00 | 1위 → 2위 · 민감 |", summary(text, "C02"))

    def test_zero_score_counts_but_zero_votes_do_not_supply_a_comparison(self):
        first = stage(C01=[None, None, None, 0])
        text = report(first, {}, candidates={"C01": candidate(), "C02": candidate()})
        self.assertIn("| 1/4 | 0.00 | 0.00 | 비교 대상 부족 |", summary(text))
        self.assertIn("| 0/4 | — | — | 비교 불가 |", summary(text, "C02"))

    def test_ties_have_competition_ranks_and_breaking_them_is_sensitive(self):
        first = stage(C01=[76, 76, 64, 64], C02=[70] * 4, C03=[0] * 4)
        text = report(first, {}, candidates={f"C0{i}": candidate() for i in range(1, 4)})
        self.assertIn("공동 1위 → 1위 · 민감", summary(text))
        self.assertIn("공동 1위 → 2위 · 민감", summary(text, "C02"))
        self.assertIn("| 0.00 | 0.00 | 3위 → 3위 · 유지 |", summary(text, "C03"))

    def test_pairwise_reversal_can_leave_the_numeric_rank_unchanged(self):
        first = stage(C01=[70] * 4, C02=[90, 90, 40, 40], C03=[50, 50, 100, 100])
        text = report(first, {}, candidates={f"C0{i}": candidate() for i in range(1, 4)})
        self.assertIn("2위 → 2위 · 민감 (상대 순서 변경)", summary(text))

    def test_equal_totals_can_hide_disagreement_by_criterion(self):
        first = stage(C01=[60, 60, 60, None])
        second = stage(C01=[None, 60, None, 0])
        second["astra"]["C01"]["scores"] = [20, 20, 10, 5, 3, 2, 0]
        text = report(first, second)
        self.assertIn("반영 총점 모두 60점 · 항목별 최대 원점수 차이 5점 (독창성)", text)
        self.assertIn("항목별 점수도 동일", report(first, {}))


class ReportTests(unittest.TestCase):
    def test_track_labels_do_not_change_scores_or_assign_a_legacy_track(self):
        first = stage(C01=[92, 85, 72, 60], C02=[92, 85, 72, 60])
        candidates = {"C01":candidate(), "C02":candidate("ag_toy_dist_run")}
        legacy = report(first, {}, candidates=candidates)
        for track in ("discovery", "model", "method", "interpretation", "resource"):
            with self.subTest(track=track):
                cards = {**candidates, "C01":candidate(track=track)}
                text = report(first, {}, candidates=cards)
                self.assertIn(f"- **기여 트랙** {track}\n", text)
                self.assertEqual(text.replace(f"- **기여 트랙** {track}\n", ""), legacy)
                self.assertIn("공동 1위", summary(text, "C02"))
        self.assertNotIn("**기여 트랙**", legacy)

    def test_joined_review_shows_missing_first_and_independent_comments(self):
        second = {"neon": {"C01": review(0, confidence="low", strength="색상표가 있다",
                                         objection="두 색이 같다", test="다른 별을 본다",
                                         revision="별도 평가")}}
        text = report({}, second, joined={"neon": {"C01"}})
        self.assertIn("| 1/4 | 0.00 | 0.00 | 비교 대상 부족 |", summary(text))
        self.assertIn("2차 단독 제외 0건", text)
        self.assertIn("| 합계 (100) | — → 0 |", text)
        self.assertIn("| 확신도 | — → 낮음 |", text)
        self.assertIn("| **반영 점수** | **0점** (2차 합류) |", text)
        self.assertIn("#### Neon · 2차 합류", text)
        for phrase in ("색상표가 있다", "두 색이 같다", "다른 별을 본다", "별도 평가"):
            self.assertIn(phrase, text)
        for phrase in ("총점 변화", "2차 변경 이유", "2차 단독 평가는 집계에서 제외합니다"):
            self.assertNotIn(phrase, text)

    def test_empty_day_keeps_notes_and_errors(self):
        text = report({}, {}, candidates={}, errors=[{"neon": "가상 오류"}, {}],
                      notices=["접수 없음"])
        self.assertIn("후보 0건 · 심사 대상 없음", text)
        self.assertIn("접수 없음", text)
        self.assertIn("**1차 Neon** 가상 오류", text)
        self.assertNotIn("후보별 요약", text)

    def test_no_eligible_votes_differs_from_no_candidates(self):
        text = report({}, {"opus": {"C01": review(100)}}, errors=[{"opus": "입력 없음"}, {}])
        self.assertIn("유효표 없음 · 집계 불가 · 후보 1건", text)
        self.assertIn("| 0/4 | — | — | 비교 불가 |", summary(text))
        self.assertIn("2차 단독 제외 1건", text)
        self.assertNotIn("심사 대상 없음", text)
        self.assertIn("접수된 심사가 없습니다", report({}, {}))

    def test_partial_failure_and_intermediate_report(self):
        first = stage(C01=[42, None, 67, 80])
        text = report(first, {}, errors=[{"astra": "가상 중단"}, {"opus": "가상 지연"}],
                      notices=["보류 메모"], final=False)
        self.assertIn("중간본", text)
        self.assertNotIn("최종본", text)
        self.assertIn("일부 실패", text)
        self.assertIn("**1차 Astra** 가상 중단", text)
        self.assertIn("**2차 Opus** 가상 지연", text)
        self.assertIn("보류 메모", text)
        self.assertIn("심사 진행 중", report(first, {}, final=False))
        self.assertIn("일부 누락", report(first, {}))
        self.assertEqual(summary(text), summary(report(first, {})))

    def test_rubric_and_deltas_include_reasons_and_original_comments(self):
        first = stage(C01=[60, 81, 64, 77])
        second = stage(C01=[60, 78, 64, 77])
        second["neon"]["C01"] = review(
            0, scores=[20, 17, 7, 8, 11, 2, 4], confidence="high",
            revision="색상표 재확인", strength="두 색을 구별함",
            objection="흐린 날 자료 부족", test="구름 모형 사용",
        )
        second["astra"]["C01"].update(revision="범위 축소", confidence="low")
        text = report(first, second)
        self.assertIn("심사 완료", text)
        self.assertIn("비교 대상 부족", summary(text))
        expected = [
            "독창성 (25) | 25 → 20", "트랙별 과학적·기술적 파급력 (20) | 20 → 17",
            "실증 근거 (10) | 10 → 7", "독립 검증 가능성 (10) | 5 → 8",
            "경쟁 설명·반증 (15) | 0 → 11", "AG2 기여도 (10) | 0 → 2",
            "일반화 (10) | 0 → 4", "합계 (100) | 60 → 69",
            "확신도 | 보통 → 높음 | 보통 → 낮음",
        ]
        positions = [text.index(item) for item in expected]
        self.assertEqual(positions, sorted(positions))
        for phrase in ("Neon · 2차 반영 · 총점 변화 +9점", "Astra · 2차 반영 · 총점 변화 -3점",
                       "Fable · 2차 반영 · 총점 변화 없음", "색상표 재확인", "범위 축소",
                       "두 색을 구별함", "흐린 날 자료 부족", "구름 모형 사용",
                       "**1차 근거** 색이 선명하다", "**1차 중요 반론** 밝기에 따라 달라진다",
                       "**1차 판별 실험** 조명만 바꾼다"):
            self.assertIn(phrase, text)

    def test_teams_and_provenance_are_preserved_without_side_effects(self):
        candidates = {"C02": candidate("ag_toy_dist_run", title="종이달"), "C01": candidate()}
        rounds = [stage(C01=[64] * 4, C02=[85] * 4), {}]
        args = (DAY, SLOT, candidates, rounds, [{}, {}], ["종이 모형만 제출"])
        saved = deepcopy(args)
        text = render(*args)
        self.assertEqual(args, saved)
        self.assertEqual(text, render(*args))
        self.assertEqual(text, render(DAY, SLOT, dict(reversed(candidates.items())), *args[3:]))
        for phrase in (DAY, SLOT, "최종본", "agy Gemini 4 Neon xhigh", "Codex 6.3 max",
                       "Claude Code 5.2 xhigh", "Claude Code 5.6 xhigh", "두 팀", "연구 방향",
                       *candidates["C01"].values()):
            self.assertIn(phrase, text)
        self.assertLess(text.index("## `ag_toy`"), text.index("### C01"))
        self.assertLess(text.index("### C01"), text.index("## `ag_toy_dist_run`"))
        self.assertLess(text.index("## `ag_toy_dist_run`"), text.index("### C02"))
        self.assertNotIn(";", text)
        self.assertNotIn(":", text.replace("---:", "---"))

    def test_untrusted_text_cannot_insert_markdown_rows_or_headings(self):
        payload = "a|b\\c\r\n## 제목\u2028`코드` *별* _달_ ![그림](주소) <태그> &"
        escaped = r"a\|b\\c \#\# 제목 \`코드\` \*별\* \_달\_ \!\[그림\]\(주소\) &lt;태그&gt; &amp;"
        cid = "C|01"
        c = candidate(**{k: payload for k in candidate() if k != "owner"})
        r = review(40, strength=payload, objection=payload, test=payload, revision=payload)
        text = report({"neon": {cid: review(33)}}, {"neon": {cid: r}}, candidates={cid: c},
                      errors=[{"fable": payload}, {}], notices=[payload, "1. 목록", "- 목록"])
        self.assertIn(r"| C\|01 · " + escaped, text)
        self.assertIn(r"### C\|01 · " + escaped, text)
        self.assertEqual(text.count(escaped), 14)
        self.assertIn(r"- 1\. 목록", text)
        self.assertIn(r"- \- 목록", text)
        for fragment in ("\n## 제목", "<태그>", "![그림]", "`코드`", "a|b"):
            self.assertNotIn(fragment, text)


if __name__ == "__main__":
    unittest.main()
