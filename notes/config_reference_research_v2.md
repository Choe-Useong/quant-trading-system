# 검증·탐색·분석 도구 설정

[설정 레퍼런스](config_reference_v2.md)의 한 부분이다. 백테스트 결과를 검증하고, 후보를 자동으로 찾고, 피처와 팩터를 분석하는 명령의 설정을 정리한다.

## 평가 기간과 통계 검증

`trim_start_mode="timestamp"`이면 PBO와 워크포워드도 `trim_start_timestamp`
이후의 가격 시점부터 평가 구간을 나눈다. 후보마다 날짜가 다르면 가장 늦은
날짜를 공통 시작점으로 사용한다. 지표 계산에 필요한 이전 데이터는 유지한다.
워크포워드의 `--is-months`는 이 시작점부터 세므로, 준비 기간을 더해 지정하지
않는다. 예를 들어 준비 기간 2년을 포함해 `48`개월로 실행하던 실험에서 실제
평가 기간이 2년이었다면, 같은 OOS 시작점을 유지하려면 `24`개월을 지정한다.
`none`과 `first_weight`의 기존 동작은 유지하며, `first_weight`로 PBO/WF의
공통 시작점을 자동 추정하는 기능을 추가한 것은 아니다.

피처 준비와 메모리: 그리드, 워크포워드, PBO, SPA는 같은 피처 준비 경로
(`CandidateFeatureBuilder`, `lib/candidate_targets_v2.py`)를 쓴다.
`shared_feature_spec_template`은 데이터 사용 정책마다 한 번만 만들고, 후보의
`feature_spec_template`은 그 위에 출력만 더한다. 어느 후보의 universe·weight·점수·백테스트
설정도 참조하지 않는 중간 피처는 마지막으로 쓰인 직후 계산 도중에 버린다(`trade_price`는 항상
남긴다). `save_run_artifacts`와 관계없이 같다. 결과 파일은 피처를 읽지 않는다.
단일 백테스트·그리드·워크포워드·PBO·SPA와 피처 분석·패널 생성은 메모리를 한 프로세스에
12GB까지만 쓴다(Windows). 넘으면 그 실행만 `MemoryError`로 멈춰 같은 PC의 실거래 작업을 지킨다.
한 번만 바꾸려면 환경변수 `RESEARCH_MEMORY_LIMIT_GB`에 GB 값을 주고, `0`이면 한도를 끈다.
PBO·SPA는 후보 피처를 평가 직전에 만들고 평가 후 해제하므로 최대 메모리가 후보 수에
비례하지 않는다. 워크포워드는 후보를 바깥 반복으로 돌며 후보마다 피처를 한 번 만들고, 그 후보의
모든 폴드 IS·OOS 구간에서 전체 기간 universe와 비중을 재사용한다(`universe.holding`이 없고
구간 데이터 정책 적용 후 universe 설정이 같을 때). 결과 행 순서는 폴드 순서를 유지한다.
공유 피처를 뺀 후보별 프레임은 `--candidate-feature-cache-mb`(기본 1024) 안에서 처음 들어온
후보부터 보관해 이어붙인 OOS 곡선을 만들 때 다시 쓰고, 상한을 넘는 후보는 그때 다시 만든다.
결과는 같고 시간만 늘어난다. `strategy_sleeves` config는 sleeve 준비 캐시가 피처 객체 동일성을
쓰므로 모든 후보를 보관한다.

워크포워드 구간 시작: 각 IS·OOS 구간과 이어붙일 OOS 배치 구간은 빈 계좌로 시작한다. 리밸런싱
사이를 `NaN`(수량 유지)으로 두는 비중 출력은 구간 첫 행의 `NaN` 칸을 그 시점까지 종목별로 마지막에
낸 목표로 채워 첫날 진입한다(`change_only`는 원래 첫 행에 전체 목표를 낸다). 진입 비용은 첫날 낸다.
`universe.holding`과 `strategy_sleeves`는 각자의 구간 규칙을 따른다. 이어붙인 OOS 곡선은 구간
첫 값의 `init_cash` 대비 변화를 포함하고, `single_market` 벤치마크는 맞닿은 구간 경계를 같은
가격 시계열로 이어 실제 지수와 같다. 포트폴리오형 벤치마크는 경계일 수익률을 0으로 둔다.

후보 피처의 재사용은 피처 정의 전체 단위다. 한 정의 안의 앞부분 단계가 모든 후보에서 같고
마지막 단계만 grid 값으로 달라지면, 앞부분도 후보마다 다시 계산된다. 이때 공통 앞부분을
`shared_feature_spec_template`의 피처로 분리하고 후보 피처는 그 피처를 `source`로 삼아 달라지는
단계만 둔다. 예를 들어 `trade_price → simple_return → mask_by_feature → cross_percentile →
calendar_mean → calendar_rolling_sum({rank_months}, {skip_months})`는 `calendar_mean`까지를 공유
피처로 옮긴다. KOSPI 보통주 시총 100 16개 후보 그리드에서 결과는 같고 실행 시간이 152초에서
92초로 줄었다(최대 메모리 3.09GB → 3.25GB).

PBO 실행기 `scripts/research/analyze_pbo.py`는 후보마다 전체 평가 기간을 한 번
백테스트하고 공통 날짜의 수익률을 사용한다. IS/OOS에 선택된 구간의 수익률을
시간순으로 이어 붙여 지표를 다시 계산하며, 구간별 지표의 평균으로 순위를
정하지 않는다. `air`는 전략과 벤치마크의 수익률 차이, 나머지 지표는 전략
수익률을 입력으로 사용한다. 연결된 수익률로 CAGR/낙폭을 계산할 때는 단위
초기 자산을 앞에 두므로 관측치 한 개가 복리 계산 한 구간에 대응한다.
후보별 연율화는 백테스트의 `periods_per_year`를 따른다.

모든 절반 조합과 IS/OOS를 뒤집은 조합을 포함한다. OOS 순위는 오름차순
평균 순위를 `후보 수 + 1`로 나누며, PBO는 `lambda <= 0`, 즉 중앙 순위
이하인 비율이다. 동점 IS 최고 후보는 이름 정렬상 첫 후보로 정한다.
점수를 계산할 수 없는 후보가 있는 조합은 후보를 빼고 진행하지 않고 오류로
알린다. `--max-splits 0`은 전체 조합이며, 제한할 때는 양방향 쌍을 유지하도록
짝수를 지정한다. 여러 anchor를 지정하면 전체 조합을 합쳐 PBO를 집계하며,
anchor별 PBO도 별도로 저장한다. PBO의 IS/OOS 할당은 Walk-Forward와 달리 시간순으로 고정되지 않는다.

기존 `--subperiod-months`와 `--anchor-month-offsets`는 유지한다. 이 분할은
달력 기준이므로 블록별 관측치 수가 같다는 보장은 없다. `pypbo`의 동일 관측치
수 분할과 비교할 때는 입력 수익률뿐 아니라 블록 경계도 맞춰야 한다.
불완전한 마지막 구간과, 구간 수가 홀수이면 마지막 완전 구간도 제외하는 기존
규칙은 유지한다. 요약 JSON의 `coverage_by_anchor`에 실제 사용 시작/끝,
블록별 관측치 수, 제외한 앞/뒤 관측치 수를 기록하며 실행 종료 시에도 출력한다.
공통 날짜 정렬로 제외된 관측치 수도 요약에 기록한다.

결과 파일명과 실행 옵션은 유지한다. `pbo_period_score_matrix.parquet`와
`pbo_period_scores_long.csv`는 구간별 진단용이며 PBO 계산의 직접 입력이 아니다.
long CSV는 선택한 지표와 관측치 수를 기록하며 이전의 개별 구간 백테스트
통계 열은 제공하지 않는다. 요약 JSON의 `method_version: 2`가 새 계산을 식별한다.
기존 계산 결과는 자동 변경되지 않으므로 새 방식의 PBO가 필요하면 다시 실행한다.
SPA와 워크포워드의 계산 방법은 이 PBO 변경으로 바뀌지 않는다.

벤치마크 상대지표는 전략과 벤치마크에 실제 값이 모두 존재하는 공통 관측기간에서 계산합니다. 전략의 전체기간 CAGR, MDD 등 절대지표는 전략 자체의 전체기간을 유지하며, 요약에는 `Benchmark Comparison Start`, `Benchmark Comparison End`, `Benchmark Comparison Observations`가 기록됩니다.

전략 절대지표의 시작점: 그리드·단일 백테스트·워크포워드(폴드와 이어붙인 OOS) 요약의 `CAGR [%]`, `Calmar Ratio`, `Ulcer Index [%]`, `Martin Ratio`, Sharpe·Sortino·CVaR Sharpe는 자산곡선 첫 값 한 봉 앞에 초기 자금을 붙여 계산한다(TPE 평가와 같은 기준). 첫 봉의 진입 수수료·슬리피지가 수익률 한 기간으로 들어가고, 연환산 기간 수는 관측치 수와 같다. 이어붙인 OOS 요약의 `Start Value`·`Total Return [%]`·`Max Drawdown [%]`도 초기 자금 기준이다. vectorbt 통계의 `Total Return [%]`·`Max Drawdown [%]`와 벤치마크 비교 지표(공통 기간 첫 값으로 정규화)는 바뀌지 않았다.

전략 유니버스에 없는 지수나 ETF를 벤치마크로 사용할 때는 벤치마크 캐시를 별도로 지정한다.

```json
{
  "price_column": "trade_price",
  "benchmark_mode": "single_market",
  "benchmark_source_cache_dir": "data/stocks_cache/kr_stock_daily",
  "benchmark_price_column": "index_price",
  "benchmark_market": "KOSPI"
}
```

이 설정에서 전략 가격과 피처는 최상위 `source_cache_dir`에서 읽고, KOSPI 가격만 `kr_stock_daily/index_price.parquet`에서 읽는다. 벤치마크 캐시는 성과 비교에만 사용되며 전략의 투자 후보나 피처 계산에는 들어가지 않는다. 백테스트가 저장한 `benchmark_curve.csv` 또는 `.parquet`는 불확실성 분석 등 후속 검증에서도 그대로 재사용한다.

`kr_stock_daily/index_price`의 열: `KOSPI`(코스피 종합지수), `KOSDAQ`은 원천 `index_price.parquet`에서 오고, 원천은 `build_kr_stock_raw_cache.py --include-index`가
한국거래소 공식 종가(pykrx `get_index_ohlcv_by_date`, 지수 코드 1001·2001, 로그인 필요)로 만든다. 기본값 `--index-symbols KOSPI=krx:1001,KOSDAQ=krx:2001`이며,
`krx:`가 없는 값은 Yahoo 티커로 받는다. Yahoo `^KS11`·`^KQ11`은 일부 날짜 종가가 다르고 몇 거래일이 빠져 있어 2026-12-16에 교체했다(DATA-036).
원천을 바꾼 뒤에는 `--index-refetch-all`로 `--start`부터 해당 열 전체를 한 번 다시 받는다. 평소 갱신은 마지막 저장일에서 `--index-overlap-days`만큼 겹쳐 받는다.
지수 조회가 실패하면 경고만 남기고 기존 값을 유지한다.
`KOSPI200`은 ETF 원천 `data/kr_etfs/raw/ohlcv_pykrx.parquet`의 069500 `IndexValue`(pykrx, 배당 미포함 가격지수)에서 온다.
캐시 날짜에 없는 값은 채우지 않고 `NaN`으로 둔다. 출처와 결측 수는 `source_cache_report.json`의 `index_sources`에 남는다.
배당 포함 총수익지수 `KOSPI_TR`, `KOSPI200_TR`은 아래 "국내 주식 캐시와 현금배당"의 `--total-return-index-columns`로 만든다.
`total_return_price`로 평가하는 국내 주식 config는 이 열을 벤치마크로 쓴다(`"benchmark_price_column": "index_price"`,
`"benchmark_market": "KOSPI200_TR"`). 단일 종목 벤치마크(예: `005930`)는 `"benchmark_price_column": "total_return_price"`를 쓴다.

```
py scripts/kr_stocks/build_kr_stock_source_cache.py --close-source krx --include-industry --industry-frequency monthly --etf-index-columns KOSPI200=069500 --include-total-return --total-return-index-columns KOSPI_TR=KOSPI:328370:KOSPI,KOSPI200_TR=KOSPI200:278530:KOSPI
```

`--etf-index-columns NAME=ETF코드[,…]`로 다른 ETF 지수도 같은 방식으로 붙일 수 있다(`--etf-index-raw`, `--etf-index-value-column`으로 원천 파일·열 변경).
이미 있는 열 이름이면 오류로 중단한다. 이 스크립트는 캐시의 모든 원천 파일을 다시 쓰므로, 원천이 갱신된 상태에서
재생성하면 다른 피처도 바뀔 수 있다. 피처를 유지하려면 임시 `--out-dir`에 만든 뒤 기존 캐시와 비교하고 필요한 파일만 반영한다.

`--close-source`는 `trade_price`와 시가총액·거래대금·거래량·시장 구분의 원천을 고른다(기본 `krx`).

| 값 | `trade_price` | 시가총액·거래대금·거래량·시장 |
|---|---|---|
| `fdr` | `close_fdr.parquet`(FinanceDataReader→네이버 수정주가) | `marcap_daily.parquet` |
| `krx` | `close_krx_adj.parquet`(KRX 정규장 종가, KRX 기준가 수정계수) | `krx_price_daily.parquet` |

`krx` 원천은 `build_kr_stock_raw_cache.py --include-krx-price`로 만든다. 최초 실행은 `--start`부터 연 단위로 받아
`krx_price_daily.parquet.partial`에 저장하고, 중단 후 같은 `--start`·`--markets`로 다시 실행하면 이어서 받는다.
이후 `--update`는 `--krx-price-overlap-days`(기본 10일)를 다시 받고 `marcap_daily` 종가 불일치·누락 거래일이 있으면 아무것도 쓰지 않고 중단한다.
당일 행은 KST `--krx-final-time`(기본 20:30) 이후에만 저장한다. 수정계수는 `기준가(종가 − 대비) ÷ 전일 종가`이며 거래정지 후 재상장일은 KRX 시초가 경매 기준가를 쓰므로 그날 가격 차이는 수익률에 들어가지 않는다. 현금배당은 수정하지 않는다. 이벤트 목록은 `krx_adjust_events.json`에 남는다.
`krx`는 상장폐지 종목을 포함하지만, 재무 캐시와 `common_share_flag`는 재무 원천을 수집한 종목에만 값이 있다(DATA-019).

## 기존 grid의 랜덤·TPE 파라미터 탐색

`scripts/run_cross_section_grid_v2.py`에서 기존 `grid`, 전략 템플릿, `constraints`를 그대로 두고
아래 블록만 추가하면 일부 조합을 순차 탐색한다. 별도 실행 스크립트는 필요 없다.

```json
"search": {
  "sampler": "tpe",
  "n_trials": 600,
  "metric": "Sortino Ratio"
}
```

