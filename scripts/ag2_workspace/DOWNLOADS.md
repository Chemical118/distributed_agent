# 공개 다운로드 저장소

[공동 연구 기준](../ag2_exchange/DIRECTION.md)과 [공개 자료 접근 절차](../ag2_exchange/DATA_ACCESS.md)를 따른다. 두 세션이 독립적으로 선정한 동일한 공개 원본은 한 번만 내려받는다. 원본을 여러 번 활용해도 새로운 독립 표본으로 세지 않는다.

## 설치와 위치

호스트에서 Python 3.11 이상과 requests, Linux 사용자 systemd와 fallocate가 있는 환경으로 `scripts/ag2_workspace/install_downloads.sh`를 실행한다. 기존 자료를 이동하지 않으며 활성 연구 세션을 재시작하지 않는다. 공용 원본은 프로젝트의 `shared_data`가 가리키는 `/home/사용자/95_genome_research/shared_data`에 둔다.

| 범위 | 파일 | 목록과 관리 정보 |
|---|---|---|
| 공용 | `shared_data/public/` | `shared_data/catalog.sqlite3` |
| ag_toy | 기존 `research/ag2_output_discovery/data/`와 그 아래의 신규 `downloads/` | 해당 data 폴더의 `.downloads/catalog.sqlite3` |
| ag_toy_dist_run | 기존 `research/ag2_output_discover_dist/data/`와 그 아래의 신규 `downloads/` | 해당 data 폴더의 `.downloads/catalog.sqlite3` |

각 DB는 해당 범위의 다운로드, 보호 상태와 사용·정리 이력을 관리한다. 기존 미등록 파일도 매일 점검한다. 두 세션이 같은 운영체제 계정을 사용하므로 전용 DB는 운영상 분리이며 별도의 보안 경계는 아니다. 다른 연구의 목록이나 선택 내역을 조회하지 않는다.

## 사용 방법

Persistent는 작업공간 루트에서, Dist는 자기 연구 폴더에서 다음과 같이 설정한다.

```bash
# Persistent
tool=distributed_agent/scripts/ag2_workspace/downloads.py
session=ag_toy
# Dist에서 사용할 때에는 대신 다음 두 값을 쓴다.
# tool=../../distributed_agent/scripts/ag2_workspace/downloads.py
# session=ag_toy_dist_run
```

공용으로 재사용 가능한 공개 원본의 고정 HTTPS 주소와 공개 판본을 쓴다. 두 세션의 주소와 판본 표시가 같아야 중복 수신을 방지할 수 있다. 서명 주소, 인증 정보, 기관 승인 자료, 미개봉 검증 자료는 등록하지 않는다. 아래 변수에 확인된 값을 대입한다.

```bash
# 공식 SHA-256이 없으면 --sha256 옵션을 생략한다.
python -I -B "$tool" fetch "$session" "$url" --version "$version" --sha256 "$sha" --pin
# 응답의 key를 사용한다. 모든 의존 관계가 끝날 때까지 보호한다.
python -I -B "$tool" pin "$session" "$key"
python -I -B "$tool" use "$session" "$key"
python -I -B "$tool" unpin "$session" "$key"
python -I -B "$tool" stats "$session"
```

- 공개 원본을 한 세션에서만 보관할 때는 각 명령에 `--private`를 붙인다. 가공과 학습은 전용 폴더에서 수행한다. 공용 파일을 수정하거나 덮어쓰지 않는다.
- 같은 주소와 판본은 잠금으로 직렬화한다. 수신 파일의 크기와 SHA-256을 검사한 후 읽기 전용으로 공개한다. 재사용 시 같은 fetch 명령은 저장된 체크섬을 대조한다. use는 파일 식별 정보와 사용 시각을 확인한다.
- 신규 수신은 총 크기가 알려져 있어야 하며 대상 볼륨에 20 GiB를 남긴다. 응답이 중단됐을 때 같은 명령으로 다시 요청하면 서버가 지원하는 경우 판본을 확인하며 이어받는다. 인증·접근·전송 한도 문제는 해당 세션의 공식 절차를 따른다.
- 고정 입력이나 장기 검증에는 원본을 보호하고 필요한 판본을 전용 폴더에 별도 보존한다. 보호 해제는 세션별이며 다른 세션의 보호에는 영향이 없다. 같은 세션 내 여러 작업이 쓴다면 모두 끝난 뒤 해제한다.

## 보관이 필요한 경로 표시

