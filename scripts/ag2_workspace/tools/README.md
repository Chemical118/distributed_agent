# 공동 문헌 도구

검토가 허용된 논문과 부록을 한 번 추출하고, 파일별 해시와 열람 위치로 같은 근거를 전달한다. 분산 연구에서는 `PAPER_READER_CACHE`를 해당 프로젝트의 `literature/cache`로 둔다. 다른 연구의 캐시를 수정하지 않는다. 새 설치의 기본값은 작업공간의 `.codex/literature-cache`다. 권한이 없는 자료를 다운로드하지 않는다.

```bash
python -B tools/paper_reader.py --help
python -B tools/paper_reader.py index docs/AG_kinome.pdf --verify
python -B tools/paper_reader.py info KEY --verify
python -B tools/paper_reader.py show KEY --part discussion --end 8
python -B tools/prepare_reading.py --help
python -B tools/handoff.py --help
python -B tools/aggregate_handoff.py --help
python -B tools/article_grid.py --help
```

`KEY`는 색인의 반환값이다. 설문에는 제목·초록·Discussion을 확인할 묶음을 준비한다. 정독에는 전체 본문과 관련 그림, 표·시트·쪽·행, 원자료와 공개 식별자를 포함한다. 누락되거나 접근이 제한된 절은 명시한다. 병합 표의 행과 열은 `article_grid.py`에서 확인한다. 이름과 표본 식별자가 들어 있는 원자료는 전달 대상에서 제외한다.

Python 3.11 이상과 lxml이 필요하다. PDF에는 Poppler를 사용하며 문서 형식별 추가 모듈과 도구는 실행 전 확인한다. 이 저장소는 원문·실제 캐시·분석 자료를 포함하지 않는다.

## 독자별 실제 열람 범위

기존 색인·설문 묶음·정독 목록은 그대로 사용한다. 실제로 읽을 때는
`read_ranges.py`를 사용한다. 기존 도구의 출력, 파일 목록 전달, 검색한 범위 전체는
열람 확인에 포함되지 않는다. 이 도구는 기존 캐시와 파일을 읽기 전용으로 열고
선택한 추출본의 SHA-256을 확인한 뒤 내용을 출력한다.

### 세션과 확인 절차

일반 사용은 작업공간 밖에 전용 디렉터리를 만든다. 운영 메인은 자기 연구의
원장 디렉터리 아래 `readers/LABEL`을 사용한다. 분산 하위 작업은 해당
`experiments/ID/ATTEMPT/readers`만 사용한다. 세 위치 모두 원문과 캐시에서 분리한다.
각 위치는 절대 경로로 전달하고 LABEL에는 영문, 숫자, 마침표, 밑줄과 붙임표를 쓴다.
소유자 전용 0700 디렉터리와 그 안의 전용 SQLite 파일만 허용한다.
같은 독자가 작업을 이어갈 때는 경로와 두 레이블을 그대로 전달한다.
독립 검토자와 별도 호출에는 각기 다른 독자 레이블을 준다.
컨텍스트가 초기화되면 새 컨텍스트 레이블을 사용한다. 이전 기록은 보존된다.

```bash
session=$(mktemp -d /tmp/ag2-reading.XXXXXXXX)
reader_cli=(python3.11 -B tools/read_ranges.py --session-dir "$session" \
            --reader reader-a --context pass-1)
"${reader_cli[@]}" show "$KEY" --part body --start 1 --end 8 --limit 3
```

예를 들어 추출본이 6행이면 마지막 JSON 줄에는 아래 필드가 포함된다.
각 본문 줄은 `at` 위치와 `text` 값이 있는 개별 JSON 객체다.

```json
{"requested":["body:1-8"],"returned":["body:1-3"],"truncated":true,"omitted":["body:4-6"],"missing":["body:7-8"],"receipt":"TOKEN"}
```

출력 전달 과정에서 3행의 일부가 잘렸다면 실제로 끝까지 읽은 1–2행만 확인한다.
`TOKEN`에는 해당 출력 마지막 줄의 `receipt` 값을 넣는다.

```bash
"${reader_cli[@]}" ack TOKEN --received body:1-2
"${reader_cli[@]}" status "$KEY" --part body
"${reader_cli[@]}" show "$KEY" --part body --start 1 --end 6
```

- 이 예에서 다음 출력은 3–6행이다. `requested`는 요청한 범위,
  `returned`는 쓰기와 flush가 끝난 행, `verified`는 독자가 직접 확인한 행이다.
  수신 확인은 독자의 명시적 보고다. 프로그램이 이해 여부를 판정할 수는 없다.
