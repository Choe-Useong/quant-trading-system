# 퀀트 리서치 & 자동매매 시스템

국내 주식·ETF, 미국 ETF, 가상자산 전략을 백테스트하고 자동매매로 운영하는 개인 프로젝트

지수 개발: 코스피 상위 200종목 대상 비중상한 지수와 가치 지수의 규칙 설계와 SQL 재계산 검증 ([지수 개발](notes/portfolio/index/README.md))

![시스템 구조](notes/assets/system_architecture.png)

## 구성

| 구분 | 내용 | 문서 | 코드 |
| --- | --- | --- | --- |
| 데이터 | 시세·재무·업종 수집, 상장폐지·정정공시 처리 | [데이터 처리](notes/data_bias_and_lookahead.md) | [scripts](scripts/) |
| 전략 | JSON 설정으로 지표·종목 선정·비중 조합 | [설정](notes/config_reference_v2.md) | [lib](lib/), [configs](configs/) |
| 백테스트 | 거래비용·거래정지 반영, 벤치마크 비교, Numba 선물 엔진 | [전략 요약](notes/strategy_summary.md) | [lib](lib/) |
| 검증 | Walk-Forward, PBO, SPA, 팩터 회귀 | [상세 보고서](notes/strategy_examples.md) | [scripts/research](scripts/research/) |
| 자동매매 | 주문, 체결 확인, 중복 주문 차단, 알림 | [운영](notes/system_operations.md) | [kr_stock_live](kr_stock_live/), [us_stock_live](us_stock_live/), [live](live/) |

[전체 기능](notes/feature_inventory.md) · [문서 목록](notes/)

## 활용 사례

- [지수 개발](notes/portfolio/index/README.md) - 코스피 상위 200 비중상한 지수와 가치 지수, SQL 재계산으로 검증
- [국내 대형주](notes/strategy_examples.md#strategy-kr-stock) - 업종 내 순위 모멘텀, KOSPI 시가총액 상위 100개 중 5종목
- [국내 소형주](notes/strategy_examples.md#strategy-kr-small) - 가치·이익 증가·주식 수 결합, 30종목
- [미국 ETF](notes/strategy_examples.md#strategy-us-etf) - 업종·국가·금·장기채 17개 ETF 순위 모멘텀
- [BTC 현물](notes/strategy_examples.md#strategy-btc-spot) - 이동평균과 변동성 조건
- [가상자산 선물](notes/strategy_examples.md#strategy-alt-futures) - 거래대금·수익률 그룹 롱숏
- [KOSPI·KOSDAQ 지수 재현](notes/index_replication.md) - KOSPI 추적오차 연 0.11%

## 개발

기획·의사결정은 직접, 코드 작성은 AI 코딩 에이전트 사용. [AI 협업 방식](notes/ai_collaboration.md)

Python, pandas, NumPy, Numba, vectorbt, arch, scikit-learn, LightGBM
