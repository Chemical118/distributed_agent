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