- `ack TOKEN --received body:3 body:5-6`처럼 떨어진 구간을 지정할 수 있다.
  해당 응답이 반환한 추출본 행만 허용한다. 잘린 행, 숨은 행, 생략된 행은 제외한다.
  하나도 확인하지 못했으면 `ack TOKEN --none`을 쓴다. 토큰까지 사라졌으면
  확인하지 말고 더 작은 범위로 다시 요청한다. 같은 확인의 재실행은 안전하다.
- 출력이 전부 보이고 `truncated`가 거짓이며 `missing`이 비었을 때만
  `ack TOKEN --all-returned`을 사용할 수 있다. 자동 확인은 하지 않는다.
  확인이 없는 출력은 다음 요청에서 다시 표시된다.
- 기본 상한은 80행(검색 30행)과 JSON 본문 12,000 UTF-8 바이트다.
  `--limit`과 `--max-bytes`로 조정한다. 한 행도 중간에서 자르지 않는다.
  `next`는 다음 위치, `next_bytes`는 그 한 행에 필요한 바이트 수다.
  `omitted`는 처음 20개 생략 구간을, `omitted_unlisted`는 추가 생략 행 수를 표시한다.
  영수증은 바이트 상한 밖에 있으므로 전달 도구의 한도에 여유를 둔다.

### 정독·검색·설문

```bash
"${reader_cli[@]}" show "$KEY" --part prose
"${reader_cli[@]}" find "$KEY" "example" --part prose
"${reader_cli[@]}" show "$KEY" --part discussion --start 5 --end 9 --reread
"${reader_cli[@]}" pages "$PDF_KEY" 2 4
"${reader_cli[@]}" rows "$BOOK_KEY" sheet-1 10 20
"${reader_cli[@]}" status "$BOOK_KEY" --part sheet-1
"${reader_cli[@]}" show "$PACKET" --sha256 "$PACKET_SHA"
"${reader_cli[@]}" stats
```

- 정독 목록의 `directory` 마지막 경로명이 캐시 키다. `--part prose`는
  본문부터 초록, Discussion, 결론, 자료 제공 절, 그림 설명까지 읽는다.
  동일 버전의 서로 다른 절에서 한 번씩 나온 완전히 같은 행에만 다른 절 위치를
  `also`로 함께 표시한다. 대소문자, 인용 표시, 공백 차이를 유지한다.
  빈 구분 행은 양옆 내용까지 일치해야 연결한다. 반복되어 모호한 행,
  서로 다른 표·시트·그림은 별도로 유지한다. `--reread`는 지정 범위의 확인 행도 표시한다.
- `status`의 `via_alias`와 `citations`는 다른 절에서 확인한 구간과 근거 위치다.
  `covered`는 이를 직접 확인한 구간과 합친 결과이며 `remaining`은 아직 읽을 구간이다.
  `find`는 대소문자를 무시한 문자열 검색이다. 검색에서 실제로 받은 일치 행만 확인한다.
- 페이지·행·줄 번호는 모두 1부터 양 끝을 포함한다. `pages`는 PDF 추출 텍스트를,
  `rows`는 원래 행 번호를 사용한다. 확인에는 항상 `at`의 추출본 위치를 쓴다.
  예를 들어 표 제목이 첫 줄이면 원래 1행은 `table-1:2`다.
  `status`는 요청·출력·확인한 원래 행과 PDF 전체·부분 페이지를 구분한다.
  빈 페이지와 텍스트가 적은 페이지를 확인하고 필요한 원본 그림·표·수식은 따로 검토한다.
  설명과 페이지 텍스트 확인으로 그림을 열람했다고 기록하지 않는다.
- `find`와 `status`의 기본 범위는 모든 파트다. 범위가 제한된 자료는
  승인된 `--part` 또는 제공된 집계본 텍스트 파일만 사용한다.
  `show`의 기본값은 `body`다. 캐시의 절을 읽을 때는 키와 파트명을 사용한다.
- 설문은 `prepare_reading.py`의 묶음 경로와 `packet_sha`를 전달한다.
  일반 UTF-8 `.txt`·`.md` 파일은 실제 경로와 파일 해시별로 구분하고
  파일 안의 반복 문장을 유지한다. `status`로 끝까지 확인하여 초록과
  Results and Discussion을 포함한 전체 Discussion을 읽고, 누락과 대체 결론은 명시한다.
- `stats`는 현재 독자·컨텍스트의 요청별 누계만 출력한다. 재열람도 합산된다.
  로그에는 독자·컨텍스트와 문서 버전의 해시, 범위, 수신 확인용 토큰, 횟수가 남는다.
  원문·검색어·실제 경로·독자명은 저장하지 않는다. 세션 디렉터리는 공유 자료에서 제외한다.

합성 예제 검사는 작업공간 루트에서 `python3.11 -B -m unittest discover -s tools`로 실행한다.