| 옵션 | 기본값 / 의미 |
|---|---|
| `search.sampler` | 생략 또는 `grid`: 기존 전체 그리드. `random`: 미평가 유효 조합 중 균등 선택. `tpe`: 기존 평가 결과를 사용하는 Optuna TPE. |
| `search.n_trials` | `100`. 기존 기록을 포함한 **서로 다른 조합의 유한 점수 평가 누적 목표**. 재개 시 늘릴 수 있다. |
| `search.metric` | `Sortino Ratio`. 기존 `summary_results.csv`의 숫자 지표 이름을 정확하게 지정한다. 예: `CAGR [%]`, `Sharpe Ratio`, `Annualized Information Ratio`. |
| `search.direction` | `maximize`. `minimize`도 지원한다. 낙폭 등은 기존 지표의 부호를 확인하고 선택한다. |
| `search.seed` | `42`. 후보 선택의 재현용 시드. |
| `search.startup_trials` | `20`. TPE가 무작위 초기 탐색에 사용하는 유한 점수 평가 수. |

- `search` 생략 및 `{"sampler":"grid"}`는 기존 전체 그리드 동작이다. 전체 그리드에
  탐색 예산/평가지표를 같이 지정하면 무시하지 않고 오류를 낸다.
- 숫자·문자·불리언·null 후보를 Optuna의 **각 파라미터별 범주형 선택**으로 전달한다.
  숫자 목록도 범주로 다루므로 숫자 간 거리·순서를 가정하지 않는다. 목록 밖의 보간값은 생성하지 않는다.
  동일 후보 중복은 제거하며, `1`과 `true`처럼 값이 같고 타입이 다른 모호한 후보는 거부한다.
- 기존 `constraints`로 유효 후보군을 구성한다. 중복 제안·제약 위반 제안은 FAIL로 기록하고
  백테스트·평가 예산에 포함하지 않는다. TPE가 32회 연속 미평가 유효 조합을 제안하지 못하면
  남은 유효 조합 하나를 무작위 선택하여 **원래 값 그대로** native enqueue/ask/tell로 평가한다.
- 파산 및 정의되지 않은 지표(NaN/inf)는 유효 평가에 포함하지 않는다. 해당 조합은 다시 평가하지 않는다.
  없는 지표 이름, 데이터·엔진 오류는 기록 후 중단하며, 가짜 벌점 점수를 TPE에 넣지 않는다.
  모든 유효 조합을 소진하면 목표 평가 수에 못 미쳐도 `exhausted`로 종료한다.
- 비용·체결·시작/종료 기간·워밍업은 **기존 백테스트 설정을 그대로 따른다**. 자동 학습/평가 분할이나
  공통 시작일 정렬을 추가하지 않는다. 기간이 다른 후보를 비교하지 않으려면 기존 시작일 옵션을 맞춘다.
- `summary_results.csv`의 기존 지표를 유지하고 `Search Trial`(0부터 시작), `Search Score`,
  `Search Status`를 추가한다. 전체 이웃이 없는 탐색에서 `Plateau AIR Mean`은 생성하지 않으며
  탐색 목표로도 지정할 수 없다. `search_best.json`, `search_summary.json`, `search.sqlite3`,
  `search_manifest.json`을 같은 `out_dir`에 저장한다. 최적 후보는 설정된 점수 기준이며 별도 위험 제한은 자동 적용하지 않는다.
- 같은 config와 출력 경로로 다시 실행하면 SQLite에서 이어간다. 실행 중 강제 종료된 미완료 후보는 재시도할 수 있다.
  `n_trials`만 늘릴 수 있으며 후보·전략·비용·기간·지표·시드·코드·원천 데이터·패키지가 달라지면 새 `out_dir`이 필요하다.
  기존 전체 그리드 결과 폴더에 탐색을 켜거나 반대로 바꿔 덮어쓰는 것은 거부한다.
  같은 폴더의 동시 실행도 차단한다.
- 현재는 기존 그리드와 같이 **전체 조합을 먼저 열거**한다. TPE가 줄이는 것은 백테스트 횟수이며,
  거대한 곱집합의 초기 메모리 사용을 없애는 구현은 아니다. 적응형 탐색에서는 조합별 완성 피처/유니버스 캐시를
  평가 후 해제한다. 공통 변환 지표는 아래의 용량 제한 캐시에서 재사용한다.
- Optuna 의존성은 `py -m pip install -r requirements-research.txt`로 설치한다. 옵션을 생략한 기존 전체 그리드는 Optuna를 불러오지 않는다.
- PBO·SPA·WF는 아직 `search` 설정의 탐색 과정/이력을 검증하지 않는다. 기존처럼 전체 `grid` 후보군을
  재구성한다. 해당 명령을 실행한 결과를 TPE 탐색 자체의 표본 외 검증으로 해석하지 않는다.

전체 그리드와 random/TPE는 후보의 다른 조건이 바뀌어도 같은 변환 지표를 재사용한다.
캐시 키에는 실제 입력값·시간 인덱스·종목·변환 설정·상위 의존성을 포함하여, 같은 이름의
지표라도 입력이나 상위 조건이 달라지면 다시 계산한다. 재사용 캐시는 한 번의 그리드 실행 안에서
최대 128 MiB 및 128개 항목을 유지하며 오래 사용하지 않은 항목부터 해제한다. 이 한도는
변환 결과 캐시에만 적용하며 원천 데이터·공유 피처·백테스트 전체의 메모리 한도는 아니다.
새 config 옵션은 필요하지 않다. EMA는 기존 SMA 초기값과 관측된 값 기준의 결측 처리 및
연산 순서를 유지하면서 배열로 계산한다. Freqtrade 연결부도 마크가격·목표비중을 시작 시
배열로 정렬하여 조회하며, 주문·펀딩·증거금·청산·검산 순서를 유지한다.

## 자동 전략 탐색 v2 — 랜덤 / TPE

`scripts/research/search_strategies_v2.py`는 기존 v2 연산을 조립해 **완성된 목표 비중 전략**을 만들고,
기존 백테스트 엔진으로 평가한다. 기본 목적함수는 비용 반영 순수익이며, 지표 선택·가중합·사용자
Python 함수로 교체할 수 있다. 가격 예측 모델을 학습하는 경로와는 별개다.
공통 코드는 `lib/strategy_search_v2/`, 초기 설정은
`configs/research/strategy_search_v2/sol_1h_tpe_v2.json`에 있다.

### 설치와 실행

```powershell
py -m pip install -r requirements-research.txt
$s = 'configs/research/strategy_search_v2/sol_1h_tpe_v2.json'
py scripts/research/search_strategies_v2.py --config-json $s --check
py scripts/research/search_strategies_v2.py --config-json $s
```

동일한 명령을 다시 실행하면 동일 실험을 이어서 진행한다.
`search.budget_mode: "evaluations"`에서 `--trials 200`은 기존 완료 결과를 포함한 **유효 평가 총 200개**이며
추가 200개가 아니다. 유한한 점수가 SQLite에 COMPLETE로 저장된 후보만 세며, 제약을 어긴
`infeasible`도 포함한다. `rejected`·`bankrupt`·중단·실패처럼 점수 없는 후보는 이 예산에서 뺀다.
동일 주문 경로의 계산을 재사용했더라도 점수가 있는 후보는 포함하므로 고유 주문 경로 200개를
보장하는 옵션은 아니다. Optuna의 trial 번호는 생성 시도 번호로 유지하고 평가 번호는 따로 기록한다.

무한 탈락을 막기 위해 전체 생성 시도 상한도 둔다. `--max-attempts` 또는 `search.max_attempts`로
누적 상한을 정하며, null/생략 시 유효 평가 목표의 10배다. 예를 들어 `--trials 600`이면 기본 생성
상한은 6,000회다. 상한에 도달하면 유효 평가가 부족해도 종료하고 로그에 수치와 이유를 명시한다.
다시 진행하려면 같은 실험의 생성 상한을 늘릴 수 있다. `--timeout-seconds 600`은 이번 실행의
소프트 시간 제한으로, 이미 실행 중인 후보는 마친다.

기존 설정에서 `budget_mode`를 생략하면 `attempts` 방식을 유지한다. 이 방식의 `--trials 200`은
탈락·중단·실패를 포함한 전체 생성 200회를 뜻하며, 기본 생성 상한도 200회다.

처음부터 랜덤 탐색과 비교하려면 config의 `search.sampler`를 `random`으로 바꾸고 별도 `out_dir`을
사용한다. 기존 실험의 비용·문법·데이터·코드·패키지를 바꿔 재사용하면 비교가 성립하지 않으므로
재시작을 거부한다. 목표 횟수·생성 상한·실행 시간 예산은 늘릴 수 있지만 예산 방식 변경은 새 실험이다.

### 설정 구조

| 항목 | 의미 |
|---|---|
| `schema_version` | 탐색 설정 형식. 현재 `1`; 실행·피처 엔진은 v2다. |
| `market`, `timeframe`, `source_cache_dir` | 첫 구현은 단일 시장, 일정한 봉 간격의 v2 wide cache를 사용한다. |
| `signal_lag` | 최소 1봉. 종가까지 관측한 신호는 이후 봉 시가에서 실행한다. |
| `period.start`, `period.end` | 공통 평가 범위 제한. 시작 포함·끝 제외, null이면 이용 가능한 범위. |
| `search.sampler` | `random` 또는 `tpe`. 둘 다 같은 문법·평가기·기록을 사용한다. |
| `search.n_trials`, `timeout_seconds` | `budget_mode` 기준 누적 목표와 이번 실행의 시간 상한. |
| `search.budget_mode` | `evaluations`: 유한한 점수가 저장된 후보 수. `attempts`: 탈락 등을 포함한 생성 수. 생략 시 기존 호환용 `attempts`. |
| `search.max_attempts` | null 또는 양의 정수인 누적 생성 상한. CLI `--max-attempts` 우선. null이면 평가 방식은 목표의 10배, 생성 방식은 목표와 동일. |
| `search.seed`, `startup_trials` | 재현용 시드와 TPE의 초기 랜덤 시도 수. |
| `search.workers` | 현재 `1`만 허용. Freqtrade의 전역 거래 상태를 스레드로 공유하지 않는다. |
| `search.max_cached_materials` | 메모리에 유지할 재료 묶음 수. LRU 방식이며 0은 캐시 보관 안 함. |
| `validation.train_fraction` | 공통 평가 구간의 앞부분 중 탐색에 사용하는 비율. |
| `validation.validation_fraction` | 그 다음 평가 비율. 두 비율의 합이 1이면 훈련·평가 두 구간, 1보다 작으면 나머지를 마지막 test 구간으로 사용한다. |
| `selection.min_trades` | 학습 구간 최소 거래 수. 기본 1; 0이면 거래 없는 후보도 허용. |
| `selection.max_drawdown_pct` | 선택 가능한 최대 낙폭. null이면 낙폭에 의한 탈락 조건을 적용하지 않는다. |
| `selection.metric` | 기본 `net_return`. `cagr`, `sharpe`, `sortino`, `calmar`, `martin`, `ir`, `air`, `weighted_sum`, `custom`도 지원한다. |
| `selection.weights` | `weighted_sum`에서만 사용하는 지표 이름 → 가중치의 객체. |
| `selection.function` | `custom`에서만 사용하는 import 가능한 `module:function` 경로. |
| `selection.function_kwargs` | 사용자 함수에 전달할 고정 keyword 인자. 기본 `{}`. |
| `selection.function_files` | 사용자 함수가 참조하는 추가 helper·설정 파일의 경로 목록. 코드 해시에 포함한다. 기본 `[]`. |
| `backtest` | 엔진·시가 체결·초기 자금·수수료·슬리피지·선물 설정. 후보가 변경하지 못한다. |

### 평가함수 선택

목적함수는 항상 **큰 값이 좋은 점수**를 반환한다. 기존 설정처럼 `selection.metric`을 생략하면
`net_return`을 사용한다. `min_trades`와 `max_drawdown_pct`는 목적함수와 별도로 검사하는
Optuna 정식 제약이다. 예를 들어 마틴 비율을 최대화하려면 기존 `selection`을 다음처럼 설정한다.

```json
"selection": {"metric": "martin", "min_trades": 1, "max_drawdown_pct": null}
```

유효한 학습 백테스트에는 다음 제약값을 계산해 Optuna 5의 `Trial.set_constraint`로 전달한다.
각 값이 **0 이하면 충족, 양수면 위반**이며 경계값은 허용한다.

- `min_trades > 0`: `(min_trades - total_trades) / min_trades`. 0이면 이 제약을 끈다.
- `max_drawdown_pct != null`: `(실제 낙폭[%] - 상한[%]) / 상한[%]`. null이면 이 제약을 끈다.

서로 단위가 다른 거래 수와 낙폭을 각 기준값으로 나눠 무차원 값으로 전달한다.
예를 들어 최소 30회 중 15회 거래는 `0.5`, 낙폭 상한 50% 중 실제 60%는 `0.2`의 위반이다.
제약 위반값을 목적함수 점수에서 빼지 않는다. 유한한 점수가 계산된 후보는 위반 여부와 관계없이
실제 점수를 보존하고 Optuna에는 `COMPLETE`로 전달한다. 프로젝트 기록에서는 충족 후보를
`complete`, 위반 후보를 `infeasible`로 구분한다. TPE는 제약 정보를 다음 제안에 사용하지만,
새 후보가 반드시 제약을 지킨다는 보장은 없다. 랜덤 탐색은 제약으로 다음 샘플을 학습하지 않는다.

최종 후보는 **모든 제약을 충족한 COMPLETE trial 중 최고 점수**로 고른다. 전부 위반하면
`best.json`을 만들지 않고 검증·테스트도 시작하지 않는다. 탐색 예산을 늘려 계속 찾을 수 있다.
제약은 완료된 학습 성과로 판단하므로 백테스트를 조기에 중단하는 기능은 아니다. 위반 후보도
유효 평가 예산에 포함한다. 미정의 점수·모순 조건·파산처럼 유한한 점수가 없는 후보는
Optuna에 FAIL로 전달해 TPE 학습에서 제외하고 다음 후보로 넘어간다.
제약 기준 변경은 새 실험이므로 새 `out_dir`가 필요하다. 생략 시 기본 최소 거래 수는 1이며,
낙폭 상한은 null로 끌 수 있다.
이는 학습 결과의 선택 기준이며 매매 중 강제로 50%에서 손절하는 기능이 아니다.

지표 계산은 기존 v2 성과 함수를 재사용한다. 순수익, CAGR, 낙폭, Ulcer Index에는 초기 자금도
포함하고, 첫 실행 봉의 수익률·손실도 반영한다. 연환산은 기존 timeframe 규칙을 따른다.
SOL 1시간봉은 연 8,760개, 5분봉은 105,120개이며 `daily`는 기존 주식 기준 252개다.
샤프·소르티노의 목표 수익률과 마틴의 무위험 수익률은 기존 계산과 같은 0이다.
소르티노는 전략 봉 수익률의 평균을 `sqrt(mean(min(수익률, 0)^2))`로 나눈 뒤 연환산
계수의 제곱근을 곱한다. SOL 바이앤홀드 대비 초과수익률이 아닌 전략 자체의 수익률을 사용한다.
하방편차가 0이면 미정의 값이며, 소르티노를 목적으로 선택한 해당 후보는 제외한다.

