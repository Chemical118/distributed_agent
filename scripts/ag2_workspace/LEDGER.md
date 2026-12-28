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

매시 51분 KST에 갱신한다. `latest.md`는 직전 12시간이다. `reports/YYYYMMDD-HHMM.md`는 04시 50분과 16시 50분을 경계로 끝난 직전 구간을 최초 생성 시 고정한다. 명시된 시작을 포함하고 끝은 제외한다. 색인 시점의 누적 자료 수와 구간 통계를 구분한다. 첫 색인에서 과거 자료를 신규 성과로 세지 않는다. 마감 후 접수한 판단·사용량·역할 재분류가 해당 구간을 바꾸면 같은 디렉터리에 .r001.md, .r002.md 순으로 정정본을 추가한다. 구형 v6 보고서는 v7 최초 실행 때 한 번 재집계한다. reports/INDEX.md에서 구간마다 가장 최근 판본을 선택한다. 원본과 정정본을 합산하지 않는다. 누적 자료 수나 읽기 진척이 바뀐 것만으로는 정정본이 생기지 않는다. 다음 요약에는 관련 정정과 근거를 포함한다. 장시간 꺼져 있었다면 이전 구간 누락도 명시한다. 기존 12시간 메인 요약과 분산 진행 보고, 6시간 교환, 자정 심사를 그대로 유지한다.

자동 선택은 목표 본문이 프로젝트 이름과 공백으로 시작하는 유일한 활성 메인을 기준으로 한다. 모호하면 중지하며, 비활성 상태에서는 이미 확인한 메인만 사용할 수 있다. 수동 갱신은 호스트에서 `python -I -B "$ledger" sync "$session"`으로 한다. 분산 메인에서 호스트 로그를 열 수 없으면 사용자 단위에 수집을 맡긴다. 통계용 DB, 임시 파일, 사용자 로그, 과제 ID와 보고서는 커밋하지 않는다.

## 질문과 자료

