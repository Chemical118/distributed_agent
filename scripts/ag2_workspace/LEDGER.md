# 세션별 연구 원장과 12시간 보고

호스트에서 실행하는 로컬 도구다. 각 메인은 자기 원장의 요약과 근거만 확인한다. 배정, 에이전트 호출, 원자료 수집, 외부 전송 기능은 없다. 작업을 시작하기 위한 등록 절차도 없다. 다른 연구의 DB와 요약은 열지 않는다. 승인된 교환만 기존 발신함을 통해 보낸다.

| 프로젝트 | 읽어 오는 자료 | 비공개 저장 위치 |
|---|---|---|
| ag_toy | 주제별 요약·자료 목록, 해당 메인과 하위 작업의 사용량 | 작업공간의 `.codex/ag2-ledger/ag_toy/` |
| ag_toy_dist_run | 분산 큐, 결과와 지정된 요약·목록, 해당 메인과 하위 작업의 사용량 | 분산 폴더의 `checkpoints/ag2-ledger/` |

## 설치와 조회

호스트에서 설치기로 사용자 단위를 설치한다. 처음 한 번 전체를 읽고 이후 로그는 새로 추가된 범위 위주로 처리한다. 사용자 단위 이름은 두 프로젝트에서 각각 지정한다. 각 메인은 아래 명령의 세션 이름을 자기 것으로 설정한다.

```bash
cd "$HOME/95_genome_research/distributed_agent"
session=ag_toy
systemctl --user daemon-reload
systemctl --user enable --now "ag2-ledger@$session.timer"
systemctl --user start "ag2-ledger@$session.service"
ledger=scripts/ag2_workspace/ledger.py
python -I -B "$ledger" status "$session"
python -I -B "$ledger" find "$session" CAGE
```

매시 51분 KST에 갱신한다. `latest.md`는 직전 12시간이다. `reports/YYYYMMDD-HHMM.md`는 04시 50분과 16시 50분을 경계로 끝난 직전 구간을 최초 생성 시 고정한다. 명시된 시작을 포함하고 끝은 제외한다. 색인 시점의 누적 자료 수와 구간 통계를 구분한다. 첫 색인에서 과거 자료를 신규 성과로 세지 않는다. 나중에 들어온 정정은 근거를 다음 요약에 덧붙인다. 장시간 꺼져 있었다면 이전 구간 누락도 명시한다. 기존 12시간 메인 요약과 분산 진행 보고, 6시간 교환, 자정 심사를 그대로 유지한다.

자동 선택은 목표 본문이 프로젝트 이름과 공백으로 시작하는 유일한 활성 메인을 기준으로 한다. 모호하면 중지하며, 비활성 상태에서는 이미 확인한 메인만 사용할 수 있다. 수동 갱신은 호스트에서 `python -I -B "$ledger" sync "$session"`으로 한다. 분산 메인에서 호스트 로그를 열 수 없으면 사용자 단위에 수집을 맡긴다. 통계용 DB, 임시 파일, 사용자 로그, 과제 ID와 보고서는 커밋하지 않는다.

## 질문과 자료

1. 처음 시작할 때 `find`나 자기 연구의 기존 기록에서 관련 질문·자료와 보류·음성 결정을 찾는다. 같은 주제를 다시 열 때에는 바뀐 근거를 명시한다. Persistent는 기존 작업 흐름에서 자연스럽게 남기는 README와 결과를 계속 사용한다. 분산은 새 과제에 [질문과 자료 필드](../../src/ag2_research/session.md)를 넣는다.
2. 자동 색인은 본문 전체를 DB로 복제하지 않는다. `index.sqlite3`의 research_topics, research_topic_sources, research_dependencies, research_documents로 원문 위치와 의존 관계를 찾는다. research_datasets와 research_dataset_links는 문헌 언급, 과제 선언, 목록, 증거 연결, 메인 보완을 구별한다. 중복이나 출처가 불명확하면 미상으로 남긴다. 자료를 언급하거나 접근할 수 있다는 사실만으로 분석·학습을 실행했다고 간주하지 않는다.
3. 필요한 경우 해당 세션 원장 디렉터리의 `research_ledger.json`에 주제·자료 메타데이터를 보완한다. 실제 질문과 비교, 자료 용도, 접근·중복·학습 허용 여부, 근거가 바뀔 조건을 기록한다. 공개 메타데이터만 사용한다. [허용 필드와 예제](research_ledger.py)를 참고한다. 신규 기록은 다음 동기화에 반영된다. 예전 문서를 일괄 수정하지 않는다.