`selection.metric: "ir"` 또는 `"air"`는 **같은 시장의 같은 평가 구간에 대한 1배 바이앤홀드 대비 정보비율**을
최대화한다. 시장은 config의 `market`에서 자동으로 정하므로 SOL·BTC 등의 벤치마크를 별도로
지정하지 않는다. 각 split의 첫 실행 봉 시가에 초기 자금을 전부 투자한 뒤 수량을 유지하고,
마지막 실행 봉 시가로 평가한다. 전략의 첫 진입일이나 전체 캐시의 첫 날짜를 시작점으로 쓰지 않는다.
벤치마크는 기존 보고서와 같은 **가격 기준 참조곡선**이며 수수료·슬리피지·펀딩은 포함하지 않는다.
따라서 비용과 펀딩을 반영한 1배 선물 계좌 시뮬레이션과는 다르다.

`air = mean(전략 봉 수익률 - 벤치마크 봉 수익률) / std(초과수익률, ddof=0) * sqrt(연환산 계수)`다.
`ir`는 이 식에서 연환산 계수의 제곱근을 곱하기 전 값이다. 동일한 봉 주기의 단독 목적함수에서는
두 지표의 후보 순위는 같지만 값의 크기가 다르므로, 다른 지표와 가중합할 때는 각 지표의 가중치를 별도로 설정해야 한다.
기존 `compute_information_ratio`를 재사용하며 양쪽 봉 인덱스는 정확히 일치해야 한다. 벤치마크의
첫 수익률은 0이고 전략은 초기 자금 대비 첫 봉의 비용·손익을 포함한다. 매번 해당 split 안에서
새로 시작하므로 훈련 점수에 검증·테스트 가격이 들어가지 않는다. 추가 백테스트나 데이터 다운로드는
필요 없다. 초과수익률의 표준편차가 0이면 AIR는 미정의이며, 점수로 선택한 후보는 탈락시킨다.
`metrics`에는 `ir`, `air`, `benchmark_market`, `benchmark_mode`, `benchmark_end_value`,
`benchmark_total_return_pct`를 함께 기록한다. AIR는 시기별 성과 균일성이나 미래 성과를 보장하는 지표는 아니다.

다음은 가중합의 **설정 형식 예시**이며, 특정 가중치를 권장하는 설정은 아니다.

```json
"selection": {
  "metric": "weighted_sum",
  "weights": {"cagr": 1.0, "ulcer_index": -0.5, "complexity": -0.1},
  "min_trades": 1,
  "max_drawdown_pct": null
}
```

위 점수는 `CAGR[%] - 0.5 * Ulcer Index[%] - 0.1 * complexity`다. 가중치의 합으로 나누거나
지표를 자동 표준화하지 않는다. 낮을수록 좋은 지표는 음수 가중치로 지정한다.

| 가중합 지표 이름 | 단위·의미 / 사용자 함수의 `metrics` 키 |
|---|---|
| `net_return`, `cagr` | 퍼센트 단위 / `net_return_pct`, `cagr_pct` |
| `sharpe`, `sortino`, `calmar`, `martin` | 비율 / 같은 이름의 키 |
| `ir`, `air` | 자동 바이앤홀드 대비 정보비율·연환산 정보비율 / 같은 이름의 키. 둘 다 단독 선택·가중합을 지원한다. |
| `max_drawdown`, `ulcer_index` | 양수 퍼센트 단위 / `max_drawdown_pct`, `ulcer_index_pct` |
| `complexity` | 아래에서 정의한 구조 크기 / `complexity` |
| `rule_count`, `atom_count`, `logical_count`, `holding_count` | 규칙·비교·AND/OR·보유 상태 수 / 같은 이름의 키 |
| `total_trades`, `liquidations` | 거래 수·강제청산 수 / 같은 이름의 키. 현물 엔진의 강제청산 수는 미정의다. |

`complexity = rule_count + atom_count + logical_count + holding_count`다. 진입과 보유형의 청산
조건을 모두 세고, 생성된 원래 전략 AST를 기준으로 한다. 자동 단순화나 중복 비교 제거는 하지
않는다. 피처의 숫자 파라미터 수를 세는 통계적 자유도나 실행 시간 지표는 아니다.
같은 주문 경로의 백테스트를 재사용하더라도 현재 후보의 복잡도는 다시 계산한다.

가중합은 적어도 하나의 0이 아닌 유한한 가중치를 요구한다. 가중치가 0인 항목은 계산에 사용하지
않는다. 선택한 지표가 미정의이거나 점수가 NaN/무한대이면 후보를 `rejected`/FAIL로 기록하고
다음 시도로 넘어간다. 예를 들어 낙폭이 0인 마틴·칼마를 무한대나 임의의 0점으로 대체하지 않는다.
선택에 사용하지 않은 미정의 지표는 JSON에서 null로 기록할 수 있다.

사용자 Python 함수는 기존 프로젝트 모듈 또는 import 가능한 모듈에 정의하고 경로로 등록한다.
아래 `my_scores`는 작성할 사용자 모듈의 예시 이름이며 기본 제공 파일이 아니다.

```json
"selection": {
  "metric": "custom",
  "function": "my_scores:score",
  "function_kwargs": {"ulcer_penalty": 0.5},
  "min_trades": 1,
  "max_drawdown_pct": null
}
```

```python
def score(context, ulcer_penalty=0.5):
    return context.metrics["cagr_pct"] - ulcer_penalty * context.metrics["ulcer_index_pct"]
```

`context`는 `lib.strategy_search_v2.evaluator.ObjectiveContext`이며 다음을 제공한다.

- `metrics`: 훈련 구간 성과와 현재 후보의 복잡도. 읽기 전용 mapping이다.
- `equity`: 훈련 구간 계좌 자산곡선의 복사본. 초기 자금 행을 덧붙이지 않은 실제 실행 봉 인덱스다.
- `returns`: 같은 인덱스의 봉별 수익률 복사본. 첫 값은 `equity.iloc[0] / initial_cash - 1`이다.
- `strategy`: 후보 전략 AST의 깊은 복사본.
- `initial_cash`, `annualization_factor`: 초기 자금과 기존 timeframe 기준 연환산 계수.

함수는 하나의 유한한 실수를 반환해야 한다. NaN/무한대 반환은 후보 탈락이며, 잘못된 반환형이나
함수의 일반 Python 예외는 오류를 기록하고 탐색을 중단한다. 전략별 탈락을 명시하려면
`CandidateRejected`를 발생시킬 수 있다. 검증·테스트·replay에서는 사용자 점수 함수를 호출하지 않는다.
사용자 함수는 전체 곡선을 받을 수 있도록 주문 경로가 같아도 백테스트를 새로 평가한다.
기본 지표·가중합은 기존 주문 경로 캐시를 유지한다.

`--check`도 사용자 모듈을 import하고 함수 인자 형식을 검사하지만 점수 함수를 실행하지는 않는다.
함수가 정의된 소스 파일과 등록 모듈 파일은 실험 해시에 자동 포함하며, 별도 helper나 외부 설정
파일은 `function_files`에 명시한다. 상대 경로는 프로젝트 루트 기준이다. 외부 의존성을 재귀적으로
추적하지 않으므로 별도 파일·패키지·외부 데이터에 의존하는 함수의 재현성은 추가 관리가 필요하다.
사용자 함수는 일반 Python 코드로 실행된다. 훈련 자료만 전달하지만 함수 내부의 외부 자료 접근까지
차단하지는 않는다. 주어진 context와 고정 인자만으로 결정적으로 계산하고, 함수를 수정하면 Python을
다시 실행해 새 `--out-dir`에서 시작한다. 평가함수 설정·가중치·사용자 소스 변경은 기존 실험 재개를 거부한다.

탐색 로그와 `best.json`에는 목적함수 이름·점수와 실제 순수익을 각각 기록한다. 검증·테스트는 같은 전략을
계속 평가하며 그 성과를 탐색 점수로 되돌려 보내지 않는다. 시기별 안정성이나 K-ratio를 자동 계산하는
내장 목적함수는 이번 선택 기능에 포함하지 않았으며, 사용자 함수에서 훈련 곡선으로 정의할 수 있다.

### 재료와 숫자 범위

`space.materials`는 재료 ID별 기존 FeatureSpec 템플릿, 숫자 범위, 비교 기준을 등록한다.
각 재료는 `parameters`, `features`, `output`, `operators`, `threshold`를 가진다.

```json
{
  "parameters": {"window": {"type": "int", "low": 6, "high": 240, "step": 6}},
  "features": [{
    "source": "trade_price",
    "steps": [{"kind": "simple_return", "params": {"window": "{window}"}}],
    "column_name": "{prefix}_value"
  }],
  "output": "{prefix}_value",
  "operators": ["gt", "lt"],
  "threshold": {"type": "float", "low": -0.1, "high": 0.1, "step": 0.005}
}
```

- `{prefix}`는 재료별 이름 충돌을 막는 접두사다. 컬럼 이름은 `{prefix}_`로 시작한다.
- 템플릿 값 전체가 `{window}`이면 정수 자료형을 보존한다. 임의 Python 표현식/eval은 실행하지 않는다.
- 숫자 도메인은 `int`, `float`, `categorical`을 지원한다. `step` 없는 float는 연속값,
  `choices`는 지정 목록, `log: true`는 양수 로그 범위다. 상한은 간격 격자에 맞아야 한다.
- 같은 후보 안에서 같은 재료의 파라미터는 공유한다. 동일 종류를 서로 다른 파라미터로 쓰려면
  별도 재료 ID로 등록한다. 실제로 선택된 재료만 샘플링·계산한다.
- 선택적으로 `constraints: [{"left":"fast","operator":"lt","right":"slow"}]`처럼
  파라미터 두 개를 비교할 수 있다. 정수 파라미터 두 개와 `left < right` 조건 하나만 있는 재료는
  left를 먼저 뽑고 right의 하한을 left보다 큰 원래 격자값으로 올려서 제안한다.
  right를 뽑을 자리가 남도록 left의 상한도 원래 격자 안에서 제한한다.
  유효한 쌍이 전혀 없으면 탐색 전 설정 검사에서 거부한다.
  다른 형식의 제약은 기존처럼 샘플링 후 검사하고 불만족 후보를 기록·탈락시킨다.
- SOL 예제 재료는 SMA 비율, EMA 비율, VWMA 비율, 과거 수익률, 평활 수익률, 실현 변동성,
  상대 거래량의 7종이다. RSI는 포함하지 않는다. 상대 거래량의 평균은
  현재 봉을 제외한 직전 봉들로 계산한다. `lib/strategy_search_v2/space.py`의 인과적 연산
  등록 목록에 있는 기존 v2 변환만 허용한다. custom/미래 라벨·음수 shift·미검토 변환은 거부한다.

| SOL 재료 | 탐색 파라미터와 비교 기준 |
|---|---|
| `sma_ratio`, `ema_ratio`, `vwma_ratio` | 각 종류의 단기/장기 비율. 단기 5\~240봉(간격 1), 장기 20\~1440봉(간격 5), 단기 < 장기. 비율 기준 0.975\~1.025(간격 0.0025). |
| `past_return` | 2\~1440봉 수익률(간격 2), 기준 -0.10\~0.10(간격 0.005). |
| `smoothed_return` | 2\~1440봉 수익률(간격 2)을 EMA 2\~48봉(간격 2)으로 평활. 기준은 과거 수익률과 동일. |
| `realized_vol` | 6\~240봉(간격 6), 1봉 수익률의 표준편차. 기준 0.002\~0.05(간격 0.002). |
| `relative_volume` | 직전 6\~240봉(간격 6)의 평균 대비 현재 거래량. 기준 0.5\~3배(간격 0.1). |

EMA는 `ewma` 연산으로 계산하며 별도 지표 두 개로 중복 등록하지 않는다. VWMA는 종가와
`candle_acc_trade_volume`(기초자산 거래량)을 사용한다. SMA·EMA·VWMA의 기간은 종류별로
독립적으로 샘플링하며, 같은 종류를 사용하는 규칙끼리는 그 후보의 기간을 공유한다.
각 종류 안에서는 단기를 먼저 뽑고, 장기는 그보다 긴 5봉 격자에서 뽑는다. 예를 들어 단기가
53봉이면 장기 하한은 55봉, 단기가 125봉이면 장기 하한은 130봉이다. 기간을 뽑은 뒤 정렬하거나
덮어쓰지 않으며 Optuna가 기록한 값으로 그대로 계산한다. 단기/장기 기간 역전으로 인한 후보 탈락을
방지하고, 원래 허용한 유효 기간 쌍과 숫자 간격은 유지한다. Optuna 패키지 내부를 수정하지 않는다.
이평 재료는 각각 두 기간의 비율이며 단·중·장 정배열을 강제하지 않는다.
평활 수익률의 최대 수익률 기간 1440봉과 평활 기간 48봉을 포함해 공통 예열은 1488봉이고,
모든 후보를 그 이후 신호 지연까지 반영한 같은 평가 구간에서 비교한다.

### 조립 문법, 비중, 상태

`space.max_rules`는 순서가 있는 비중 규칙 수, `max_atoms`는 진입/청산 조건 하나에 들어갈
원자 비교 수 상한, `max_depth`는 AND/OR 결합 깊이 상한이다. `logical`에서 AND/OR 허용 여부를
정한다. 각 규칙의 방향과 크기는 `directions`, `exposure.long`, `exposure.short`에서 선택한다.

규칙은 **위에서부터 첫 활성 규칙 하나**가 적용되고 그 외는 현금이다. 여러 규칙이 겹쳐도
비중을 더하지 않는다. 따라서 강한 조건의 규칙을 앞에 놓으면 +3배, 그 다음 기본 조건에서
+1배처럼 단계별 규모를 표현할 수 있다. 규모는 `max_exposure` 이하여야 한다.
`change_only`로 목표가 바뀔 때 주문하므로 같은 목표에서는 수량을 유지하며, 실제 시가 평가
노출은 가격 변동에 따라 달라질 수 있다. 목표 비중 상한이 매 봉 실제 노출을 강제로 고정하지는 않는다.

`state_modes`는 `none`과 `holding`을 허용한다. `none`은 현재 조건, `holding`은 기존
StateSpec의 진입/청산과 `cooldown_bars`를 사용한다. **각 규칙의 신호 상태**를 따로 계산한 뒤
우선순위를 적용하므로, 낮은 순위의 보유 신호는 상위 규칙에 가려졌다가 다시 적용될 수 있다.
`cooldown_bars`는 음이 아닌 정수 `int` 도메인 또는 실제 정수로만 이루어진 `categorical` 목록을
받는다. `float` 도메인과 `2.0` 같은 소수형 목록 값은 사전 검사에서 거부한다.
이 상태는 실제 체결·청산 여부를 기억하는 계좌 상태가 아니다. 진입 당시 규모 기억이나
고정 N봉 보유, PnL 의존 청산을 새로 구현한 것은 아니다. 필요한 경우 범용 기능으로 별도 검토한다.
새로 생성하는 `holding` 규칙은 **청산 조건이 참인 동안 새 진입을 금지**한다. 원래 진입 조건을
`진입 AND NOT(청산)`으로 감싼 피처를 기존 StateSpec에 전달한다. 보유 중에는 원래 청산
조건을 적용하며, 청산한 같은 봉에 다시 진입하지 않고 이후 지정된 유효 봉 수만큼 기다린다.
청산 조건이 거짓으로 바뀌고 대기가 끝나면 원래 진입 조건이 계속 참이어도 재진입할 수 있다.
진입 신호가 거짓이 된 이력이나 별도의 최소 보유 시간을 요구하지 않는다.

