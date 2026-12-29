# AG2 두 세션 설치와 운영

같은 Linux 사용자 아래 `$HOME/95_genome_research/distributed_agent`에 이 저장소를 둔다. 이 폴더는 설치 원본이다. 운영 상태와 연구 자료는 Git 바깥에 남는다.

| 항목 | 위치 |
|---|---|
| ag_toy · Astra persistent | [루트 지침](AGENTS.md), [실행 목표](goals/ag_toy.txt), [실행 도구](launch_persistent.sh), [검토 설정](review/reviewers.json), [문헌 설정](review/literature.json) |
| ag_toy_dist_run · Astra max | [세션 지침](../../src/ag2_research/coordinator.md), [실행 목표](goals/ag_toy_dist_run.txt), [분산 실행기](../ag2_session.sh), [후보 기준](../../EVIDENCE.md) |
| 배정과 대체 | [사용자 지시와 새 명령 입력](MODEL_ORDERS.md) |
| 독립성과 평가 | [공동 연구 기준](../ag2_exchange/DIRECTION.md), [두 메인의 교환 형식](../ag2_exchange/README.md), [자정 심사](../ag2_exchange/OPERATIONS.md) |
| 논문 열람 | [공통 캐시·표 도구](tools/README.md) |
| 대규모 공개 자료 | [다운로드·보호·정리](DOWNLOADS.md), [발견 경로를 기록하는 초기 노트](SOURCE_TIPS.md) |

## 기존 분산 세션 갱신