1. Persistent 메인은 작업공간의 `research/ag2_output_discovery/downloads-protect.tsv`를, Dist 메인은 자기 연구 폴더의 `checkpoints/downloads-protect.tsv`를 관리한다. 헤더는 `path`와 `reason`을 탭 하나로 구분한다. 각 행에는 자기 data 폴더 기준 상대경로와 보관 사유를 적는다. 폴더는 하위 전체를 보호한다. 와일드카드와 절대경로는 허용하지 않는다.
2. 기존 목록은 필요한 항목만 갱신한다. 같은 폴더에 임시 파일을 쓴 후 한 번에 교체한다. 보호할 항목이 없으면 헤더만 둔다. 신규 설치 시 목록을 먼저 준비한다. 목록이 없거나 형식이 잘못됐으면 해당 파일을 복구하고 점검을 재개한다. 표시가 사라졌다고 기존 파일을 일괄 해제하지 않는다.
3. 사용·예약·검증 중인 자료, 고비용 중간 결과, 제한·봉인 자료, 직접 고정한 입력과 복구 불가능한 자료를 보호한다. 신규 등록분에는 위의 pin을 사용한다. 같은 경로를 여러 작업이 사용하면 마지막 의존성이 끝나는 시점에만 목록이나 pin에서 해제한다. 상시 보호를 파일명 인용 여부만으로 결정하지 않는다.
4. 출처 원장과 코드, 논문, 모델, AG2 출력, 결과는 계속 보존한다. 일반 파일명으로 저장된 고유 자료는 정확한 경로를 명시한다. 세션 간 자료를 이동하거나 다른 세션의 보호 목록을 수정하지 않는다.

## 자동 점검과 복구

호스트의 `ag2-downloads.timer`가 매일 한국 시각 03시 35분에 실행한다. 48시간은 마지막 접근·수정·상태 변경과 사용 기록 중 가장 최근 시각부터 센다. 보호 표시나 파일 사용 중에는 삭제하지 않는다. 검사 중 파일이나 목록이 바뀌면 해당 정리를 중지한다. 미사용 기간을 넘겨도 복구 근거가 충분하지 않으면 유지한다.

- 매일 각 전용 data 폴더를 링크 추적 없이 점검한다. 등록한 파일 외에도 주제별 sources와 다운로드 목록의 TSV·CSV·JSON, 원본에 붙은 URL 및 체크섬 기록을 사용한다. 같은 연구 범위에서 주소·파일명·크기·SHA-256이 일치하는 공개 원본을 선별한다. 명시적 입력과 출처 표에 언급된 원본을 구분한다. 모호한 매칭, 여러 판본 충돌, 승인 자료, 링크 대상은 보호한다.
- 자동 발견은 retention.py의 공개 저장소와 인증 없는 고정 HTTPS 주소로 제한한다. 저장했던 서버 판본 또는 제공자가 반환한 체크섬과 파일 크기를 대조하고 로컬 SHA-256을 검산한다. 판본 정보가 없는 소형 파일은 최대 8 MiB까지 전체 응답의 SHA-256을 대조한다. 같은 크기만으로 지우지 않는다. 원본 확인이 실패하면 보관하고 해당 호스트의 추가 자동 확인을 이번 점검에서 미룬다.
- 출처에 원본과 해제본의 크기·해시가 함께 있는 gzip 해제본은 실제 재생성 검사를 통과하면 압축 원본을 보존하고 사본을 정리할 수 있다. 다른 중간 결과는 자동 재생성 가능하다고 추정하지 않는다. 임시 파일은 도구 자체의 중단 기록이 있거나 검증된 완성본의 일부와 동일한 경우만 검토한다.
- 공용 요청에 SHA-256을 제공하면 다른 공개 주소라도 검증된 동일 파일을 재사용한다. 전용 자료를 자동으로 공용 DB에 노출하지 않는다. 같은 이름과 크기는 중복의 증거로 사용하지 않는다.
- 80%부터 대용량을 우선 점검하고 90% 이상이면 1 GiB 이상 신규 전송을 시작할 때 같은 저장소에 추가 점검을 비동기로 요청한다. 한 시간에 한 번으로 제한하고 확보량이 10 GiB에 이르면 다음 파일부터 멈춘다. 95% 이상에서는 여유 공간 경고를 남긴다. 동시 다운로드도 20 GiB 여유와 보호 절차를 지킨다.
- 직접 확인한 기존 다운로드를 위한 `review SESSION LIST`는 호환용으로 남긴다. 이 목록의 헤더는 path와 url이다. 보관 목록과 혼용하지 않는다. 자동 발견되는 다운로드를 개별 등록할 필요는 없다.

운영자는 아래 명령을 작업공간 루트에서 사용한다. 별도 적용 옵션이 없으면 실제로 삭제하지 않는다.

```bash
tool=distributed_agent/scripts/ag2_workspace/downloads.py
# 파일과 출처 기록만 대조
python -I -B "$tool" sweep --plan
# 서버 판본 위주로 점검
python -I -B "$tool" sweep --quick
# 전체 검사 후 삭제 없이 결과 확인
python -I -B "$tool" sweep
# 정기 서비스와 동일하게 검사 및 적용
python -I -B "$tool" sweep --apply
```

삭제 전에 자동 발견한 파일의 원본과 판본, 경로, 크기, SHA-256과 복구 정보를 각 전용 DB 옆 recovery 폴더에 남긴다. 실제 삭제는 격리 없이 진행한다. 등록 자료와 정리 결과는 catalog.sqlite3 및 last-cleanup.json, 추가 점검 결과는 last-pressure.json에서 확인한다. 아래 복구 명령은 이전 해시와 크기를 대조하며 기존 파일을 덮어쓰지 않는다.

```bash
# 세션 작업 위치와 tool, session은 위와 같다.
python -I -B "$tool" restore-path "$session" "$relative_path"
# 도구에서 받은 공용 파일은 키로 복원한다. 전용 키에는 --private를 추가한다.
python -I -B "$tool" restore "$session" "$key"
```