이 정책은 탐색 파라미터가 아니며, 생성된 AST의 각 `holding` 규칙에 `exit_blocks_entry: true`로
기록한다. 컴파일 결과에 AND/NOT 피처를 추가하되 탐색 조건 수·깊이와 복잡도는 원래 AST로 센다.
이 표시가 없는 예전 후보는 기존 동작을 보존한다. 예전 후보에서 진입·청산이 동시에 참이면
미보유 상태에서는 진입하고 보유 상태에서는 청산한다. 새 표시가 있는 후보의 `replay`와
내보낸 v2 설정은 새 정책을 재현한다. 공통 StateSpec·기존 수동 백테스트·라이브의 동작은 바꾸지 않는다.
정책은 규칙별로 적용하므로 다른 규칙으로의 전환, 봉마다 조건이 바뀌며 생기는 잦은 매매까지
막지는 않는다.

### 탐색 후보의 논리 검사

새 탐색 후보는 구조 검사 후, 피처 계산·백테스트 전에 각 진입 조건과 `holding` 청산 조건이
논리적으로 성립 가능한지 검사한다. 동일 피처의 `gt/ge/lt/le` 경계를 AND로 교차하고,
OR의 가능한 갈래를 검사한다. `x > 3 AND x <= 3`은 탈락하고,
`x >= 3 AND x <= 3`은 값 3에서 가능하므로 허용한다. OR 한 갈래가 모순이어도 다른 갈래가
가능하면 전체 조건은 성립 가능하지만, 불필요한 갈래는 아래 중복 검사에서 제외한다.

`holding` 규칙에는 추가 탐색 정책을 적용한다. 동일 시점에서 `진입 AND NOT(청산)`이 가능한
상태가 하나도 없으면, 진입이 청산을 반드시 함의하므로 `rule.<번호>.entry_implies_exit`로
제외한다. 예를 들어 진입 `x < -0.08`, 청산 `x < 0.055`는 제외한다. AND/OR를 포함한
청산 조건의 부정은 드모르간 법칙과 비교 연산자의 여집합으로 검사하며, `>`와 `>=` 등
경계값 포함 여부까지 확인한다. 진입 `x >= 3`, 청산 `x > 3`은 값 3에서 진입만 가능하므로
허용한다. 진입·청산이 일부 겹치는 규칙도 허용한다.

새 후보는 청산 조건으로 진입을 차단하므로 위 함의가 성립하는 규칙은 진입할 수 없다.
이 사전 검사를 유지해 거래하지 않는 규칙의 불필요한 평가를 피한다.
`cooldown_bars` 값과 관계없이 적용하고 `none` 규칙에는 적용하지 않는다.
동일 시점의 함의만 검사하므로 다음 봉의 청산이나 모든 비중 왕복을 막는다고 보장하지 않는다.
서로 다른 피처 이름은 독립 실수 변수로 취급하며, 피처 간 수학적 관계나 관측 데이터는 사용하지 않는다.

성립 가능성과 보유 규칙 검사 후에는 진입·청산 조건 안의 **논리적으로 불필요한 항**을 검사한다.
같은 AND 묶음에서 나머지 항들이 어떤 항을 함의하거나, 같은 OR 묶음에서 어떤 항이 이미
나머지 대안에 포함되면 `Redundant condition: rule.<번호>.entry/exit...`로 후보를 제외한다.
예를 들어 `x > 0.02 AND x > 0.004`, `x > 0.02 OR x > 0.004`, `A AND A`는 제외하지만,
`x > 0.004 AND x < 0.02`처럼 양쪽 경계가 필요한 범위 조건은 허용한다. `>`와 `>=` 등
경계값 포함 여부까지 확인하며, 중첩된 같은 연산자는 함께 검사한다. AND와 OR를 서로 섞어
평탄화하지 않는다. `A AND (A OR B)` 같은 포함 관계도 기존 구간 논리 검사로 증명되면 제외한다.
다른 이름의 피처는 독립 변수로 취급하므로 지표 간 상관관계나 비슷한 값이라는 이유로 제외하지 않는다.

모순·위 보유 규칙·중복 중 하나라도 증명된 후보는 `rejected`/FAIL로 기록하고 다음 시도로 넘어간다.
원래 전략·샘플링 파라미터·실패 위치(`rule.<번호>.entry/exit` 및 하위 위치)를 보존하고 점수는 만들지 않는다.
제외된 후보는 전체 생성 시도 상한에 포함하지만, `evaluations` 방식의 유효 평가 예산에서는 뺀다.
같은 trial 안에서 몰래 재추첨하지 않고 FAIL로 확정한 뒤 다음 trial을 생성한다.
검사는 가격 이력을 읽지 않는다. 과거 미발생 조건, 서로 다른 피처 사이의 수학적 관계,
상위 규칙이 하위 규칙을 가리는지 여부는 이 검사로 판정하지 않는다. 조건을 자동 삭제·변형하지 않는다.

추가 config 키 없이 새 탐색에 적용한다. 수동 v2 전략의 컴파일·백테스트와 저장된 후보를 받는
`replay`는 이 추가 검사로 차단하지 않는다. 기존 실험 기록은 유지하며, 코드 해시가 달라진
새 탐색은 기존 정책대로 새 `--out-dir`를 사용한다.

### 평가 기간과 표본 외 검증

모든 후보는 **허용된 모든 재료의 최대 lookback + 신호 지연 이후의 동일 기간**에서 평가한다.
첫 거래가 늦다는 이유로 앞의 현금 기간을 제외하지 않는다. 데이터 공백을 메우거나 유효한
평가 구간의 미정의 신호를 0으로 바꾸지 않는다. 계산에는 해당 split 마지막 봉 이후 자료를
전달하지 않는다. 순수익은 초기 자금 대비 최종 자산으로 계산하고, 낙폭에는 초기 자금도 포함한다.

탐색이 끝나고 설정을 고정한 뒤 검증한다.

두 비율은 각각 0보다 크고 1보다 작아야 하며 합은 1 이하여야 한다. 합이 1이면
훈련·평가 두 구간만 생성한다. 부동소수점 합산 오차는 절대오차 `1e-12`까지 허용한다.
이때 훈련 봉 수는 내림하고 남은 모든 봉을 평가에 포함하므로 끝부분을 버리거나 한두 봉짜리
test를 만들지 않는다. 합이 1보다 작으면 기존처럼 세 구간을 생성하며, 실제 생성되는 각 구간은
예열·기간 제한 후 최소 3봉이 있어야 한다.

훈련 60%·평가 40%로 나누는 설정 예시는 다음과 같다.

```json
"validation": {"train_fraction": 0.6, "validation_fraction": 0.4},
"selection": {"metric": "sortino", "min_trades": 30, "max_drawdown_pct": 50}
```

평가 40%는 기존 명령 이름 `validate`와 결과 이름 `validation.json`을 사용한다.

```powershell
py scripts/research/search_strategies_v2.py --config-json $s --phase validate
# 세 구간 설정에서 별도의 마지막 test가 있을 때만 실행
py scripts/research/search_strategies_v2.py --config-json $s --phase test
```

`validate`는 학습 성과만으로 선택한 후보를 **평가 전에 고정**하고 탐색 재개를 잠근다.
두 구간 설정에서 `test`를 요청하면 별도 test가 없다는 오류를 내며, 그 요청으로 평가를 열거나
탐색을 잠그지 않는다. 세 구간 설정의 `test`도 같은 후보 하나만 평가하며, 검증 성과로 다시 후보를 고르지 않는다. 재실행은 저장된
결과를 반환한다. 각 구간은 새 자금·새 계좌로 시작하고, 신호 상태와 수치 피처는 과거 봉으로
예열할 수 있다. 구간별 곡선을 연속 실거래 계좌 결과로 합산해 해석하지 않는다.

이 첫 구현은 단일 시계열 분리 검증이다. **GP, 탐색을 구간마다 다시 수행하는 nested WF,
자동 생성 후보를 받는 PBO/SPA 연결은 아직 추가하지 않았다.** 기존 정적 grid의 WF/PBO/SPA를
전체 데이터에서 발견한 후보에 적용했다고 탐색 편향이 자동 해소되는 것은 아니다.
여러 실험에서 같은 검증 구간을 반복 참고하면 그 구간도 연구에 사용한 것으로 취급한다.

### 기록, 재현, 오류

`out_dir`에는 `manifest.json`(설정·데이터 해시·코드 해시·패키지·공통 기간), `study.sqlite3`,
`trials/<번호>.json`, `trials_summary.csv`, `best.json`, `best_v2/*.json`을 저장한다.
평가된 후보 JSON에는 `constraints`와 `feasible`을, CSV에는 `feasible`과
`constraint_min_trades`·`constraint_max_drawdown_pct` 중 활성화된 제약 열을 저장한다.
`feasible`은 수치 제약 충족 여부이며, 최종 선택에는 유효한 점수와 COMPLETE 상태도 필요하다.
`best.json`에도 선택한 후보의 제약값을 보존한다.
동일한 학습 주문 경로는 백테스트를 재사용하되 원래 전략 표현은 각각 보존한다.
중단된 trial은 재시작 시 interrupted/FAIL로 남기며, 오류 점수를 수익 0으로 대체하지 않는다.
0으로 나누기 등 후보의 계산 결과가 유효 구간에서 NaN/무한대가 되면 이유를 기록하고
rejected/FAIL로 탈락시킨 뒤 다음 후보를 탐색한다. 선물 엔진이 청산·잔액 대사를 마친
실제 계좌 소진(`FuturesBankruptcyError`)은 `bankrupt`/FAIL로 기록하고 다음 후보를 탐색한다.
파산 시각과 자산은 `bankruptcy`에 보존하며 수익률을 임의의 0이나 -100으로 채점하지 않는다.
검증·최종 테스트·개별 백테스트에서는 이 예외를 그대로 알리고 정상 성과로 저장하지 않는다.
여기서 FAIL은 Optuna의 학습 대상에서 제외하는 상태다. 후보 JSON의 `rejected`·`bankrupt`는
예상된 후보 탈락이므로 탐색을 계속하고, `failed`는 데이터·엔진·사용자 함수 등의 오류로 실행을 멈춘다.
점수 없는 PRUNED 후보는 Optuna 내부에서 제약 위반 COMPLETE보다 좋은 후보 묶음에 먼저 들어갈 수
있으므로 사용하지 않는다. 정상 평가된 `infeasible`은 실제 점수·제약값을 가진 COMPLETE로 유지한다.
TPE의 `startup_trials`는 FAIL을 제외한 점수 있는 후보가 쌓일 때까지 기다린다. `evaluations` 방식의
유효 평가 예산에는 FAIL을 넣지 않으며 생성 상한에만 포함한다.
기존 `attempts` 방식의 예산에는 FAIL도 포함한다. 전부 무효 후보이면 랜덤 제안 단계에 머무를 수 있다.
데이터 누락·불완전한 계좌 곡선·엔진 오류는 상세 기록 후 실행을 멈춘다.
완료 결과 저장 이후의 출력 오류나 DB 커밋 응답 오류로
이미 완료된 trial을 실패로 다시 기록하지 않는다. 출력 오류는 실행을 중단할 수 있지만 저장된
완료 결과는 유지되며, 재실행하면 그다음 시도부터 이어간다. 프로세스 OS lock으로 동일
실험에 대한 동시 쓰기를 막으며 SQLite 연결은 실행 종료 때 닫는다. 재개 시 유효 평가 수는
SQLite의 유한한 점수가 있는 COMPLETE 기록에서 다시 세므로 커밋 후 출력 오류나 응답 유실이
있어도 완료 결과를 중복 집계하지 않는다. 로그에는 평가 수와 전체 생성 수를 각각 표시하고,
후보 JSON·CSV의 `evaluation_number`에는 유효 평가 순번을 저장한다. SQLite study의
`search_budget` 속성에는 마지막 정상 종료 시 목표·평가 수·생성 수·상한·종료 이유를 저장한다.

`best_v2`는 기존 FeatureSpec/UniverseSpec/WeightSpec 형식이다. 동일 기간·계좌 초기화 조건까지
맞춰 학습 결과를 재현하려면 아래 명령을 사용한다. 기존 runner에서 전체 데이터로 돌린 결과는
이 탐색의 학습 구간 결과와 기간이 다르므로 직접 비교하지 않는다.

```powershell
py scripts/research/search_strategies_v2.py --config-json $s --phase replay --candidate-json data/research/strategy_search_v2/sol_1h_tpe_sortino_train60_eval40_dd50_scored_v2/best.json
```

데이터와 생성 결과는 기존 `/data/` Git 제외 정책을 따른다. 기존 수동 전략·백테스트·라이브
실행 명령은 유지한다. 선물 공통 연결부의 비용·청산 수정은 기존 선물 그리드·검증에도 적용된다.
코드가 바뀐 이전 탐색 결과는 새 결과와 섞어 이어가지 않고 새 `--out-dir`에서 실행한다.
자동으로 실제 주문이나 공개 저장소 업로드를 수행하지 않는다.

## 횡단면 피처 IC 분석 v2

`scripts/research/analyze_cross_section_features_v2.py`는 v2 Feature Spec과 wide cache로 시각마다 종목 간
피처 순위와 미래 수익률 순위의 상관(Spearman IC)을 계산하는 연구 도구다. 피처는 백테스트와 같은
`build_feature_frames_from_cache`로 만든다. grid·백테스트·라이브 경로는 바꾸지 않는다.

```powershell
py scripts/research/analyze_cross_section_features_v2.py --source-cache-dir data/futures/binance/archive_universe/1h/cache_observed/wide `
  --feature-spec-json <features.json> --universe-spec-json <universe.json> --forward-horizons 24,168 `
  --label-start next_open --sample-hours 0 --bootstrap-reps 1999 --feature-chunk-size 4 --save-ic-series --out-dir <out>
```

