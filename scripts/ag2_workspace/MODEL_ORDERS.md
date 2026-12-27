# 사용자 모델 배정 이력

적용 시각은 한국 시각이다. 모델 배정에 관련된 명시적 결정만 요약했다. 종료된 작업의 모델, 실패 사유, 결과 파일을 현재 정책으로 다시 쓰지 않는다. 아래 과거 항목은 참고 기록이다. 실행 기준 파일 두 개는 확인한 최종 상태를 각각 한 번 등록한다.

| 시각 | 범위 | 결정 |
|---|---|---|
| 2026-12-22 | ag_toy | 문헌 조사와 심화 읽기에 5.6 모델을 적용하고 방향 패널에 Opus를 사용 |
| 2026-12-23 | ag_toy | 검산에 Opus xhigh, 당시 대체에 Fable high를 지정. 방향 검토 Fable xhigh 지정 |
| 2026-12-25 01시 32분 | ag_toy | 초기 문헌 조사 실패에는 Astra medium, 심화 읽기는 보충표와 자료까지 검토 |
| 2026-12-25 12시 22분 | 분산 | 동시 16개. Fable → Astra xhigh, Opus → Fable high, Sonnet → Fable medium |
| 2026-12-25 13시 | 분산 | Sonnet 5.6과 Fable 사이에 Sonnet 5.5 xhigh 추가 |
| 2026-12-26 00시 15분~02시 02분 | 분산 | 장애 동안 Neon 등으로 임시 변경. 시간대별 요청과 실제 배정은 구분하며 현재 적용하지 않음 |
| 2026-12-26 10시 21분~10시 36분 | 분산 | 가설·종합·반론에 병렬 Opus 추가. 일반 Opus 대체는 Astra high. Sonnet 5.5 xhigh 후 Astra medium |
| 2026-12-26 17시 27분 | 분산 | Fable xhigh 자리를 Astra xhigh로 교체. 병렬 Opus xhigh 유지. 두 경로에 추가 대체 없음 |
| 2026-12-26 18시 55분 | ag_toy | 갱신된 프로젝트 지침과 배정표 적용. 방향 패널 Fable high·Astra max·Opus xhigh, 단독 검산 Opus xhigh 후 Astra high |
| 2026-12-27 | 공통 심사 | 별도 tmux 세션. 1차 거절 뒤 2차에 독립 평가 한 번, 유효표로 가중치 재계산 |
| 2026-12-27 | 양쪽 연구 | 다섯 기여 유형 동등 심사. 모델 변경 명령을 별도로 기록해 이후 배정에 반영 |
| 2026-12-28 01시 09분 | 분산 | D5·6·14에 Fable 5.2 high 추가, D7·8은 Astra·Opus xhigh 병렬. D4·10·11·12·13 추가. 동시 상한 16만 적용 |
| 2026-12-28 | ag_toy | 기존 모델과 자율 위임 유지. 로컬 집계에 모델 호출 없음 |

## 적용 방법

새 지시를 받으면 대상 세션과 역할을 구분하고 아래 형식의 최소 JSON만 새 파일로 작성한다. 메시지 원문, 사용자·세션 식별자, 인증 정보, 작업 내역은 넣지 않는다. 동일 ID의 같은 내용은 중복 적용되지 않는다. 뒤늦은 구버전, 잘못된 역할이나 동일 ID의 다른 내용은 거부된다. 새 ID와 증가하는 한국 시각을 부여해 정정한다. 시각은 지시의 이력이며 예약 시각이 아니다. 등록하면 이후 새 배정부터 적용한다.

- 분산 연구의 [이전 배정](model-orders/user-20261226-1727.json)과 [v6 배정](model-orders/user-20261228-0109.json)은 대기열에서 관리한다. 연구 폴더에서 `python -B -m ag2_research model-order FILE`로 등록하고 `python -B -m ag2_research model-orders`에서 history 및 effective_routes를 확인한다. 개별 역할은 1~3단계의 전체 경로를 지정한다. 병렬 구성원은 서로 다른 모델로 한 단계씩만 지정한다. 생략한 역할은 유지한다. 기존 ticket과 이미 시작한 과제의 대체 요청은 최초 예약 시점의 경로를 유지한다. 모델 공급자 안전·권한 제한은 blocked로 처리한다.
- [D1~15 배정표](../../src/ag2_research/session.md)는 v6 명령 기준이다. `model-orders`의 effective_groups와 effective_routes를 함께 확인한다. 메인이 원본 과제만 등록하고 `claim-group --id ID`로 독립 배정 2~3건을 한 번에 받는다. 각자 한 슬롯을 사용한다. 명령이 직접 모델을 호출하지 않는다. 과거의 [수동 도구](parallel_opus.py)는 그룹 활성화 후 중복 배정을 거부한다.
- ag_toy의 [확인한 상태](model-orders/persistent-20261226-1855.json)는 루트에서 `python -I -B .codex/review/user_orders.py FILE`로 반영한다. 방향 패널의 각 자리는 1개, verification·reading·survey는 기본과 대체 2개를 지정한다. 이력은 `.codex/review/user-model-orders.json`이다. 메인이 다음 배정 전에 reviewers.json과 literature.json을 다시 읽는다.
- 4인 자정 심사는 별도 고정 패널이다. 두 연구의 하위 에이전트 변경으로 교체되지 않는다. 사용자 지시 없이 자정 패널, 예산, 승인 범위, 서비스 계정을 바꾸지 않는다.
- 기존 분산 연구의 전환 전 유효 배정은 로컬 checkpoints/fallback-override.jsonl과 원장으로 대조한다. 명령을 등록할 때 이미 최초 배정을 받은 과제는 대기열의 구형 모델 표시와 실사용 모델이 다를 수 있다. 대기 중인 재시도까지 포함해 이 과제들만 당시 수동 배정과 중단 규칙을 유지하고, 과제 ID별로 중복 호출을 금지한다. 최초 예약이 명령 등록 이후인 과제는 claim이 반환한 배정을 따른다.