1. 기존 원장과 호스트 지침을 백업하고 새 예약만 잠시 보류한다. 기존 메인과 진행 중인 호출을 유지한다. 먼저 [분산 DB 전환](../../AG2.md#migrate-an-existing-run)과 모델 명령 등록을 마친다. v5는 지침 설치가 먼저 되면 예전 검증 사본을 만들 수 없다. v6는 배포 당시 검증한 파일과 정책 해시를 먼저 대조한다. 현재 검사기는 v8이고 역할 프로필은 v7 그대로 사용한다.
2. 기존 dist만 갱신할 때에는 저장소 루트에서 `python -I -B scripts/ag2_workspace/install.py --dist-only`와 같은 명령에 `--check`를 추가한 검사를 사용한다. 공용 설치, persistent 설정 변경, 서비스 재등록은 생략한다. 실제로 변경한 세션에만 지침과 goals 파일의 목표를 전달한다. 이번 변경은 분산 메인만 해당한다. 이미 활성인 목표는 같은 스레드의 목표 본문만 수정하고 예산·상태·사용량을 대조한다. 이미 실행 중인 메인을 재시작하지 않는다.
3. 분산 연구 디렉터리에서 새 정책을 봉인하고 입출력 검사를 수행한다. 별도 실행 중인 보고기를 새 코드로 갱신한다. 새 배정표와 병렬 예약 방식을 확인한 다음 새 예약을 재개한다. 로컬 원장은 [통계와 기록](LEDGER.md)을 따른다.

## 초기 배치

Python 3.11 이상, Git, tmux, bubblewrap, Poppler, lxml, 사용자 systemd, 권한을 갖춘 Codex·Claude Code·agy CLI가 필요하다. 호스트의 CLI 설치 경로와 가상환경이 다르면 배포 전 unit과 실행 파일 위치를 맞춘다. 계정, 개인 VM 설정과 사용량은 로컬에서 별도 관리한다. 로컬 예산을 확인하지 못하면 GPU를 할당하지 않는다. 문헌·원자료·기존 보고서·대화·실제 큐는 포함하지 않는다.

```bash
cd "$HOME/95_genome_research/distributed_agent"
python -I -B scripts/ag2_workspace/install.py
python -I -B scripts/ag2_workspace/install.py --check
scripts/ag2_workspace/launch_persistent.sh check
scripts/ag2_session.sh check
systemctl --user daemon-reload
```

설치기는 루트 지침에 AG2 전용 항목만 추가한다. 기존 계정 한도와 다른 프로젝트 지침, 기존 문헌 도구를 보존한다. v5 원본과 일치하는 전용 항목만 자동 갱신한다. 다른 변경이 있으면 중단하고 차이를 검토한다. 설치만으로 모델이나 타이머를 실행하지 않는다. 지침과 기본 예산은 [비공개 운영 조건을 제거한 배포본](AGENTS.md) 기준이다.

## 두 세션과 서비스

각각 다른 tmux 창에서 실행한다. 기존 연구가 이미 실행 중이면 동일한 세션을 다시 시작하지 않는다. 기존 분산 큐는 먼저 [정책 전환](../../AG2.md)을 확인한다. 재개 시 각 실행기에 `resume`을 사용한다. 실제 ID와 이력은 공개 버전 관리 대상이 아니다.

```bash
scripts/ag2_workspace/launch_persistent.sh start
scripts/ag2_session.sh start "$(git rev-parse HEAD)"
```

두 창에서 전달된 목표와 모델을 확인한다. 자동으로 목표가 등록되지 않는 클라이언트는 각 goals 파일의 내용으로 장기 목표를 설정한다. 기존 연구는 명시적으로 승인된 경우만 이어간다. 분산 메인의 12시간 보고는 표준 실행기의 자식 프로세스다. 수동으로 재개한 경우에만 배포된 `checkpoints/attach_reporter.py`에 메인 PID, 세션 ID, Python 경로를 순서대로 전달한다. 이 보조 도구는 조정자 락을 잡고 지정한 메인이 종료되면 보고기도 닫는다. ag_toy는 지침에 따라 메인이 12시간 요약을 작성한다.

```bash
systemctl --user enable --now ag2-exchange.timer ag2-daily-review.timer ag2-ledger@ag_toy.timer ag2-ledger@ag_toy_dist_run.timer
systemctl --user list-timers ag2-exchange.timer ag2-daily-review.timer ag2-ledger@ag_toy.timer ag2-ledger@ag_toy_dist_run.timer
```

최초 가동 시 놓친 회차가 즉시 실행될 수 있다. 타이머는 호스트 시간대와 별도로 한국 시간에 동작한다.

## 정보 흐름

1. ag_toy는 `.codex/ag2-exchange/ag_toy/`, 분산 메인은 `research/ag2_output_discover_dist/checkpoints/ag2-exchange/`에 승인된 outbox와 다음 날짜 후보만 작성한다. 기존 연구 자료는 공유 대상이 아니다.
2. 매일 00·06·12·18시에 exchange.py가 회차별 두 요약을 history에 고정한다. 각 메인은 wait → read → ack로 수신한다. 같은 묶음과 타 팀의 주장을 독립 검증으로 중복 계산하지 않는다.
3. 자정에는 공유 후 panel.py가 후보를 익명화한다. 별도 `ag2-daily-YYYYMMDD` 세션에서 네 위원이 독립 심사와 재평가를 한다. 누락·거절·2차 합류를 구분하고 유효표로 계열 가중치를 계산한다.
4. 최종본은 `daily_report/MMDD.md`에 게시하고 완료 표시를 전달한다. 각 메인이 read-review → ack-review로 실제로 읽은 결과만 확인한다. 12시간 자체 요약은 별도로 유지한다.

인증값, 클라이언트 전체 설정, 파일 캐시, 개인별 데이터, 기존 연구 결과와 예산 잔액은 설치 원본에 복사하지 않는다. 외부 공개와 제출은 별도 사용자 승인 대상이다.

## 보류와 과거 입력 검사

- 더 배정하지 않기로 결정한 대기 건만 `python -B -m ag2_research hold ID [ID ...] --reason "근거 기록"`으로 전환한다. `status`는 일반 대기와 보류를 나누고 최초 사유와 시각을 보여 준다. 보류는 일괄 배정과 ID 지정 배정에서 모두 빠진다. 실행 중·차단·종료·알 수 없는 ID가 섞이면 배치 전체가 취소된다. 사용자 승인 후 [검토 절차](../../AG2.md#review-without-assigning-work)를 적용한 과제는 이력과 함께 review로 전환된다. 기존 과제가 자동으로 배정되지는 않는다.
- 설치와 새 세션 초기화 또는 업그레이드 뒤 분산 폴더에서 배포본과 설치된 코드, 이전 정책의 체크섬을 확인한다. `python -B checkpoints/audit-policy-v8.py --init-policy`로 정책 목록을 한 번 고정한다. 이후 검사는 `python -B checkpoints/audit-policy-v8.py`를 사용한다. 이전 검사 파일과 해시 목록, 원장에 등록한 입력과 결과는 유지한다. 이전 버전의 세션 지침과 프로필은 업그레이드 사본에서 검사한다. 현재 분산 운영 지침은 편집 가능하며 승인된 변경은 [운영 이력](MODEL_ORDERS.md)에 기록한다. 역할 프로필, 연구 입력, 산출물은 독립적으로 계속 검사한다.
- 과거 입력에 근거가 확인된 정정이 있으면 등록 당시와 일치하는 별도 파일을 먼저 확보한다. 기존 기록을 수정하지 않는다. `checkpoints/input-versions-v5.json`은 해당 참조만 명시한 배열이다. 각 항목에 `references`(과제 ID 또는 해시 목록의 상대경로 배열), `input`(원래 경로), `snapshot`(프로젝트 내 원본 사본 경로), `registered`(원본 SHA-256), `current`(검토한 현재 SHA-256), `reason`을 기록한다. 비공개 호스트 지침과 이 목록은 로컬에서만 관리한다.
- 두 판본의 차이와 대상 참조를 대조한 뒤에만 `python -B checkpoints/audit-policy-v8.py --pin-reviewed SHA256`으로 목록의 검토한 SHA-256을 한 번 등록한다. 전체 검사를 통과해야 등록된다. 이후 일반 검사는 읽기 전용이다. 목록 교체, 등록 사본 유실, 추가 변경, 참조 소실, 다른 과제의 입력·결과 불일치는 계속 오류로 처리한다. 새 변경은 기존 등록값을 바꾸지 않고 별도로 검토한다.