| CLI 옵션 | 기본값과 의미 |
|---|---|
| `--forward-horizons` | `6,12,24,42`(봉 수). 1h 연구에서는 필요한 길이를 직접 지정한다. |
| `--subsets` | `base,selected`. `none`은 가격이 있는 모든 종목, `base`·`selected`는 universe spec의 기본 적격·최종 선택 마스크. |
| `--label-start` | `close`: `price[t+h]/price[t]-1`(기존). `next_open`: `open[t+1+h]/open[t+1]-1`로, t 종가 신호를 다음 봉 시가에 체결하는 백테스트 시점과 맞다. 시가 열은 `--open-column`(기본 `opening_price`). |
| `--sample-every` / `--sample-hours` | `1` / 없음. IC를 계산할 행만 고른다. 피처·레이블은 모든 봉으로 계산한 뒤 고른다. `--sample-every N`은 첫 행부터 N봉마다, `--sample-hours 0`은 UTC 00시 봉만. 둘은 함께 쓰지 않는다. |
| `--bootstrap-reps` | `0`(끔). 켜면 199 이상. 각 IC 시계열과 상하위 스프레드 시계열에 이동 블록 부트스트랩을 적용해 양측 p값과 IC 95% 구간을 낸다. |
| `--block-bars` | `0` = 해당 레이블 길이(h). 블록 길이(봉)를 샘플 간격으로 나눠 올림한 행 수(`block_rows`)를 쓴다. 예: h=168, UTC 00시 샘플 → 7행. 데이터가 블록 두 개 미만이면 p값은 NaN. |
| `--bootstrap-seed` | `0`. 가설별 시드는 이 값과 subset·horizon·피처 이름으로 정하므로 피처 순서·청크와 무관하게 재현된다. |
| `--feature-chunk-size` | `0` = 기존처럼 모든 spec을 한 번에 계산. N이면 분석 피처 N개와 그 선언된 조상 spec만 묶어 계산한 뒤 샘플 행만 남기고 버린다. 결과는 같다. 공통 조상은 청크마다 다시 계산하므로 시간이 늘고, 최대 메모리는 조상이 가장 많은 청크가 정한다(그래프가 계산 중 조상 프레임을 모두 유지). universe 마스크는 universe spec이 참조하는 피처와 조상만 따로 계산한다. |
| `--rank-autocorr-lag` | `1`(샘플 행). 피처 순위의 자기상관. 회전율 판단용이며, 매 봉 샘플에서는 1봉 간격이다. |
| `--save-ic-series` | 끔. 켜면 `feature_ic_series.parquet`(timestamp, subset, horizon, feature, ic, q_spread)를 쓴다. |

`feature_ic_summary.csv`의 기존 열(`n_ic`\~`pearson_ic_mean`)은 의미가 같다. `spearman_ic_t`는 단순 평균/표준오차이므로
겹치는 레이블과 매 봉 샘플에서는 유의성을 크게 부풀린다. 판단에는 다음 추가 열을 쓴다.

- `spearman_ic_p_boot`, `spearman_ic_ci_low/high`: 블록 부트스트랩 결과.
- `spearman_ic_q_by`: 결과 표의 모든 피처 × horizon × subset 행을 한 묶음으로 Benjamini-Yekutieli 보정한 값(`analyze_time_series_features_v2.by_adjust` 재사용).
- `q_spread_mean`, `q_spread_p_boot`, `n_q_spread`: 시각마다 최상위 분위 평균 수익률 − 최하위 분위 평균 수익률의 평균과 p값. `feature_quantile_returns.csv`의 전체 풀링 평균과 다르다.
- `rank_autocorr_mean`, `block_rows`.

`summary.json`에는 레이블 시점, 샘플 설정과 샘플 행 수, 부트스트랩·FDR·청크 설정을 기록한다.

## 선물 팩터 교차 통계 v2

`scripts/research/analyze_factor_intersections_v2.py`는 선물 시간봉 wide 캐시에서 매일 UTC 23시의 조합별 수익을 비교한다. 개별 피처 IC 분석은 기존 횡단면 분석기를 사용한다.

```powershell
py scripts/research/analyze_factor_intersections_v2.py --start 2022-01-01 --validation-start 2024-01-01 --end-exclusive 2025-01-01 --out-dir data/research/intersections_example
```

- UTC 날짜 경계는 시작 포함, 끝 제외다. 각 기간 안에서 다음 날 시가 진입과 종료 시가를 모두 관측할 수 있는 신호만 사용한다. `--days 1,3,5`는 보유 일수다.
- `--signal-hour H`(기본 23, 0\~23)는 지표를 읽는 UTC 시각 행이다. 지표 입력 전체를 23−H시간 늦춰 읽으므로 시점 지표는 H시 행 값이고, 기간 합·평균은 H시 행에서 끝나는 24시간 단위로 묶인다. 진입·종료 시가(다음 날 00시), 보유 중 펀딩 지급, 진입·종료 거래 가능 판정은 바뀌지 않는다. 신호일의 거래 가능 여부는 H시 행으로 판단한다.
  - 기본 23시는 가격 지표가 23시 봉 종가, 즉 00:00까지의 값을 쓰고 같은 00:00 시가에 진입해 실행 여유가 없다. 예: `--signal-hour 22`면 가격 지표는 23:00 종가까지 쓰고 1시간 뒤 진입한다.
  - 롱숏비·OI·상위 트레이더 지표는 수집기(`binance_futures_collector_v2.py`)가 5분 늦춘 시각에 넣으므로, H시 행은 (H−1)시 55분 스냅샷이다.
- `--factors` 기본 순서는 lsr,oi_change,return,turnover,variance,impact,lsr_change,oi_to_turnover,acceleration,turnover_change,variance_change,impact_change다. 쉼표로 부분 목록을 지정할 때 `--max-active`도 팩터 수 이하로 지정한다. 전체 입력 열은 기본 캐시와 동일해야 한다.
- `--window 7`일 기준 계정 롱숏비 수준, OI 수량 변화율, 단순수익률, USDT 거래대금 합, 시간 로그수익 제곱합, 시간 절대수익률/거래대금 합을 쓴다. 이어 롱숏비 로그 변화, OI 평가액/기간 거래대금, 직전 기간 대비 수익률 차이, 대금·분산·가격충격의 직전 기간 대비 로그 비율이다.
- 선택 지표 20개는 `--factors`에 이름을 넣을 때만 읽고 계산한다(예: `--factors lsr,top_lsr,taker,funding,turnover`). 기본 12개 실행과 code는 바뀌지 않는다. 모두 신호 시각(`--signal-hour`, 기본 UTC 23시) 행까지의 관측값만 쓴다.
  - `top_lsr`: 상위 트레이더 계정 롱숏비(`top_long_short_account_ratio`)의 신호 시각 값. `top_pos`: 상위 트레이더 포지션 롱숏비(`top_long_short_position_ratio`)의 신호 시각 값. 0 이하는 결측이다.
  - `taker`: 시장가 매수/매도 거래량비(`taker_long_short_volume_ratio`)의 최근 `--window`일 시간값 평균. 결측과 0 이하 시간은 빼고 평균한다.
  - `funding`: 최근 `--window`일 동안 실제 정산된 `funding_rate`의 평균. 정산이 없는 시각은 0으로 채우지 않고 빼며, 정산이 하나도 없으면 결측이다.
  - 두 `window` 평균은 관측된 시간만으로 계산하므로 기간 일부가 비어도 값이 나온다. 단 처음 `--window`일은 기존 지표처럼 결측이다.
  - `age`: 캐시 전체에서 `trade_price`가 처음 관측된 시각부터 신호 시각까지의 일수(소수). 읽는 구간 시작과 무관하며, 첫 관측 전이면 결측이다.
  - `beta`: 최근 `--window`일 시간별 로그수익의 `BTC/USDT:USDT` 시간별 로그수익에 대한 OLS 기울기. BTC가 `--exclude`로 거래 대상에서 빠져도 기준으로 읽는다. 두 수익이 모두 있는 시간이 `24 × window`의 절반 미만이면 결측이다.
  - `max_ret`: 최근 `--window`일 안의 매 시각에서 잰 24시간 수익률(`price_t / price_{t−24} − 1`)의 최댓값.
  - `dist_high`: 신호 시각 가격 ÷ 최근 90일(고정) `high_price` 최댓값 − 1. 이 지표를 쓰면 시작일 앞 읽기 구간이 `2 × window + 1`일에서 91일로 늘어난다(`run_factor_survival_v2.py`도 같다).
  - L008 후보 12개(정의 근거: 연구 DB I-ALT-FACTOR-SURVIVAL, L008 절). "하루"는 신호 시각에 끝나는 24시간이고, 90일은 고정이다.
    - 자기백분위 `turnover_selfpct`·`variance_selfpct`·`impact_selfpct`·`funding_selfpct`: 그날의 `turnover`·`variance`·`impact`·`funding` 값이 같은 종목의 최근 90일(그날 포함) 일별 값 중 차지하는 순위. (더 작은 값 수 + 0.5 × 같은 다른 값 수) ÷ (유한값 수 − 1)로 0\~1이다. 유한값이 45개 미만이면 결측이다.
    - `efficiency`: |`window`일 로그수익| ÷ 같은 `24 × window`시간의 |시간 로그수익| 합. `downside_share`: 같은 시간의 시간 로그수익 제곱합 중 음수 수익 제곱합 비중. 둘 다 분모가 0이거나 시간이 하나라도 비면 결측이다.
    - `drawdown_w`: 최근 `24 × window`시간 종가에서 창 안 누적 최고가 대비 하락률(가격 ÷ 그때까지 최고가 − 1)의 최솟값. 창 밖 가격은 보지 않으며, 시간이 하나라도 비면 결측이다.
    - `turnover_conc`: 최근 `window`일 중 하루 거래대금 최대 ÷ `window`일 거래대금 합.
    - `days_since_high`: 최근 90일 `high_price` 최댓값이 나온 시각부터 신호 시각까지의 일수(시간 ÷ 24). 같은 최고가가 여러 번이면 가장 최근 시각을 쓴다.
    - `dist_low`: 신호 시각 가격 ÷ 최근 90일 `low_price` 최솟값 − 1.
    - `dist_ath`: 신호 시각 가격 ÷ 캐시 첫 관측부터 신호 시각까지의 `high_price` 최댓값 − 1. 읽는 구간 밖도 본다. 한계: 캐시 시작 전에 상장한 종목은 캐시 시작 이후 최고가 기준이다.
    - `new_high_count`: 최근 `window`일 중 그날 `high_price` 최댓값이 직전 90일(그날 제외) 최고가보다 큰 날 수. 같으면 세지 않고, 직전 90일 값이 없는 날도 세지 않는다.
    - 읽기 구간: `days_since_high`·`dist_low`를 쓰면 91일, 자기백분위와 `new_high_count`를 쓰면 `90 + window + 1`일로 늘어난다(`run_factor_survival_v2.py`도 같다).
  - 커버리지: `top_*`는 2022년에 시간당 약 17종목만 있어, 함께 쓰면 선택 팩터가 모두 유효한 공통 종목이 2023년 전까지 크게 줄어든다. 실행은 막지 않으므로 출력의 avg_n(평균 신호 종목 수)으로 확인한다.
- `--export-factors`는 수익률 계산 없이 `--out-dir`에 factors.parquet(date, market, `--factors` 순서의 팩터 열)와 settings.json만 쓰고 끝난다. 겹침·상관 분석용이다.
  - 행은 `--start`부터 각 날 신호 시각에 거래 가능한 종목이다. `--exclude` 종목은 빠진다. date는 신호가 있는 UTC 날짜다.
  - 팩터마다 결측을 그대로 둔다(선택 팩터가 모두 유효한 종목만 남기지 않는다). `--window`마다 따로 실행한다. `--fast`·`--portfolio-side`와 함께 쓸 수 없고, 필수 인자 `--validation-start`는 쓰지 않는다.

```powershell
py scripts/research/analyze_factor_intersections_v2.py --start 2022-01-01 --validation-start 2024-01-01 --end-exclusive 2026-10-28 --signal-hour 22 --window 7 --factors return,turnover,efficiency,dist_ath --export-factors --out-dir data/research/factor_export_w7
```

- `--fast` 경로는 code를 float64로 저장하므로 `--ranges`(또는 `--quantiles`) 구간 수와 `--max-active`로 만들 수 있는 가장 큰 code가 2⁵³ 이상이면 실행 전에 거부한다. 예: 16개 지표에 `--ranges nine`과 기본 `--max-active 4`는 거부되고, 16개 지표에 기본 3분위는 허용된다.
- 기본 BTC 제외, 선택한 팩터가 모두 유효한 거래 가능 종목의 평균동률 백분위로 나눈다. 기본 `--quantiles 3`, `--max-active 4`이며 기존 NumPy 경로는 분위 수의 동시 조건 수 거듭제곱이 1024 이하다. CSV code는 문자열로 읽는다. 0은 미사용이며 등분할은 1부터 낮은 순이다.
- `--fast`는 Numba와 threadpoolctl을 사용해 비트 교집합으로 계산한다. 기존 등분할에도 사용할 수 있다. `--threads 2`는 Numba·BLAS 스레드 수, `--batch-size 2048`은 조합 묶음 크기, `--chunk-size 16`은 캐시를 읽는 종목 묶음 크기다. 동시 조건 수는 지정한 팩터 수 이하다.
- 고속 경로의 `--ranges nine`은 등분할 대신 코드 1\~4에 하위 10·30·50·70%, 5\~8에 상위 70·50·30·10%, 9에 중위 ⅓을 할당한다. 예를 들어 `--ranges 0:0.2,0.6:1`은 하위 20%와 상위 40%다. 최대 9개 구간을 지정 순서대로 쓰며 하한 제외·상한 포함이다. 구간이 겹쳐도 한 조합에서 같은 팩터는 한 번만 쓴다.
- 고속 경로의 기본 출력은 전체 탐색 행과 선정 후보 검증 CSV다. `--eligible-only`는 검정 대상 탐색 행만 남기고, `--significant-only`는 그중 전체 보유기간·조합 보정 p≤0.05인 탐색 행만 남긴다. 두 옵션을 함께 주면 후자를 적용한다. 선정한 후보의 검증 결과는 검증 p값과 관계없이 모두 기록한다. `--parquet`은 train.parquet·validation.parquet에 Zstandard 압축으로 기록한다.
- `--fast --significant-only --parquet`은 매 배치까지 누적한 최대 통계량으로 이미 탈락한 행을 임시 저장에서 제외한다. 검정 대상과 최종 보정은 동일하다. 임시 공간은 보류한 행당 약 96바이트와 배치 헤더, 선정 후보 임시 CSV 등에 사용한다. 배치 크기를 줄이면 작업 배열이 작아지며 전체 메모리 상한은 입력 데이터 크기에도 의존한다.
- `--significant-only`의 screen_summary.json은 보유시간별로 처리 수, 출현 빈도 미달 → 평균 종목 수 미달 → 통계량 계산 불가 순으로 집계한 탈락 수, 검정 수, 보정 탈락 수, 최종 선정 수를 기록한다. excess_histogram은 검정 대상의 평균 초과수익률 분포로, excess_edges 경계값은 오른쪽 칸에 포함한다. scratch_bytes는 탐색 임시 배열의 크기다. 탈락한 개별 조합의 수치는 settings.json과 동일한 입력으로 저장 제한을 풀고 다시 계산한다.
- train.csv는 전체 탐색, validation.csv는 탐색 보정 p≤0.05 후보, settings.json은 실행 인자다. net은 관측 펀딩 포함 비용 전 롱 수익률, excess는 당일 공통 종목 평균 대비 차이다. 양 끝 거래 불가나 가격 결측은 빠지므로 missing을 확인한다.
- 탐색 시 평균 신호 종목 수 5 이상, 유효일 비율 0.8 이상을 기본으로 한다. 중심화 초과수익의 14일 블록별 부호를 4,999회 공동 무작위화해 전체 조합과 보유기간의 양측 최대 통계량으로 보정한다. 검증은 선정된 후보끼리 다시 보정하며 검증의 종목 수 등은 eligible_v로 별도 표시한다.

#### 일별 포트폴리오 선별