## 주요 판단과 검산

같은 결론에 쓰이는 표는 묶어 확인한다. 작은 고정 표에는 선택적으로 아래와 같이 행 수, 복합키 중복, 유한한 수치, 해시를 검사한다. 메모리 사용량은 고유 키 수에 비례한다. 대용량 자료는 기존 분석 엔진의 집계와 비교한다. 분모, 제외·누락, 누출, 독립성, 추정값과 예외는 [독립 검산 절차](../ag2_exchange/DIRECTION.md)에 따른다.

```bash
python -I -B scripts/ag2_workspace/check_bundle.py table.tsv --key group --key split --numeric value --rows 24
python -I -B "$ledger" decision "$session" receipt.json
```

주요 판단을 내리면 메인이 자기 원장에 비공개 JSON을 준비해 두 번째 명령으로 기록한다. 예시는 형식을 설명하기 위한 가상 값이다. 분산 메인은 위 스크립트의 상대경로를 `../../distributed_agent/scripts/ag2_workspace/` 기준으로 바꾼다. 근거는 자기 연구 폴더 안에 있는 변경하지 않을 작은 요약 파일을 지정한다. 새 주제가 아직 색인되지 않았으면 다음 동기화 이후 등록한다.

```json
{
  "id": "decision-01", "topic": "example", "at": "2026-01-01T09:10:00+09:00",
  "data_type": "observational", "result": "negative", "validation": "verified",
  "ag2_comparison": true, "human": true, "independent": false,
  "source_count": 1, "trained": false, "late_error": false,
  "locator": "example/decision.md", "sha256": "replace-with-the-file-digest"
}
```

`id`는 판단마다 고유하고 `topic`은 색인된 주제나 과제 ID다. 같은 질문의 병렬 의견은 원본 ID에 한 번만 기록한다. 결과는 advance, negative, hold, stop 중 하나다. 잠정 보류는 local로 남길 수 있고, 결론은 독립 검산 후 verified로 기록한다. 독립성은 원천·기증자와 AG2 학습 자료 중복 검토를 통과한 외부 실측 검증에만 표시한다. 단순 수신이나 모델 설계에 trained를 표시하지 않는다. source_count는 동일 원천을 합친 실사용 수다. 독립 검토자가 놓친 오류가 뒤늦게 확인되면 late_error에 반영하고 다음 판단에서 영향 범위를 설명한다. 사람 실측 AG2 비교는 검산을 마친 고유 주제 수다. 과거에 판단 기록이 없다면 비교 기준은 미상이다.

## 해석

- 사용량은 로컬 기록의 입력에서 캐시 읽기를 뺀 뒤 출력을 더한다. 캐시 쓰기와 추론 토큰은 별도로 다시 더하지 않는다. 실제 청구 비용은 이 수치만으로 계산할 수 없다. 실패·재시도와 주제별 조회는 [SQL 보기](usage_ledger.py)를 참고한다. 프록시 로그는 읽기 전용으로 대조하며 전체 합계에 더하지 않는다.
- 분산은 등록된 과제 배정을 사용한다. Persistent는 명시된 역할과 모델·시간·동일한 검토 질문을 바탕으로 분류하므로 검산 등 역할별 수치는 추정치다. 메인 직접 분석과 확인할 수 없는 귀속은 분리한다. 각 12시간 보고에서 주요 판단, 음성 결과, 독립성, 미분류·실패와 중복 계산을 보완한다.
- 논문은 [독자별 범위 기록](tools/README.md#독자별-실제-열람-범위)을 사용한다. 각자가 쓸 수 있는 전용 하위 폴더를 0700으로 만든다. 기록은 확인한 출력 범위를 뜻한다. 분석의 적절성이나 문장 이해까지 보증하지 않는다.