1. 처음 시작할 때 `find`나 자기 연구의 기존 기록에서 관련 질문·자료와 보류·음성 결정을 찾는다. 같은 주제를 다시 열 때에는 바뀐 근거를 명시한다. Persistent는 기존 작업 흐름에서 자연스럽게 남기는 README와 결과를 계속 사용한다. 분산은 새 과제에 [질문과 자료 필드](../../src/ag2_research/coordinator.md)를 넣는다.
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
  "activities": ["observation_analysis", "comparison"],
  "locator": "example/decision.md", "sha256": "replace-with-the-file-digest"
}
```

`id`는 판단마다 고유하고 `topic`은 색인된 주제나 과제 ID다. 같은 질문의 병렬 의견은 원본 ID에 한 번만 기록한다. 결과는 advance, negative, hold, stop 중 하나다. 잠정 보류는 local로 남길 수 있고, 결론은 독립 검산 후 verified로 기록한다. 독립성은 원천·기증자와 AG2 학습 자료 중복 검토를 통과한 외부 실측 검증에만 표시한다. 단순 수신이나 모델 설계에 trained를 표시하지 않는다. source_count는 동일 원천을 합친 실사용 수다. 독립 검토자가 놓친 오류가 뒤늦게 확인되면 late_error에 반영하고 다음 판단에서 영향 범위를 설명한다. 사람 실측 AG2 비교는 검산을 마친 고유 주제 수다. 과거에 판단 기록이 없다면 비교 기준은 미상이다.

## 입력 분류와 실제 활동

과제의 data_type은 최초 입력을 기술한다. 판단의 data_type은 판단이 근거로 삼은 자료다. 실제 수행한 활동은 판단 JSON의 선택 필드 activities에 문자열 배열로 적는다. 근거 문서와 체크섬이 일치하는 기록만 집계한다. 기록이 없을 때 추정값을 채우지 않는다.

| 값 | 근거 |
|---|---|
| literature_review | 확인한 논문·원문 범위 |
| db_search | 조사한 보관소·등록 자료 |
| download | 실제 수신과 판본 확인 |
| observation_analysis | 사람 또는 기타 실측값을 분석한 산출물 |
| ag2_prediction_analysis | AG2 예측값에 대한 직접 연산 |
| comparison | AG2 비교 결과와 대조 조건 |
| model_training | 실제 학습 실행과 평가 |
| external_validation | 독립적 외부 검증과 중복 점검 |

기존 판단의 ag2_comparison, trained, independent도 각각 반영한다. 같은 판단 ID에서 활동을 바꾸지 않는다. 근거 파일이 바뀌거나 사라지면 원래 판단을 보존하고 근거 변경·유실 항목에 표시한다. 주제별 단계는 한 구간에서 한 번만 세며 단계별 건수를 합산하지 않는다. 단순한 자료 등록과 문헌 인용은 관측값 분석으로 세지 않는다. 문헌 열람 통계는 누적 수신 범위로서 12시간 판단 수와 구분한다. reader_metrics와 reader_parts에 문서 판본별 확인·중복·미확인 범위를 집계한다. 예전 요청의 길이를 알 수 없으면 미상으로 표시한다.

분산의 task_groups에서 원본 ID를 복원한다. 구형 수동 쌍은 과제 ID 외의 명세가 일치할 때만 합친다. usage_original_model은 원본과 모델별 소비량, usage_task_cost는 개별 과제별 시도 횟수와 비용을 제공한다. 메인과 귀속 불가 사용량은 전체 표에 남긴다. 질문 수는 확인된 동일 문구를 하나로 합친 참고치다.

## 분산 연구의 전 기간 점검

분산 폴더에서 다음 명령을 사용한다. 저장 옵션은 해당 세션의 비공개 원장에 요약과 점검 목록만 기록한다.

    python -I -B ../../distributed_agent/scripts/ag2_workspace/history_review.py --save

각 원본의 현재 상태와 전체 시도의 결과를 따로 대조한다. 정상 완료·음성·완료한 대체 호출·이미 사용된 병렬 결과는 재실행하지 않는다. technical_review는 기술 오류의 원인과 현재 가치, 중복·후속 판단과 이전 권한을 먼저 확인한다. partial은 독립적으로 사용할 수 있는 기존 결과를 검토한다. 제한·보류·미확정은 자동 재개하지 않는다. 이 점검기는 작업을 배정하거나 과거 기록을 수정하지 않는다.

분산 메인은 각 원본의 member_states와 refused_members를 대조한다. legacy_native는 예전 차단·제한으로 저장된 시도의 실제 종료 로그를 확인한 결과다. 접근 대기는 실패에서 제외하고 승인 직후의 재개를 모델 재시도와 구분한다. 기록상 완료된 과제는 근거를 사용하기 전에 실제 산출물을 검증한다. 12시간 보고에 최근 구간과 누적 시도, 미배정 과제와 검토·복구 현황을 나누어 싣는다. 시도 수와 원본 질문 수, 연구 방향에 미친 영향은 따로 설명한다.

## 해석

- 사용량은 로컬 기록의 입력에서 캐시 읽기를 뺀 뒤 출력을 더한다. 캐시 쓰기와 추론 토큰은 별도로 다시 더하지 않는다. 실제 청구 비용은 이 수치만으로 계산할 수 없다. 실패·재시도와 주제별 조회는 [SQL 보기](usage_ledger.py)를 참고한다. 프록시 로그는 읽기 전용으로 대조하며 전체 합계에 더하지 않는다.
- 분산은 등록된 과제 배정을 사용한다. Persistent는 명시된 역할과 모델·시간·동일한 검토 질문을 바탕으로 분류하므로 검산 등 역할별 수치는 추정치다. 메인 직접 분석과 확인할 수 없는 귀속은 분리한다. 각 12시간 보고에서 주요 판단, 음성 결과, 독립성, 미분류·실패와 중복 계산을 보완한다.
- 논문은 [독자별 범위 기록](tools/README.md#독자별-실제-열람-범위)을 사용한다. 각자가 쓸 수 있는 전용 하위 폴더를 0700으로 만든다. 기록은 확인한 출력 범위를 뜻한다. 분석의 적절성이나 문장 이해까지 보증하지 않는다.