- 위 명령에 `--fast --portfolio-side short --asset-cap 0.2 --cost-bps 7`을 추가한다. 방향은 `long`, `short`, `both` 중 선택한다. 생략하면 기존 사건 분석을 사용한다. `--ranges`도 지원한다. `--parquet`, `--significant-only`, `--eligible-only`는 함께 쓸 수 없다.
- `--portfolio-side both`는 전수 탐색 시 데이터와 종목 선별을 공유하고 롱·숏 계좌를 독립 평가한다. 거래비용·손익·파산 판정과 상관 중복 제거·상위 후보 선정은 방향별로 처리한다. 결과는 출력 폴더의 `long/`, `short/`에 각각 저장한다. 한쪽의 적격 후보가 없으면 해당 방향의 CSV는 헤더만 남는다. 두 방향을 결합한 계좌 성과는 별도 백테스트로 계산한다.
- 학습과 검증은 각각 현금으로 시작한다. UTC 23시 신호를 다음 날 시가에 적용하며 마지막 시가 정산이 가능하도록 모든 보유기간에 같은 신호 종료일을 쓴다. 진입 시 거래 가능한 종목을 동일가중하고 최근 h일의 목표를 평균한다. 빈 날은 현금이다. 종목별 목표 절댓값은 평균 후 `--asset-cap`(기본 1, 0 초과 1 이하)으로 제한하며 잔액은 재분배하지 않는다.
- 전일 수량의 당일 시가 평가액을 계좌 자산으로 나눈 비중과 새 목표의 차이에 편도 `--cost-bps`(기본 7, 0 이상 10000 미만)를 적용한다. 마지막 정산도 포함한다. 매일 재조정하며 관측 펀딩은 진입 시각 제외, 종료 시각 포함이다. 확인된 계약 종료 또는 미확인 계약의 관측 종료 직전 시간봉 시가로 정산한다. 시간봉 내 청산, 미체결, 수량 단위, 미관측 펀딩은 별도 정밀 검증이 필요하다.
- 학습에서 평균 신호 종목 수와 발생일 비율을 적용하고 보유기간별 일평균 로그수익의 순위로 각 5천 개까지 유지한다. 순위 비율 상위 5천 개에서 이미 채택한 전략과 일별 순수익 상관이 `--corr-limit`(기본 0.7, 0 초과 1 이하) 이상이거나 수익이 상수인 후보를 제외한다. `--top-k`(기본 100, 1\~5000)개까지 검증한다. 이 경로는 순위 탐색용이며 p값을 계산하지 않는다.
- `portfolio_settings.json`에 설정과 학습 집계, `portfolio.csv`에 학습 순위와 동일 후보의 검증값(`v_`)을 저장한다. code는 앞자리 0을 포함한 문자열이다. 수익률과 MDD는 소수, turnover는 일별 매매대금/자산 합, funding은 일별 펀딩 기여율 합, worst_half_log는 부분 반기를 포함한 달력 반기별 평균 로그수익의 최솟값이다. status는 0 정상, 1 보유 중 자료 결측, 2 일별 자산 소진 또는 비정상 수익이다. 학습에서 1·2는 제외하고 검증에서는 상태를 표시한다.

- `maxT_draws.npz`에 탐색(train)과 검증(validation)별 최대 절대 통계량을 무작위 추첨 순서로 저장한다. 검증이 없으면 validation 배열을 생략한다. 기존 기준으로 p값을 재계산할 때는 배열을 정렬해 adjusted_p에 전달한다. 검정 대상 추가 시에는 동일 기간·달력 블록·시드·반복 수·부호표에서 새 후보를 계산하고 정렬 전 반복별 최댓값을 합친다. 탐색 후보가 달라지면 검증 대상도 다시 확인한다.

#### 생존 판정 도구 (`run_factor_survival_v2.py`)

같은 포트폴리오 커널로 기간·코인 절반·관찰 기간·보유 기간별 조합 생존과 가짜 세상 묶음 검정을 한 번에 돌린다. config 키 전체와 판정 규칙은 스크립트 첫 설명문에 있다. 아래는 결과 범위를 바꾸는 선택 키다.

- `eligibility`(기본 `"all_factors"`): 기본은 `factors`가 모두 유한한 코인-일만 시험 대상이다. `"code_factors"`는 신호 시각에 거래 가능한 코인을 모두 넣는다.
  - 각 팩터의 구간은 그 팩터가 유한한 코인 안에서 순위를 잡는다. 조합은 자기가 쓰는 팩터만 유한하면 그 코인을 고를 수 있다.
  - 기준(all-zero 코드, 알트 평균)은 그날 진입 가능한 모든 코인의 동일가중이다. 가짜 세상 검정·블라인드 검정력도 같은 경로를 쓴다.
  - 무한값은 결측으로 바꾼다. 상장 직후 코인처럼 일부 팩터만 비는 코인-일이 들어오므로 `split_counts.csv`의 평균 코인 수가 늘어난다.
- `combinations`의 `{"sequential": {"cell": ["turnover", "return"], "quantiles": 3, "top_n": 10}}`: 라이브식 순차 선별 조합군이다. 다른 규칙과 한 실행에 섞을 수 있다.
  - `cell` 팩터마다 전체 순위로 `quantiles`분위를 나눈다. 칸마다 나머지 팩터(`rank_factors`로 지정 가능) 하나로 줄을 세워 하위(`low`) 또는 상위(`high`) `top_n`개를 고른다. 칸에 `top_n`개보다 적으면 모두 고른다.
  - 분위와 동점은 v2 엔진의 `sequential` 필터(`scope` global 분위 → filtered `top_n`, rank "first", 동점은 종목 열 순서)와 같다. 일반 교집합 조합의 평균순위 분위와는 경계가 조금 다르다.
  - 순위 팩터가 결측인 코인은 그 칸의 순위에서 빠진다.
  - 코드 표기: `seq:turnover1-return3:impact:low10`. 13개 팩터에 기본값이면 9칸 × 11개 × 2방향 = 198개다.
  - `quantiles` 기본 3(2\~9), `top_n` 기본 10이다.
- `combinations`의 `conditional`은 이전 단계에서 고른 종목 안에서 다음 팩터의 분위 순위를 다시 계산한다. 각 단계에 `factors`를 생략하면 전체 설정 팩터 중 해당 경로에서 아직 쓰지 않은 팩터를 모두 시도한다. `depths`를 생략하면 끝 단계까지 적용한 결과만 평가한다.

  ```json
  {"conditional": {
    "stages": [
      {"factors": ["return"], "quantiles": 3},
      {"factors": ["taker", "oi_change"], "quantiles": 2},
      {"quantiles": 4, "bucket_values": [1], "ascending": false}
    ],
    "depths": [1, 2, 3]
  }}
  ```

  - 단계별 `quantiles`는 2 이상의 정수이며 기본값은 3이다. `bucket_values`를 생략하면 모든 분위 칸을 각각 평가한다. 지정하면 1부터 시작하는 해당 칸을 한 그룹으로 합쳐 다음 단계에 넘긴다. `ascending`의 기본값은 `true`다. 내림차순 4분위의 `[1]`은 상위 25%, 내림차순 20분위의 `[1, 2, 3]`은 상위 15%다.
  - 분위 경계와 동점은 v2 그리드의 `scope: "filtered"` 분위 정렬과 같다. 결측은 해당 단계의 순위에서 제외한다. 종목 수가 적으면 일부 칸은 비어 있고, 내림차순 첫 분위와 오름차순 마지막 분위의 종목 수가 다를 수 있다. `avg_n`과 `coverage`로 표본을 확인한다.
  - 코드에 순서·분위 수·선택 칸·오름차순 여부를 남긴다. 예를 들어 `cond:return:1/3:asc>taker:2/2:asc`다. 순차 Top N 및 독립 교집합 규칙과 함께 사용할 수 있다. 포트폴리오 평가에는 기존 일별 신호·보유·거래비용·펀딩 규칙을 적용한다.

## 시계열 피처 예측력 분석 v2

`scripts/research/analyze_time_series_features_v2.py`는 기존 wide cache와 v2 피처 계산을 재사용하는 **연속형 상관·회귀 분석기**다. 종목 간 순위를 비교하는 `analyze_cross_section_features_v2.py`와 달리, 각 종목의 시간 흐름에서 피처 수치와 미래 수익률의 관계 및 검증 기간 예측오차를 측정한다. 기존 grid/백테스트/라이브 실행 경로는 변경하지 않는다. 반복 사용을 위한 범용 도구이며 특정 전략용 임시 스크립트가 아니다.

BTC 5분봉 기본 실행:

```powershell
py scripts/research/analyze_time_series_features_v2.py --source-cache-dir data/futures/binance/BTCUSDT/5m --out-dir data/research/time_series_features_v2/btc_5m_continuous
```

기본 분석:

- 특정 가격 이평 조합이나 상승/하락 추세 규칙을 기본 가정으로 두지 않고, 최근 등락률·변동성·상대 거래량으로 시장 상태를 측정한다.
- 측정 기간은 약 **15분·1시간·4시간·24시간**이다. 봉 간격으로 올림하고, 표준편차 계산을 위해 최소 2봉으로 제한하며 중복 기간은 제거한다. 5분봉에서는 3 / 12 / 48 / 288봉이다. 이는 사전에 정한 시간 규모이며 최적 기간을 자동 탐색하는 그리드가 아니다.
- `past_return_N`: `종가[t] / 종가[t-N] - 1`. 최근 N봉 등락률.
- `realized_vol_N`: 최근 N개의 한 봉 단순 수익률의 표준편차(`ddof=0`). 연율화하지 않은 한 봉 수익률 변동성이다.
- `relative_volume_N`: 현재 봉 거래량 / 직전 N개 봉 평균 거래량. **분모에서 현재 봉을 제외**한다. 1은 직전 평균과 같은 거래량이다.
- 피처를 분위·고정 임계값으로 나누지 않고 **수치 전체를 연속형 입력으로 사용**한다. 5분봉 기본값은 12개 피처 × 3개 예측 길이 = 36개 관계이며, 탐색/검증 각각 36행을 저장한다. 피처 조합을 전수 탐색하거나 매매 진입선을 최적화하지 않는다.
- 각 피처에 대해 Pearson·Spearman 상관계수를 표시하고, **절편이 있는 단변량 선형회귀**를 별도로 적합한다. 다른 피처의 영향을 통제하는 다변량 회귀나 비선형 곡선 모델은 아니다.
- 종가 시점 t까지 알려진 피처로 **다음 봉 시가 t+1부터 t+1+h 시가까지**의 단순 가격 수익률을 설명/예측한다. 기본 예측 길이는 약 15분·1시간·4시간이며, 봉 간격으로 올림하고 중복 길이는 제거한다. 5분봉은 3 / 12 / 48봉이다.

| CLI 옵션 | 기본값과 의미 |
|---|---|
| `--source-cache-dir` | 필수. `opening_price` 및 피처 원천 parquet가 있는 wide cache. |
| `--out-dir` | 필수. 결과 폴더. 같은 폴더로 다시 실행하면 같은 이름의 결과 파일을 갱신한다. 비교 실험은 다른 출력 폴더를 사용한다. |
| `--market-columns` | 생략 시 캐시의 모든 종목. 쉼표로 종목 선택 가능. |
| `--feature-spec-json` | 선택. 기존 v2 Feature Spec JSON list. 생략 시 각 측정 기간의 등락률·변동성·상대 거래량과 중간 계산용 피처를 구성한다. |
| `--features` | 분석할 resolved 피처 이름 목록. 기본값은 내장 시장 상태 피처 전체(중간 계산 제외) 또는 custom spec의 모든 출력. 예: `past_return_12,realized_vol_12,relative_volume_12`. |
| `--lookback-windows` | 쉼표로 구분한 측정 봉 수, 모두 >= 2. 생략 시 약 15분 / 1시간 / 4시간 / 24시간. 예: `3,12,48,288`. custom spec과 동시에 지정하지 않으며, custom 기간은 JSON에서 정한다. 기존 이평용 `--fast-window`, `--slow-window`, `--volume-window`는 제거했다. |
| `--forward-horizons` | 예: `3,12,48`. 봉 수이며, 생략 시 위의 시간 기준 기본값. |
| `--holdout-fraction` | `0.3`. 시간순 앞 70% 탐색, 뒤 30% 검증. |
| `--split-date` | 선택. 검증 시작 신호 시각 UTC. 지정하면 fraction 대신 적용하며 실제 첫 해당 봉으로 올림한다. |
| `--block-bars` | `0`: max(약 24시간 봉 수, 최장 예측 길이 × 2, 최장 내장 측정 기간 × 2). 5분봉 기본값은 576봉(48시간). 직접 지정 시 최장 예측 길이보다 커야 한다. 자동값은 휴리스틱이며 최적 길이 추정 결과가 아니다. custom spec 기간은 자동 추정하지 않으므로 의존성에 맞게 직접 지정할 수 있다. |
| `--bootstrap-reps` | `4999`. 최소 `199`. 결과 p값의 최소 해상도는 `1 / (reps + 1)`이므로 많은 가설을 보정할 때 검정력이 제한될 수 있다. |
| `--min-count` | `100`(최소 3). 탐색 회귀 적합 및 각 분석 기간에 필요한 유효 피처·라벨 쌍의 최소 수. |
| `--min-blocks` | `20`(최소 2). 유효 관측이 있는 시간 블록 수의 하한. |
| `--seed` | `20261030`. 부트스트랩 난수 시드. |

통계 처리와 해석:

