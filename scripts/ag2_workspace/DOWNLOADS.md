# 공개 다운로드 저장소

[공동 연구 기준](../ag2_exchange/DIRECTION.md)과 [공개 자료 접근 절차](../ag2_exchange/DATA_ACCESS.md)를 따른다. 두 세션이 독립적으로 선정한 동일한 공개 원본은 한 번만 내려받는다. 원본을 여러 번 활용해도 새로운 독립 표본으로 세지 않는다.

## 설치와 위치

호스트에서 Python 3.11 이상과 requests, Linux 사용자 systemd와 fallocate가 있는 환경으로 `scripts/ag2_workspace/install_downloads.sh`를 실행한다. 기존 자료를 이동하지 않으며 활성 연구 세션을 재시작하지 않는다. 공용 원본은 프로젝트의 `shared_data`가 가리키는 `/home/사용자/95_genome_research/shared_data`에 둔다.

| 범위 | 파일 | 목록과 관리 정보 |
|---|---|---|
| 공용 | `shared_data/public/` | `shared_data/catalog.sqlite3` |
| ag_toy | 기존 `research/ag2_output_discovery/data/`와 그 아래의 신규 `downloads/` | 해당 data 폴더의 `.downloads/catalog.sqlite3` |
| ag_toy_dist_run | 기존 `research/ag2_output_discover_dist/data/`와 그 아래의 신규 `downloads/` | 해당 data 폴더의 `.downloads/catalog.sqlite3` |

각 DB는 해당 범위의 등록 파일, 보호 상태와 사용·정리 이력을 관리한다. 기존 미등록 파일은 자동 삭제하지 않는다. 두 세션이 같은 운영체제 계정을 사용하므로 전용 DB는 운영상 분리이며 별도의 보안 경계는 아니다. 다른 연구의 목록이나 선택 내역을 조회하지 않는다.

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

## 기존 다운로드와 정리

각 메인이 전용 데이터 중 더 이상 쓰지 않는 공개 다운로드를 점검한다. 재수신 가능성, 검증·재현·예약·보고서·고정 입력의 의존성을 확인한다. 삭제해도 되는 기존 자료만 자기 목록에 적는다. 첫 행은 `path`와 `url`이며 탭으로 구분한다. 다음 행부터 자기 data 폴더 기준 상대 파일명과 재수신 가능한 원본 URL을 한 건씩 적는다. 단순 폴더명이나 와일드카드는 허용하지 않는다.

```bash
python -I -B "$tool" review "$session" "$list"
python -I -B "$tool" review "$session" "$list" --apply
```

등록은 삭제 동의로 취급한다. 실제 정리는 호스트의 `ag2-downloads.timer`가 매일 한국 시각 03시 35분에 실행한다. 파일 접근·변경 시각과 도구에 기록된 사용 시각 중 가장 최근 시각으로부터 48시간 이상 지났을 때만 대상이다. 파일을 누군가 열었거나 보호했거나, 파일 식별 정보가 바뀌었거나, 원격 크기·앞부분·기존 서버 판본 확인에 실패하면 유지한다. 중단된 도구 수신분도 같은 기준으로 확인한다. 삭제 뒤 격리 보관은 없다. 원본 주소·판본과 수신 기록은 남긴다.

각 목록 DB 옆의 `last-cleanup.json`에서 직전 점검 결과를 확인한다. 호스트 관리자는 `python -I -B distributed_agent/scripts/ag2_workspace/downloads.py sweep`으로 삭제 없이 점검할 수 있다. `--apply`는 실제 삭제를 실행한다. 사용 내역을 시간만으로 판별하기 어려운 환경에서는 보호 표시를 유지한다.
