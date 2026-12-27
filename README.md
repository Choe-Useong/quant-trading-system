# 퀀트 리서치 & 자동매매 시스템

코스피 지수를 설계·검증하고, 국내 주식·ETF, 미국 ETF, 가상자산 전략을 백테스트해 자동매매로 운영하는 개인 프로젝트

## 지수 개발

코스피 시가총액 상위 200종목을 대상으로 지수 두 개를 규칙부터 정해 만들었습니다. 과거 자료로 계산한 연구용 지수입니다.

| 지수 | 규칙 | 보여 주는 것 | 문서 |
| --- | --- | --- | --- |
| 코스피 상위 200 15% 상한 | 시가총액 상위 200종목, 종목당 15% 상한, 분기마다 변경 | 종목 쏠림 조절: 정기 변경 직후 두 종목 합(최댓값) 57.3% → 30.0%. 하락 폭은 2026년 6~11월 -49.0% → -43.5%로 줄었지만 2018~20년은 -40.8% → -43.4%로 커졌음 | [방법론](notes/portfolio/index/methodology.md), [한 장 요약](notes/portfolio/index/one_page_summary.md), [설정](configs/stocks/grid_kr_index_kospi_top200_cap15_v2.json) |
| 코스피 상위 200 가치 | 위 지수의 200종목에서 금융사 제외, 장부가치와 이익에 비해 싼 위 절반(BP·EP 백분위 평균), 종목당 15% 상한, 분기마다 변경 | 공시 재무 자료 처리: 지배주주 몫, 정정 공시 시점, 자기주식·우선주, 금융사 구분을 풀고 못 채운 칸은 이유를 적음 | [방법론](notes/portfolio/index/value_methodology.md), [설정](configs/stocks/grid_kr_index_kospi_top200_value_cap15_v2.json) |

**검증**
- **SQL 재계산:** 백테스트 프로그램과 별도로 짠 SQL([상한 지수](notes/portfolio/index/index_check.sql), [가치 지수](notes/portfolio/index/value_check.sql), [실행](notes/portfolio/index/run_index_check.py))로 다시 계산했습니다. 상한 지수는 정기 변경 51번을 포함한 3,123일 값이 같았습니다. 가치 지수는 처음에 2.0% 어긋나 설정 결함을 찾아 고쳤고, 고친 뒤 정기 변경 42번의 종목과 비중이 같았습니다(회사 유통 시가총액은 계산된 값을 입력으로 받음). 거래정지로 매매를 미루는 규칙은 양쪽에서 빼고 비교했습니다.
- **규칙만 보고 다시 계산:** 규칙 문서와 원자료만 받은 다른 AI가 코드를 보지 않고 만든 상한 지수는 0.08% 차이였습니다.
- **가격 자료 확인:** 보통주 전체로 다시 만든 코스피와 공식 코스피의 연 추적오차 0.11%([지수 재현](notes/index_replication.md))

## 구성

![시스템 구조](notes/assets/system_architecture.png)

| 구분 | 내용 | 문서 | 코드 |
| --- | --- | --- | --- |
| 데이터 | 시세·재무·업종 수집, 상장폐지·정정공시 처리 | [데이터 처리](notes/data_bias_and_lookahead.md) | [scripts](scripts/) |
| 전략 | JSON 설정으로 지표·종목 선정·비중 조합 | [설정](notes/config_reference_v2.md) | [lib](lib/), [configs](configs/) |
| 백테스트 | 거래비용·거래정지 반영, 벤치마크 비교, Numba 선물 엔진 | [전략 요약](notes/strategy_summary.md) | [lib](lib/) |
| 검증 | Walk-Forward, PBO, SPA, 팩터 회귀 | [상세 보고서](notes/strategy_examples.md) | [scripts/research](scripts/research/) |
| 자동매매 | 주문, 체결 확인, 중복 주문 차단, 알림 | [운영](notes/system_operations.md) | [kr_stock_live](kr_stock_live/), [us_stock_live](us_stock_live/), [live](live/) |

[전체 기능](notes/feature_inventory.md) · [문서 목록](notes/)

## 활용 사례

- [국내 주식](notes/strategy_examples.md#strategy-kr-stock) - 업종 내 순위 모멘텀, KOSPI 대형주 5종목
- [미국 ETF](notes/strategy_examples.md#strategy-us-etf) - 업종·국가·금·장기채 17개 ETF 순위 모멘텀
- [BTC 현물](notes/strategy_examples.md#strategy-btc-spot) - 이동평균과 변동성 조건
- [가상자산 선물](notes/strategy_examples.md#strategy-alt-futures) - 거래대금·수익률 그룹 롱숏

## 만든 방법

기획과 의사결정은 직접 하고, 코드 작성은 AI 코딩 에이전트에 맡겼습니다. [AI 협업 방식](notes/ai_collaboration.md)

Python, pandas, NumPy, Numba, vectorbt, arch, scikit-learn, LightGBM