- 탐색 표본은 최장 예측 길이에 대해 종료 시가가 검증 시작 봉보다 앞선 경우만 사용한다. 경계의 `최장 horizon + 1`개 신호를 제외하므로 미래 수익률이 검증 기간과 겹치지 않는다. 검증 피처의 과거 계산에는 탐색 구간 데이터를 사용할 수 있다.
- 내장 피처는 후행 계산이다. custom spec도 허용된 후행 transform만 사용할 수 있고, 음수 shift/periods, HMM 같은 전 구간 학습 transform, calendar transform, cross-market source는 거부한다.
- 피처·예측 길이별 유효 탐색 표본에서 피처 평균/표준편차(`ddof=0`)를 구하고 `z = (x - 탐색 평균) / 탐색 표준편차`로 표준화한다. 탐색에서 `예측 수익률 = 절편 + 기울기 × z`를 적합한 뒤, **평균·표준편차·절편·기울기를 모두 고정하여 검증 기간을 예측**한다. 검증에서 다시 학습하지 않는다.
- 각 기간의 `local_slope_pct_per_discovery_sd`는 해당 기간의 관계를 설명하기 위해 별도로 계산한 진단 기울기다. 검증의 local slope는 실제 예측 계수로 사용하지 않는다. `frozen_slope_pct_per_discovery_sd`가 고정한 탐색 계수다. 단위는 피처가 탐색 표준편차 1만큼 증가할 때 미래 가격 수익률의 퍼센트포인트 변화다.
- 예측 기준선은 **같은 탐색 표본의 평균 미래 수익률을 항상 예측**하는 모델이다. 검증 평균으로 기준선을 다시 맞추지 않으며, 회귀와 기준선 모두 같은 검증 관측에서 오차를 측정한다.
- `mse_gain_bps2 = (기준선 MSE - 고정 회귀 MSE) × 10^8`. 양수면 회귀의 평균제곱오차가 작다. 단위는 수익률 bp의 제곱이며, 매매 수익률 bp가 아니다. `r2_vs_discovery_mean = 1 - 회귀 SSE / 기준선 SSE`도 양수면 개선, 음수면 악화다. 일반적인 검증 평균 중심 R²와 기준선이 다르다.
- 시계열을 고정 길이의 연속 블록으로 나누고 **피처·미래 수익률·기준선/회귀 오차를 같은 블록으로 함께 재표집**한다. 마지막 짧은 블록도 포함한다. 이는 non-overlapping paired block bootstrap이며 기존 전략 수익률 uncertainty 스크립트의 stationary bootstrap과는 다르다.
- local 회귀 기울기는 0과 다른지 양측 검정한다. 고정 회귀의 검증 MSE 개선은 0보다 큰지 단측 검정한다. pointwise 95% percentile 신뢰구간과 centered bootstrap p값을 사용하며, 신뢰구간 자체는 다중검정 보정 구간이 아니다. 예측오차의 불확실성은 탐색 모델에 조건부이며 부트스트랩에서 예측 계수를 다시 맞추지 않는다. 탐색 구간 MSE 개선은 학습 성능이므로 유의성 검정을 하지 않는다.
- Pearson·Spearman은 기술통계로 제공한다. 별도의 IID 상관 p값을 사용하지 않고, Spearman도 순위 고정 부트스트랩을 정확한 검정인 것처럼 제공하지 않는다. 현재 통계 검정의 대상은 **선형 기울기와 검증 예측오차 개선**이다. 비선형 관계가 없다는 결론을 내리는 검정이 아니다.
- 모든 종목 × 피처 × 예측 길이를 묶어 Benjamini–Yekutieli(BY) FDR 보정한다. 탐색은 기울기만, 검증은 기울기와 MSE 개선을 합친 가설군으로 보정한다. 기본 탐색 36개/검증 72개 가설이며, 표본 부족 가설도 p=1로 가설군 크기에 포함한다. `qvalue_by < 0.05`가 다중검정 기준이다.
- 표본 수와 시간 블록 수 부족, 탐색/분석 기간의 상수 피처 또는 불안정한 재표집 결과는 `status`로 표시하고 유의확률을 비워 둔다. 겹친 관측 수를 독립 거래 수로 해석하지 않는다.
- 블록 방식도 충분히 안정적이고 약한 의존성을 가진 데이터라는 가정이 필요하다. 다른 블록 길이·연도별 결과를 함께 확인한다. 이미 연구에 사용한 과거 데이터의 시간 분리는 완전히 손대지 않은 신규 검증 데이터가 되는 것은 아니다.

출력:

| 파일 | 내용 |
|---|---|
| `summary.csv` | 피처·예측 길이·기간별 표본 수, Pearson/Spearman 상관, local/frozen 기울기, 기준선/회귀 MSE와 차이, 기준선 대비 R², 기울기·검증 MSE 개선의 신뢰구간/p값/BY q값, 시간 블록 수와 상태. 내장 분석은 `feature_family`, `lookback_bars`, `lookback_time`으로 측정 종류와 기간을 표시한다. |
| `yearly_summary.csv` | 신호 연도별 상관·local 기울기·고정 회귀의 오차에 대한 기술통계. 예측 모델의 재학습이나 연도별 유의성 검정을 하지 않는다. |
| `metadata.json` | `analysis_mode=continuous`, 내장/custom `feature_mode`, 실행 옵션, 피처 정의·spec, 캐시 SHA256, 분석 범위·분리 시각, 피처/예측 길이별 `discovery_models`(평균·표준편차·절편·기울기), 블록·검정 방법과 가설군 크기. timezone 없는 캐시는 UTC로 해석한 사실도 기록한다. |
| `report.md` | 탐색·검증 모두 같은 방향의 기울기로 BY q < 0.05를 통과한 관계와, 그중 고정 예측의 검증 MSE 개선도 보정 후 통과한 관계 수. 음의 기울기도 유효한 예측 방향으로 취급한다. |

분위·추세 분할을 대체했으므로 `--quantiles`, `--regime-feature`, `--regime-threshold`, `--min-event-blocks`, `--round-trip-cost-bps`는 제거했다. 출력에 거래 승률이나 수수료 차감 손익을 표시하지 않는다. 통계적 관계나 예측오차 개선은 수익 전략의 증거와 같지 않으며, 발견한 후보는 기존 v2 백테스트에서 진입·청산과 비용·펀딩·체결을 검증한다. 필수 입력의 누락, 불규칙 시간 간격, 중복 시각은 임의 보간하지 않고 중단한다.

## 팩터 수익률 v2

`scripts/build_factor_returns_v2.py`는 v2 wide cache와 팩터 설정 JSON으로 Fama-French식 팩터의 일별 수익률을 만든다.
유니버스·규모·정렬 특성은 Feature Spec으로 정의하고, 팩터는 설정 항목으로 정의하므로 팩터를 더해도 코드는 바뀌지 않는다.
백테스트 결과표의 다팩터 알파는 이 출력 파일을 `vectorbt_spec.factor_regression`으로 지정해 켠다(아래 "다팩터 회귀"). 국내 주식 4팩터(MKT, SMB, HML, UMD) 설정은 `configs/research/factors_kr_stock_v2.json`이다.

```powershell
py scripts/build_factor_returns_v2.py --config-json configs/research/factors_kr_stock_v2.json   # data/factors/kr_stock
```

| 키 | 의미 (기본값) |
|---|---|
| `source_cache_dir`, `out_dir` | 입력 캐시와 출력 폴더. `--out-dir`로 바꿀 수 있다 |
| `feature_spec` | v2 Feature Spec 목록. 아래 키가 가리키는 피처를 만든다 |
| `universe_feature` | 값이 1인 종목만 정렬·시장 포트폴리오에 넣는다 |
| `size` | `{"feature", "breakpoints"}`. 규모 구간 분위(예: `[0.5]` = 중앙값으로 소형 S·대형 B) |
| `sorts` | 이름별 `{"feature", "breakpoints", "exclude_at_or_below"(선택), "min_valid_fraction"(선택, 0)}`. 규모와 독립 정렬한다. 유효 값이 유니버스의 `min_valid_fraction` 미만인 달은 그 정렬의 포트폴리오를 만들지 않는다 |
| `factors` | `{"name", "kind", "sort"}`. `small_minus_big`(소형 평균 − 대형 평균), `high_minus_low`(최상위 구간 평균 − 최하위 구간 평균, 규모 구간 평균), `low_minus_high` |
| `weighting`, `weight_feature` | `market_cap`(기본, `weight_feature` 비례) 또는 `equal` |
| `return_column` | 보유 수익률 가격. 국내 주식은 `total_return_price` |
| `portfolio_returns` | `v2_engine`(기본): 정렬일 목표 비중을 v2 엔진(vectorbt, 비용 0)으로 실행. `execution_volume_column`을 주면 백테스트의 `execution_availability`와 같이 거래 없는 봉의 주문을 미루고 가격이 끝난 보유 종목을 마지막 가격에 판다. `buy_and_hold`: 정렬일 종가에 마지막 가격으로 사서 다음 정렬일까지 보유(거래 가능 여부 무시) |
| `signal_lag_bars` | `1`. 정렬일 r의 유니버스·규모·특성·비중은 r보다 이 행 수만큼 앞선 값 |
| `min_portfolio_stocks` | `1`. 팩터에 필요한 포트폴리오 중 하나라도 이보다 적은 달은 그 팩터를 `NaN`으로 둔다 |
| `risk_free_rate` | 백테스트와 같은 형식. `RF` 열과 `MKT = MARKET − RF`에 쓴다 |
| `compare_index` | 선택. `{"frame", "column"}` 지수와 시장 포트폴리오의 연수익률·추적오차를 리포트에 남긴다 |

- 정렬일은 매월 마지막 거래일이다(캐시 마지막 행은 보유일이 없어 제외). 팩터 값은 포트폴리오 일별 수익률의 차이다(공개된 Fama-French 일별 팩터와 같은 방식).
- 출력: `factor_returns_daily.csv`(MKT·팩터·RF, 일별 소수 수익률), `portfolio_returns_daily.csv`(MARKET과 정렬별 포트폴리오, 예: `bm_S1` = 소형·B/M 하위),
  `portfolio_formation.csv`(정렬일별 종목 수·분위 경계·커버리지), `portfolio_members.parquet`(정렬일별 종목·비중), `factor_report.json`(팩터별 시작일·연평균·변동성·월간 t값, 월간 상관, 시장 포트폴리오 대 지수).
- 국내 주식 설정: KOSPI 보통주 중 신호일에 거래가 있는 종목, 규모 중앙값 × 특성 30·70% 분위, 시가총액 가중, 수익률은 `total_return_price`, 엔진 실행은 거래량 기준.
  B/M = 공시된 최신 자본총계(`fundamental_total_equity`, 요약재무 `enpTcptAmt`) ÷ 시가총액을 매월 갱신하고 자본 0 이하는 뺀다. 모멘텀은 `trade_price`의 t−252\~t−21 거래일 수익률이다.
  재무값이 있는 종목이 유니버스의 절반을 넘는 2016-04 정렬부터 SMB·HML이 나온다(재무 원천이 2015 사업연도부터).
  은행·보험·증권·기타금융(금융지주 포함, 일반 지주회사 제외)과 리츠는 `custom:financial_sector_flag`로 B/M을 가려
  SMB·HML 정렬에서 뺀다(Fama–French 1992와 같은 처리). 시장 포트폴리오(MKT)와 규모 분위 경계에는 포함한다.
  금융업은 재무 원천에도 2016년부터 일관된 자본총계가 없다.
  자본총계는 연결 기준이면 비지배지분을 포함한다. 숏 다리는 실제로 운용할 수 없는 이론값이고 비용을 넣지 않는다.

## 국내 지수 재현과 규칙 지수

`scripts/research/analyze_kr_index_replication.py`는 시가총액 가중 지수를 다시 계산해 공식 지수와 비교한다. `--top-n`을 주면 같은 자료로 규칙 지수도 만든다. 주지 않으면 재현 결과만 낸다.

| 옵션 | 의미 (기본값) |
|---|---|
| `--top-n` | `0`(끔). 시가총액 상위 N개를 3·6·9·12월 마지막 거래일 종가에 담는다. 조정일 사이에는 수량을 유지한다 |
| `--stock-cap` | 없음. 조정일에 한 종목이 가질 수 있는 최대 비중. 넘는 몫은 나머지에 시가총액 비율로 나눈다 |
| `--breach-cap` | 없음. 분기 중 비상선. 종가 비중이 이 값을 넘으면 `--stock-cap`까지 줄인다(DAX는 15%/20%). `--stock-cap`보다 커야 한다 |
| `--breach-lag` | `3`. 비상선을 넘은 날부터 적용일까지의 거래일 수. 줄이는 비율은 넘은 날 종가로 정한다. 적용일까지 다시 넘는 것은 세지 않는다(DAX 규칙). 그 사이 분기 조정이 오면 분기 조정이 대신한다 |
| `--selection-lag` | `5`. 종목과 비중을 정하는 날과 조정일 사이의 거래일 수. 정하는 날 거래가 없던 종목은 뽑지 않는다 |
| `--return-source` | `adjusted`(수정주가) 또는 `total_return`(현금배당 포함) |

- 출력: `rule_<이름>_daily.csv`(지수, 가장 큰 종목과 비중, 상위 두 종목 비중), `rule_<이름>_changes.csv`(조정일, 이유, 종목 수, 편도 회전율, 조정 전후 최대 비중). 거래비용은 넣지 않는다.
- 비중 규칙은 `lib/weights_v2.py`에 있고 백테스트의 `weighting: "proportional"`과 같은 코드다. 설정 파일로 돌리려면 설정 레퍼런스의 해당 절을 본다.
- 유동비율 자료가 없어 전체 상장주식수로 계산한다. 상장폐지되거나 다른 시장으로 옮긴 종목은 마지막 값으로 다음 조정일까지 둔다.

## 연구 DB 기록 (`--research-exp-id`)

`scripts/run_cross_section_grid_v2.py --research-exp-id E-YYYY-MM-DD-NN [--research-db 경로]`는 grid를 실행한 뒤
결과 폴더의 성공한 후보마다 평가값을 연구 DB(`lib/research_db_v2.py`, 기본 `data/research_db/research.sqlite`)의
`cells`에 기록한다. config의 결과·성과 계산은 바꾸지 않는다. 옵션이 없으면 DB를 열지 않는다.
config가 `configs/research/` 아래인데 이 옵션이 없으면 경고만 출력하고 실행은 계속한다.

- 실험 번호는 먼저 `scripts/research/research_db_v2.py prereg`로 받는다. 없는 번호면 백테스트 전에 중단한다.
- 평가는 `backtest/equity_curve.parquet`(또는 `.csv`)의 일말 값 수익률로 한다. 기간은 실험의 `select_start`\~`select_end`이고, 비어 있으면 전체 기간이다.
  값은 평균(bp), Newey-West t(lag 10), 샤프(√365), MDD, 3등분 평균, 연도별 수익률, 라이브 기준 run과의 상관이다.
  상관은 라이브 run의 `2021-12-31` 이후와 겹치는 날이 30일 이상일 때만 계산한다.
- 사전 등록한 통과 기준(`bar_json`: `metric`·`op`·`value`, 선택 `thirds`)으로 `passes_bar`를 채운다.
- 후보 파라미터는 config의 `grid`·`run_name_template`에서 실제로 바뀌는 값만 저장한다.
  `source_cache_dir`는 `datasets`에 지문(`manifest.json` SHA-256, 없으면 parquet 목록)과 함께 등록한다.
- 이미 끝난 결과는 `research_db_v2.py backfill --exp ... --out-dir ... [--config ...]`로 같은 방식으로 기록한다.
  같은 칸을 다시 기록하면 덮어쓴다.
  - `--runs a,b`: 그 run만 기록한다. 같은 폴더의 다른 칸은 건드리지 않는다.
  - `--eval-start`/`--eval-end`: 이번에 기록하는 칸만 이 구간으로 평가한다. 자료가 늦게 시작하는 칸에 쓴다.
    구간은 `cells.eval_window`에 남아 이후 다시 기록할 때(grid 자동 기록 포함)도 쓰인다. `--reset-eval`이면 실험 구간으로 되돌린다.
  - 다시 기록할 때 빠진 칸(실패·곡선 없음)은 지운다. 후보(`candidates.defining_cell_id`)가 가리키는 칸은 남기고 `kept`로 알린다.

  ```
  research_db_v2.py backfill --exp E-2026-12-18-04 --out-dir data/grid/alt_kimchi_short_1h_cross_numba_v2 \
      --runs kimE_lsrlong_cash10000 --eval-start 2022-01-01
  ```
- 입력 검사:
  - `add-idea`·`add-candidate`·`tag-add`는 비슷한 이름을 거부하고, `--force [이유]`가 있으면 만든다.
    - `--force`로 만든 짝은 이유(없으면 `created with --force`)와 함께 `similar_names_ok`에 남고, `check`는 "확인됨"으로 따로 보여 준다.
    - 이미 있는 짝은 `similar-ok --group "tag structure" --name long --other long_short_pair --reason 이유`로 확인 표시한다. `--group`은 `check`가 출력하는 이름(`idea`, `candidate`, `tag <갈래>`)이다.
    - 비교 범위: 아이디어 전체, 후보 전체, 태그는 같은 갈래.
    - 비슷함의 기준: 소문자로 바꾸고 `_`·`-`를 빼면 같은 이름이다. 또는 `_`·`-`로 나눈 단어 목록에서 한쪽이 다른 쪽의 앞이나 뒤와 같다.
      예: `upbit`\~`upbit_krw`, `I-KIMCHI`\~`I-KIMCHI-SHORT`. 단어가 중간에만 겹치는 `short`·`long_short_pair`는 비슷하지 않다.
  - `tag-add`는 `--description`이 필수다. 설명은 `tag-describe`로 고친다.
  - `add-candidate --date YYYY-MM-DD`는 실제 등록일을 `created_at`과 첫 상태 기록에 쓴다. 이미 넣은 후보의 날짜는 `candidate-date --id --date`로 고친다.
- 목록: `list ideas|experiments|candidates|tags [--status] [--idea] [--ledger]`. 실험은 기록된 칸 수와 판정을, 태그는 설명·상태·사용 횟수를 보여 준다.
- 노트 연결:
  - 노트 절 제목 끝에 `[E-번호]` 또는 `[E-번호, E-번호]`를 붙이면, `index-notes` 뒤 `search E-번호`로 그 절을 찾는다.
  - `note_ref`는 `경로` 또는 `경로#제목 일부`로 적는다. 선택 사항이다. 새 실험은 노트 없이 DB 절로만 기록해도 된다.
  - `update-idea --note none`, `verdict --note none`은 `note_ref`를 비운다. 빈 값을 주면 기존 값을 그대로 둔다.
- `check`가 찾는 것:
  - 판정 없는 실험
  - 칸 0개 실험, 기록된 칸 수와 `n_cells`가 다른 실험
  - 비슷한 이름
  - 기록 글 없음: 실험에 붙은 DB 절도 `note_ref`도 없음
  - `note_ref` 문제: 파일이 없고 그 노트를 옮긴 기록도 없음, 제목 일부 없음, DB 절이 없는데 실험 번호가 붙은 제목도 없음
  - 끊긴 노트 링크(`dead_links`): DB 절 안의 링크 중 파일이 없는 것(옮긴 노트면 `relink` 안내), 노트 파일 안의 링크 중 옮긴 뒤 지운 노트를 가리키는 것. 코드 안의 링크는 보지 않는다.
  - 후보가 가리키는 칸 없음
  - 설명 없는 태그, 나눈 뒤 다시 분류할 태그 연결
  - 없는 그림 파일
  - 참고 출력:
    - `notes/trial_ledger.csv`의 `n_raw`(맨 앞 숫자, `32,760`처럼 천 단위 쉼표 포함)와 DB에서 시도로 센 칸(`counts_as_trial`) 합 비교
    - 확인된 비슷한 이름(`similar_names_ok`)
    - 옮긴 뒤 지운 노트를 가리키는 `note_ref`(`notes_moved`): 노트를 옮긴 기록(`sections.source`)이 있으면 문제로 보지 않는다
- 아이디어 상태(`add-idea`/`update-idea --status`, `list ideas --status`): `exploring`, `rejected`, `watch`, `candidate`, `live`, `archived`(지난 연구: 기각도 라이브도 아님).
- 실험 기록(스키마 3): 연구 DB는 기록·검색용이다. 사전등록 잠금은 없다.
  - 통과선 `--bar`는 선택이다. 없으면 칸은 기록만 하고(`passes_bar` 비움), 판정은 `record`(기록만)로 둘 수 있다.
  - `amend --exp --field hypothesis|bar|n_cells|select_start|select_end|counts_as_trial --new --reason [--seen-results yes|no]`로 고친다.
    - 이전 값·새 값·이유·날짜(·결과를 본 뒤인지)가 `experiment_changes`에 쌓인다.
    - `--field bar --new none`이면 통과선을 지운다. 통과선을 바꾸면 기록된 칸의 `passes_bar`를 다시 계산한다.
    - 이미 있는 판정을 `verdict`로 바꾸면 이전 판정도 이력에 남는다.
  - 칸이나 판정이 있는 실험은 지우지 못한다.
- 연구 글(스키마 3):
  - `section-add --target kind:id [--target ...] --kind 종류 --title --body|--file a.md`로 절을 붙인다.
    - 대상은 `idea`, `experiment`, `candidate`, `decision`이고, 한 절을 여러 대상에 붙일 수 있다.
    - 종류는 `section_kinds` 표에 있다: `prereg`, `method`, `result`, `interpretation`, `limitation`, `next`, `diagnostic`, `rationale`, `memo`. 새 종류는 `section-kind-add`로 넣는다.
  - `section-edit --id --reason`은 이전 글을 `section_revisions`에 남긴 뒤 바꾼다. 다른 방법으로 고치거나 지우는 것은 트리거가 거부한다.
  - `section-target --id --reason [--add kind:id ...] [--remove kind:id ...]`는 이미 있는 절을 다른 대상에 더 붙이거나 뗀다.
    - 바꾼 내용·이유·시각은 `section_target_changes`에 남는다(추가만 가능).
    - 대상이 하나도 남지 않게 떼는 것은 거부한다.
  - `decision-add --date --question --decision --reason --link kind:id`는 `D-YYYY-MM-DD-NN` 결정을 남긴다.
  - `figure-add --target kind:id --path --caption`: 그림은 `notes/assets/research/<아이디어 id>/`에 둔다.
  - `show-idea --id [--out 파일]`, `show-exp --exp [--out] [--json]`은 절·고친 이력·칸 표·그림·결정을 markdown으로 출력한다. `show-section --id`는 절 하나를 출력한다.
  - `import-note --file 노트 --idea I-... [--report 보고서.json]`은 옛 노트를 옮긴다. 노트 파일은 바꾸지 않는다.
    - `#`/`##` 제목 단위로 나눈다. 제목 끝에 `[E-..]`가 있으면 그 실험(여러 개면 모두)의 절이 되고, 종류는 제목 낱말로 정한다.
    - 실험 번호가 없는 절은 지정한 아이디어의 `memo`가 된다.
    - 그림 링크는 `figures`에도 넣는다.
    - 아래 글도 실험 번호도 없는 제목(노트 맨 위 `#` 제목 등)은 절을 만들지 않고 보고서 `skipped_empty`에 적는다.
    - 보고서는 원문과 옮긴 글(건너뛴 제목 포함)의 글자 수(공백 제외)·표 줄·그림·링크 수를 비교한다.
    - 보고서의 `note_links`에는 다른 노트로 거는 링크와, 그 노트를 이미 옮겼는지가 들어간다.
  - `relink [--dry-run]`: 이미 옮긴 노트로 거는 링크를 `db:section/<번호>`로 바꾼다.
    - `#제목` 앵커가 있으면 제목이 맞는 절로, 앵커가 없으면 그 노트의 첫 절로 바꾼다.
    - 맞는 제목이 없는 앵커(`###` 제목 등)와 코드 안의 링크는 바꾸지 않는다.
    - 아직 옮기지 않은 노트로 거는 링크는 그대로 두고 목록으로 보여 준다.
    - 바꾸기 전의 글은 `section_revisions`에 남는다. 노트를 옮길 때마다 다시 실행하면 된다.

#### 정렬 규칙 다시 뽑기 (`scripts/research/run_sort_rule_repick.py`)

정해진 날마다 과거 자료만으로 정렬 규칙을 채점해 롱·숏 상위 N개를 뽑고, 다음 뽑는 날까지 같은 금액으로 들고 간 하루 목표 비중표를 만든다. 실행: `--config JSON --out-dir 빈폴더 --experiment E-YYYY-MM-DD-NN`(연구 DB 실험 번호, 필수).

- 필수 키
  - `cache`(1시간봉 캐시 폴더), `factors`(지표 이름. 모든 지표가 있는 코인-일만 쓴다).
  - `rules`: 아래 세 종류를 섞어 목록으로 적는다.
    - `conditional`, `sequential`: 생존 판정 도구와 같은 형식.
    - `{"independent": {"quantiles": 4, "factors": [...], "depth": 2}}`: 지표 `depth`개(2 또는 3, 기본 2)를 각각 전체 코인에서 나눠 겹친 칸을 쓴다. `quantiles` 기본 3, `factors` 기본은 전체. 동점은 종목 열 순서로 자르므로 생존 판정 도구의 교집합(평균 순위)과 경계 코인이 다를 수 있다.
  - `train_start`, `pick_start`(첫 뽑는 날), `end_exclusive`. 학습은 `train_start`부터 뽑는 날 전날까지 늘어난다. 첫 뽑는 날 앞에 가장 긴 `hold_days`만큼 날이 있어야 한다.
  - `repick`: `{"months": N, "day": 1~28}` 또는 `{"days": N}`.
- 선택 키(기본값)
  - `exclude`([]), `window`(7, 지표 관측일), `signal_hour`(23), `chunk_size`(5).
  - `picks_per_side`(10), `min_signal_days`(20, 과거에 신호가 난 최소 일수), `positive_in_halves`(true, 코인 반반 × 보유 기간마다 알트 평균을 이겨야 함).
  - `hold_days`([14, 28]): 채점과 목표 평균에 함께 쓴다. 여러 개면 평균한다.
  - `score`(`mean`): 비용을 뺀 일평균 초과수익. `shrunk_mean`은 규칙의 각 조건이 내는 평균 효과 쪽으로 점수를 줄인다. 학습 56일 이상이 필요하다.
  - `distinct`(`conditions`): 조건 묶음이 똑같은 규칙은 하나만 뽑는다. `depths`를 [1, 2]처럼 섞으면 "A"와 "A 다음 B"는 다른 규칙이라 둘 다 뽑힐 수 있다. `cell`은 순차 규칙에서 칸마다 하나, `none`은 제한 없음.
  - `if_short`(`error`): 자격을 갖춘 규칙이 모자라면 멈춘다. `empty`면 그 방향을 비운다.
  - `drop_small_weight`(0): 방향마다 작은 비중부터 이 비율만큼 버리고 나머지를 원래 합으로 키운다.
  - `train_cost_bps`(7), `account_cost_bps`([15]): 편도 비용.
- 출력: `weights_daily.parquet`, `weights.parquet`(시간봉), `picks.csv`, `days.csv`, `returns.parquet`, `summary.json`. 간이 계좌는 주문 단위와 증거금을 보지 않으므로 성과는 엔진으로 판단한다. 보유 중 가격이 끊겨 수익을 모르는 코인-일은 0으로 세고, 그 수와 비중 합을 `summary.json`의 `held_without_known_return`에 적고 경고한다.
- 엔진에서 쓰기: `weights.parquet`를 이름을 바꿔 캐시 폴더에 넣고 `custom:이름`으로 읽어 `strategy_sleeves`의 `position_score_feature`로 쓴다(`weighting: fixed`, `fixed_weight: 1`, `rebalance_frequency: 1d`, 지연 0).
  - 비중은 이미 다음 날 시가 기준이고 목표 평균도 들어 있다. 지연이나 `target_average`를 더하지 않는다.
  - `custom:`으로 읽으면 표가 가격보다 먼저 끝날 때 엔진이 멈춘다. 다른 방법으로 읽으면 이 검사가 없다. 뒤를 0으로 채우면 전량 청산이 되므로 가격 끝까지 다시 만든다.
- 지표·정렬·비중 계산은 `lib/sort_rules_v2.py`에 있고 바이낸스 라이브 비중(`binance_futures_live_design.md` 14절)과 함께 쓴다. 고치면 `rule_weights.py compare`로 예전 비중과 대조한다.
- 닫힌 보류 기간이 섞이면 멈춘다. 비중만 만들어도 학습에 그 기간 수익을 쓰기 때문이다. 마지막 날에 뽑는 날이 걸리면 하루 더 있는 자료가 필요하다.

## 두 전략 비교와 횟수 보정 샤프

`scripts/research/analyze_strategy_uncertainty_v2.py`의 `--strategy` 방식이다. 기존 `--backtest-dir` 방식(벤치마크와 비교)과 함께 쓰지 않는다. 하루 수익으로 계산하고 `--out-dir`에 `strategy_check.json`을 쓴다.

```
py -X utf8 scripts/research/analyze_strategy_uncertainty_v2.py --strategy 백테스트A --compare-to 백테스트B --out-dir 폴더
py -X utf8 scripts/research/analyze_strategy_uncertainty_v2.py --strategy 수익.parquet#열이름 --trials 시험한것들.parquet --out-dir 폴더
```

| 옵션 | 뜻 |
| --- | --- |
| `--strategy`, `--compare-to` | 백테스트 폴더, 또는 하루 수익 표(CSV·Parquet, 0.01 = 1%). 표에 열이 여럿이면 `경로#열이름`. 폴더는 시작 자금부터 계산하므로 첫날 비용이 들어간다. |
| `--trials` | 전략을 고르기 전에 시험한 것 모두(표의 모든 열 또는 백테스트 폴더). 여러 번 쓸 수 있다. |
| `--start-date`, `--end-date` | 쓸 기간. 두 전략은 겹치는 기간을 쓴다. 빠진 날은 0으로 채우지 않고 멈춘다. |
| `--block-size` | 재추출 블록의 평균 날수. `auto`는 28일. |
| `--bootstrap-reps` | 기본 5,000. |
| 필요한 길이 | 블록 10개(28일이면 280일) 미만이면 멈추고, 30개(840일) 미만이면 `warning`을 적는다. 짧으면 운이 실제보다 작게 나온다. |
| `--days-per-year` | 기본값은 주말 수익이 있으면 365, 없으면 252. |
| `--not-binance-alts` | 바이낸스 알트 선물 수익이 아닐 때만 켠다. 끄면(기본) 알트 보류 기간이 섞인 수익에서 멈춘다. |

- 비교: 샤프 차이와 하루 평균 수익 차이에 95% 구간을 붙인다. 두 전략에서 같은 날을 함께 뽑는다. CAGR과 낙폭(폴더는 원래 봉 기준)은 관측값만 낸다.
- `Adjusted Sharpe`(횟수 보정 샤프): 모든 시험의 평균 수익을 0으로 맞추고 같은 날을 함께 뽑아, 그중 가장 좋은 것이 운만으로 이 전략만큼 나올 확률(`Adjusted P`)을 구해 샤프로 되돌린다. 서로 닮은 시험은 저절로 적게 세어진다. 증거의 세기를 나타낸 값이며 앞으로의 기대 샤프가 아니다. 저장하지 않은 시험과 시장 변화는 반영하지 못한다. 3년쯤 되는 자료에서도 조금 덜 깎는다(실력 없는 자료에서 5%여야 할 비율이 8\~13%).
- `Adjusted Sharpe Is Lower Bound`가 `true`이면 재추출 횟수가 모자라 더 높은 값을 가리지 못한 것이다. `--bootstrap-reps`를 늘린다.
