# 설정 파일 레퍼런스

v2 config의 공통 옵션, 기본값, 지원 범위, 제약과 작성 예시를 실제 코드가 읽는 키 기준으로 정리했습니다.

기존 기능을 조합한 실험의 후보·기간·실행 명령·검증 결과는 해당 config의 연구 메모와 연구 문서에서 관리합니다. 이 문서에는 옵션 사용법에 필요한 짧은 예시를 둡니다.

설정 내용은 다섯 파일로 나뉘어 있다. 옵션 이름으로 찾을 때는 `notes/` 전체를 검색한다.

| 찾는 것 | 파일 |
| --- | --- |
| 설정 파일의 기본 구조, 종목 고르기(universe), 비중(weight), 백테스트(vectorbt), 국내 주식·ETF 가격 옵션, 그리드 작성, 예시, 라이브 연결, 공개 목록 | 이 파일 |
| 피처의 재료와 계산 | [config_reference_features_v2.md](config_reference_features_v2.md) |
| 선물 엔진(Freqtrade, Numba), 증거금, 펀딩, 일부 청산 | [config_reference_futures_v2.md](config_reference_futures_v2.md) |
| 평가 기간, PBO·SPA·워크포워드, 자동 탐색, 피처·팩터 분석, 연구 DB 기록 | [config_reference_research_v2.md](config_reference_research_v2.md) |
| 바이낸스 선물 자료 받기 | [binance_futures_data_collection_v2.md](binance_futures_data_collection_v2.md) |

## 기본 구조

grid config는 보통 아래 블록으로 구성한다.

```json
{
  "candle_dir": "data/stocks/daily",
  "source_cache_dir": "data/stocks_cache/kr_etf_daily",
  "out_dir": "data/grid/example_v2",
  "run_name_template": "example_{top_n}_v2",
  "compute_rolling_ir": false,
  "print_run_summaries": false,
  "save_run_artifacts": false,
  "artifact_format": "parquet",
  "shared_feature_spec_template": [],
  "feature_spec_template": [],
  "universe_spec_template": {},
  "weight_spec_template": {},
  "vectorbt_spec_template": {},
  "grid": {},
  "constraints": []
}
```

주요 키:

| 키 | 역할 |
|---|---|
| `candle_dir` | 이전 형식 호환용 가격 디렉터리. 주식/ETF config에서는 보통 `source_cache_dir`가 핵심이다. |
| `source_cache_dir` | wide cache 위치. `trade_price`, `signal_price`, 거래대금, 시총 같은 원천 frame을 여기서 읽는다. |
| `out_dir` | grid 결과 저장 위치. 보통 `summary_results.csv`가 이 아래 생긴다. |
| `run_name_template` | grid 값으로 치환되는 실행 이름. 결과 row 식별에 중요하다. |
| `save_run_artifacts` | `true`이면 후보별 설정·요약·자산곡선과 선물 거래/주문/계좌 기록을 저장한다. 기본 `false`. 연도별 수익률·집중도 등 작은 집계표는 이 값과 관계없이 저장한다. |
| `artifact_format` | `parquet`(기본) 또는 `csv`. 큰 자산곡선·계좌 기록의 저장 형식이며, Parquet는 Zstd로 압축한다. |
| `shared_feature_spec_template` | 모든 grid 조합이 공유하는 피처. 전략 핵심 점수, breadth, 공통 필터는 여기에 두는 편이 좋다. |
| `feature_spec_template` | grid 조합마다 달라지는 피처. 예: `rv_window`, `cutoff`가 바뀌는 볼컷. |
| `universe_spec_template` | 어떤 점수로 어떤 종목을 고를지 정한다. |
| `weight_spec_template` | 선택된 종목을 어떤 비중으로 들고 갈지 정한다. |
| `vectorbt_spec_template` | 기존 백테스트 설정 이름. 가격, 수수료, 벤치마크, 시작일을 정한다. |
| `backtest_spec_template` | 같은 설정의 엔진 공통 이름. `vectorbt_spec_template`와 동시에 지정하지 않는다. |
| `grid` | 치환할 후보값들. 값은 숫자/문자/불리언처럼 hash 가능한 단순값만 권장한다. |
| `constraints` | 잘못된 grid 조합을 제거하는 조건식. |

**자료 폴더 고르기.** 매매 종목의 자료는 `source_cache_dir` 한 폴더에서만 읽는다(벤치마크는 `benchmark_source_cache_dir`로 따로 줄 수 있다).
폴더에 쓰지 않는 종목이 더 있어도 되며, 매매할 종목은 `allowed_markets`로 고른다.

- 새 폴더를 만들기 전에 필요한 종목과 기간이 모두 든 폴더가 이미 있는지 본다. 미국 1배·2배 ETF는
  `data/stocks_cache/global_etf_1x_2x_sector17_tip_daily_end20261203`(33종목과 별도 `tip_price`)부터 확인한다.
- 없는 종목이 필요할 때만 만든다. 그 종목만 담지 말고 기존 종목에 더해 만들고, 끝 날짜를 이름에 넣고 덮어쓰지 않는다.
  설정에는 자료의 끝 날짜를 고정하는 옵션이 없어, 폴더를 갱신하면 옛 결과를 다시 만들 수 없다.
- 매매하지 않고 참조만 하는 종목은 `signal_price`에 넣지 않고 `tip_price`처럼 별도 파일로 둔다. 피처는 허용 종목과
  참조 종목을 함께 읽으므로 `signal_price`에 있으면 순위에 섞인다.
- 휴장일이 다른 나라의 종목을 한 폴더에 날짜 합집합으로 섞지 않는다. 휴장일이 행으로 들어가 행 수로 세는 이동 기간이 달라진다.
- 수정주가는 받은 날에 따라 전 기간의 수준이 다를 수 있다. 폴더끼리 비교할 때는 가격이 아니라 일별 수익률을 본다.

`backtest_spec_template.prune_inactive_price_columns`는 `true`, `false`, `"auto"`를 받는다.
기본 `"auto"`는 명시한 `allowed_markets`가 없을 때 켜진다. 켜면 기본 비중·헤지 계산을
마친 뒤 전 기간 비중이 0/결측인 종목을 목표 비중표와 가격 로딩 대상에서 함께 제외한다.
한 번이라도 비중이 있었던 종목은 이후 0 청산 지시까지 유지한다. WF는 해당 IS/OOS
평가 구간의 비중으로 판단하며, 시작일로 다시 자를 때도 제거한 열을 되살리지 않는다.
헤지 자산은 유지한다. 전부 현금인 경우에는 엔진 입력이 빈 종목 집합이 되지 않도록
원래 비중표의 한 종목을 0 비중으로 남긴다. 벤치마크용 가격 로딩은 별도로 유지하며,
이 처리가 캐시 파일이나 원래 종목 선택·배분을 변경하지는 않는다.

`artifact_format="parquet"`는 후보별 `equity_curve`, `benchmark_curve`, `excess_equity_curve`,
선택한 `rolling_information_ratio`와 선물 `futures_account`를 `.parquet`로 저장한다.
소수점 반올림이나 dtype 축소는 하지 않는다. `summary_results.csv`, 후보별 `summary.csv`,
설정 JSON, `futures_trades.json`, 작은 `futures_orders.csv`는 기존 형식을 유지한다.
`save_run_artifacts=false`인 그리드는 상세 파일을 생성하지 않는다.
새 탐색용 그리드 config도 이 기본값을 유지한다. 후보 전체는 요약 수치와 아래 집계표를 저장하고,
상세 분석이 필요한 후보를 다시 실행할 때 `true`를 명시한다. `false`로 바꿔도
이미 저장된 상세 결과를 자동 삭제하지는 않는다.

단일 v2 백테스트와 cross-section grid는 실행 종료 후 메모리에 있는 자산곡선과 거래 결과에서
다음 집계 파일을 자동 저장한다. grid에서는 후보별 `backtest` 폴더에 저장하며
`save_run_artifacts=false`여도 생성한다. 계산 엔진·비중·체결 결과를 바꾸거나 백테스트를
다시 실행하지 않는다. 큰 곡선·피처·주문·전체 거래 파일의 저장 여부는 기존 옵션이 담당한다.

- `annual_returns.csv`: UTC 연도별 수익률·시작/종료 자산·실제 관측 기간. 첫해는 초기자금,
  이후 해는 직전 연말 자산을 분모로 써서 연초 이전 보유 포지션의 평가 변동도 포함한다.
- `asset_contribution.csv`, `side_contribution.csv`: 전체 기간 종목별·롱숏별 순손익과
  전체 순이익 대비 기여 비중. 연도별 롱숏 평가손익을 분해한 결과와는 별개다.
- `top_trades.csv`: 이익이 난 거래 중 순손익 상위 최대 10건. 전체 거래 원본은 저장하지 않는다.
- `analysis_summary.json`: 상위 1·5·10종목/거래 집중도, 양의 이익 합계 대비 집중도,
  롱숏 기여, 거래 손익과 계좌 손익의 차이·일치 여부 및 산식 설명.

같은 집중도·기여 지표는 grid의 `summary_results.csv`와 단일 실행의 `summary.csv`에도 추가한다.
`Analysis Directory`에서 집계 폴더를 찾을 수 있다. 순이익 대비 비중은 손실 종목·거래도 분모에
포함하므로 100%를 넘을 수 있고, 전체 거래 순손익이 0 이하이면 비율을 결측(JSON `null`)으로 둔다.
별도 양의 이익 대비 비중은 종목별 순손익 또는 거래별 순손익 중 양수만 합산한 분모를 사용한다.
선물 엔진의 거래 순손익에 포함된 수수료·펀딩·청산비용·보험 보전을 다시 차감하지 않는다.
VectorBT는 엔진의 거래 기록과 아직 열린 거래의 평가손익을 사용하고 이 차이를 JSON에 기록한다.
집계 금액 단위는 해당 계좌 자산과 같다. 파일을 다시 실행하면 같은 이름으로 덮어쓴다.

단일 v2 백테스트도 기본값은 `parquet`이며, CSV가 필요하면 `--artifact-format csv`를 지정한다.
그리드는 `artifact_format="csv"`로 CSV를 선택할 수 있다.
`--save-excess-returns-csv` / `--save-rolling-ir-csv`로 켠 선택 출력도 지정한 형식을 따른다.
이 옵션은 target weight 출력 형식과 별개다.

후보별 `summary.csv`에는 `Artifact Format`을 기록하며, 모든 상세 파일을 쓴 뒤 요약을 저장한다.
불확실성·전략 혼합·국면 분석의 자산곡선 로더는 이 형식을
우선하여, 같은 폴더에 남은 이전 CSV를 새 Parquet 결과로 오인하지 않는다. 명시한 현재 형식의
파일이 없으면 오류로 중단하며 과거 파일로 조용히 대체하지 않는다. 이전 요약에 형식 기록이
없으면 CSV/Parquet 파일의 존재 여부로 찾는다.

전략 혼합 분석의 기존 `equity_csv` 키와 국면 분석의 `--strategy-equity-csv` 인자에도
`.parquet` 경로를 지정할 수 있다. 이 로더들은 입력 경로가 `.csv`여도 같은 폴더의
`summary.csv`에 기록된 현재 형식을 우선한다. 따라서 예전 CSV와 새 Parquet가 함께 있어도
현재 결과를 읽는다. 형식 기록이 없는 기존 결과·외부 파일은 지정한 파일을 우선하고,
없을 때만 같은 이름의 다른 형식을 찾는다. 기존 CSV 결과와 명령은 계속 지원한다.
저장 형식을 바꿔도 이전 파일을 자동 삭제하거나 기존 결과 전체를 변환하지는 않는다.

## Universe Spec

Universe는 “무엇을 후보로 고르고 어떤 필터를 적용할지” 정한다.

```json
{
  "name": "{run_name}",
  "feature_column": "rank_score_corr095_m9_skip1",
  "lag": 0,
  "signal_lag": 0,
  "mode": "top_n",
  "top_n": "{top_n}",
  "ascending": true,
  "allowed_markets_file": "data/kr_etfs/universe/kr_etf_cat24_structure_excluded_markets.json",
  "value_filters": [
    {
      "feature_column": "monthly_individual_rv12d_pct42d",
      "operator": "le",
      "value": 0.8,
      "lag": 0
    }
  ]
}
```

주요 키:

| 키 | 의미 |
|---|---|
| `feature_column` | 정렬/선택 기준 점수 |
| `sort_column` | 정렬 기준을 별도로 둘 때 사용. 없으면 `feature_column` 사용 |
| `lag` | 선택 기준 피처 lag |
| `signal_lag` | 신호 lag. 일반적으로 0을 많이 쓴다. |
| `mode` | `top_n`, `all`, quantile 계열 |
| `top_n` | 상위 N개 |
| `ascending` | 낮은 값이 좋은 점수면 `true`, 높은 값이 좋으면 `false` |
| `allowed_markets`, `allowed_markets_file` | 허용 종목 직접 지정 또는 파일 지정 |
| `excluded_markets`, `excluded_markets_file` | 제외 종목 직접 지정 또는 파일 지정 |
| `value_filters` | 절대 조건 필터 |
| `min_age_days` | 캐시의 첫 가격부터 이 일수 이상 지난 종목만 후보로 둠. 경과일 기준은 피처 설정의 `age_days`와 같음 |
| `start_min_cross_section_size` | 정렬 점수가 있고 허용 종목·경고·`min_age_days` 조건을 지난 종목이 처음으로 이 수 이상이 되는 날부터 선정을 시작함. `value_filters`와 순위 필터를 적용하기 전의 수임. 시작한 뒤 줄어도 멈추지 않음. 기본 0(제한 없음) |
| `rank_filters`, `filter_stages` | 시총/거래대금 상위 N 같은 단계형 필터 |

### 선택 종목을 유지하고 빈자리만 채우기

`Universe Spec`의 선택 옵션 `holding`은 **목표 보유 종목**을 기억한다. 생략/`null`이면
기존처럼 각 시점의 조건과 순위로 다시 선택한다. 별도 실행기 없이 기존 단일 백테스트,
grid/TPE, PBO·SPA 재실행, WF 경로에서 사용한다.

```json
{
  "feature_column": "entry_priority",
  "mode": "top_n",
  "top_n": 4,
  "ascending": false,
  "lag": 0,
  "signal_lag": 1,
  "value_filters": [
    {"feature_column": "entry_allowed", "operator": "eq", "value": 1, "lag": 0}
  ],
  "holding": {
    "exit_feature": "short_exit",
    "exit_lag": 0,
    "max_holding_bars": 24,
    "cooldown_bars": 6
  }
}
```

위 피처 이름들은 예시다. `entry_priority`, `entry_allowed`, `short_exit`을 기존 피처
계산으로 정의해야 하며, 이 옵션 자체가 과열·식음의 정의를 만들지는 않는다.

- `mode: "top_n"`에서만 사용하며 `top_n`이 최대 목표 보유 수다. 기존 보유 중 청산 대상부터
  제거하고 남은 보유를 유지한 뒤, 빈자리만 현재 유효 후보 중 순위대로 채운다. 동점은
  종목명 오름차순으로 정한다. 못 뽑힌 후보를 저장하지 않으며, 나중에 빈자리가 생겼을 때도
  진입 조건이 유효하면 선택할 수 있다. 순위 밀림·진입 필터 탈락만으로는 청산하지 않는다.
- `exit_feature`의 0은 청산하지 않음, 유한한 비영 값은 청산이다. 청산 조건이 참인 종목은
  새로 선택하지 않는다. 선택 후 청산 신호가 결측/무한대면 오류로 알리며 거짓으로 바꾸지
  않는다. 아직 미보유인 종목의 청산 신호가 결측이면 진입을 보류한다.
- `exit_lag`와 각 필터의 lag에는 `signal_lag`를 한 번씩 더한다. 위 설정은 직전 봉까지의
  순위·진입·청산 조건을 현재 봉에 적용한다. `lag`는 정렬 피처의 지연이며 청산 지연을
  자동으로 바꾸지 않는다. 음수·실수·Boolean 지연은 이 모드에서 허용하지 않는다.
- `max_holding_bars`는 생략/`null`이면 조건 청산만 사용한다. 양의 정수를 지정하면 목표
  보유로 처음 선택된 행 k부터 k+N행에 청산한다. 후보였지만 미선택인 기간에는 시계를
  돌리지 않는다. 단위는 원본 행이며 연속 1시간봉 24행은 24시간이다.
- `cooldown_bars`는 기본 0인 음이 아닌 정수다. 청산 행에서 재진입하지 않고 추가로
  다음 N행 동안 해당 종목을 막는다. 결측 행도 센다. 대기 후에는 그때 진입 조건으로 다시
  판단하므로 동일 과열 사건당 한 번만 진입하는 보장은 아니다. 필요하면 진입 피처에서
  새 사건 여부를 정의한다.
- 허용 목록·캐시 거래 가능 기간은 보유에도 적용한다. 캐시 사용 기간을 벗어나면 목표를
  0으로 만들며 실제 정산은 기존 엔진 규칙을 따른다. `value_filters`, 순위 필터, 최소
  이력·경고 종목 필터와 주간/일간 `preselection`은 이 모드에서 **새 진입의 조건**이다.
  기존 보유는 명시한 청산·시간 제한까지 유지한다. 사전선별 블록 자체에는 `holding`을
  지정할 수 없다.
- 초기 지원은 `weighting: "fixed"`, `rebalance_frequency: "change_only"` 또는 `every_bar`다.
  `position_score_feature`와 별도 `gross_exposure_update_frequency`는 중복 보유 관리나
  청산 지연을 막기 위해 함께 쓰지 않는다. `numba_futures.max_holding_hours`도 동시에
  설정하면 오류다. 과열 감시용 피처 `state`는 사용할 수 있지만 포지션 보유와 시계는
  이 옵션에서 관리한다. 예를 들어 고정 숏 비중은 `fixed_weight: -0.25`로 설정한다.
- BTC 헤지는 이 선택 결과로 만든 최종 알트 비중을 기존 방식으로 받아 계산한다. BTC를
  전략 유니버스에서 제외하면 알트 최대 보유 수에 포함되지 않는다. `change_only`를 쓰면
  동일한 목표가 유지되는 동안 수량을 유지한다.
- WF의 각 IS/OOS 계좌는 평가 시작에 빈 보유 목록으로 출발한다. 지표·과열 감시 피처는
  과거 자료로 예열하지만 목표 보유 목록·보유시간·재진입 대기는 넘겨받지 않는다. timestamp
  시작을 쓰는 grid도 설정 시작일부터 목록을 만든다. 해당 시작일은 선택 결과 캐시 키에 포함한다.
- 실제 체결 결과·주문 거절·강제청산을 되돌려 받는 기능은 아니다. 최대 보유 수와 시계는
  목표 기준이며 실제 계좌 보유와 달라질 수 있다. 기존 주문·펀딩·증거금 계산은 변경하지 않는다.

### 종목마다 다른 조건으로 점수 만들기 (`market_scores_spec_template`)

`rules`에 종목별 규칙을 적어 점수 표 하나를 만든다. 점수 이름은 `output_column`(기본 `custom_score`)이고, 이 이름을
universe의 `feature_column` 등에 피처처럼 쓴다. `components`의 피처는 0보다 크면 1, 아니면(결측 포함) 0으로 센다.
`mode`가 `weighted_sum`(기본)이면 `weight`(기본 1)를 곱해 더하고, `all_true`면 모두 1일 때만 1이다. 규칙이 없는
종목은 0이다. 비중 계산에 쓸 점수는 `weight_market_scores_spec_template`에 같은 형식으로 적는다.

```json
{
  "output_column": "custom_score",
  "rules": [
    {"market": "QQQ", "mode": "all_true", "components": [{"feature_column": "above_sma200"}]}
  ]
}
```

## Weight Spec

Weight는 선택된 후보를 실제 목표 비중으로 바꾼다.

다음 키는 읽기만 하고 비중 계산에 쓰지 않는다. 설정에 적어도 결과가 달라지지 않는다: `rank_power`,
`max_positions`, `incremental_step_size`, `incremental_step_up`, `incremental_step_down`,
`incremental_min_weight`, `incremental_max_weight`. 보유 종목 수는 universe의 `top_n`으로 정한다.
`universe_name`은 결과 이름에만 쓴다.

### change_only의 변경 범위

`rebalance_frequency: "change_only"` 또는 `output_mode: "change_only"`를 사용할 때
`change_only_scope`로 주문 요청의 범위를 선택한다.

- 생략 또는 `"portfolio"`: 기존 기본값. 한 종목의 목표라도 바뀌면 그 행의 전체 목표를
  다시 전달한다. 따라서 변경 없는 보유 종목도 당시 계좌 자산·가격에 맞춰 재조정될 수 있다.
- `"asset"`: 종목별 목표가 바뀐 칸만 전달한다. 목표가 같은 칸은 `NaN`으로 수량 유지,
  청산 목표는 명시적 `0`이다. 다른 종목의 진입·청산은 기존 종목의 수량이나 미체결
  요청 수량을 다시 산정하지 않는다. 자기 목표가 -0.20에서 -0.30으로 바뀌면 재조정한다.
- 이 옵션은 change_only 출력에서만 사용한다. 일/주간 같은 평가 주기는 기존 설정을 따른다.
  단일·그리드·그리드 TPE·PBO·SPA·WF는 같은 범위를 최종 엔진 입력까지 전달한다.
  새 계좌가 시작되는 평가 구간에서는 첫 행의 전체 목표를 전달해 첫 진입 누락을 방지한다.
- 헤지·노출 배율·동일가중 배분 등으로 해당 종목의 목표 자체가 바뀌면 `asset`에서도
  주문한다. 모든 전략을 ‘진입 후 수량 고정’으로 바꾸는 옵션은 아니다.
- 최초 목표 합계나 보유 종목 수는 실제 총노출 상한이 아니다. 보유 중 가격·계좌 자산이
  바뀌면 노출이 100%를 넘을 수 있다. 총노출 제한·자동 축소·체결 결과에 따른 빈자리
  관리 기능은 추가하지 않는다. 기존 주문 제한·재시도·강제청산 규칙도 유지한다.

```json
{
  "weighting": "fixed",
  "fixed_weight": -0.2,
  "rebalance_frequency": "change_only",
  "change_only_scope": "asset"
}
```

문제 기록(2026-11-04): 기존 `to_change_only_target_frame`은 행 전체의 변경을 판정했다.
이는 기존 portfolio 의미이며, 독립 진입·보유 전략의 종목별 수량 유지와는 달랐다.
옵션으로 asset 출력을 추가하고 최종 재변환·평가 구간 첫 행에도 같은 범위를 적용했다.
그리드 보유 수 요약은 `NaN` 유지 지시를 해석한 목표 목록을 세도록 연결했다.
새 옵션 미사용 시 portfolio 출력과 기존 주문 정책은 유지한다. 검증 결과는
`notes/numba_futures_v2.md`의 종목별 변경 범위 기록을 따른다.

### 동일가중

```json
{
  "weighting": "equal",
  "gross_exposure": 1.0,
  "rebalance_frequency": "change_only",
  "universe_name": "{run_name}"
}
```

### 롱·숏 방향별 동일가중

`weighting: "long_short_equal"`은 롱·숏을 각각 동일가중으로 배분한다.
`long_exposure`와 `short_exposure`는 각각 기본값 `0.5`인 독립적인 비음수 목표 노출이다.
예를 들어 `0.8`/`0.3`이면 총 목표 명목노출은 `1.1`이다. 각 방향의 종목 수로 해당
노출을 나누며 한쪽 후보가 없으면 그 몫은 현금으로 남긴다. 총노출을 다시 100%로
정규화하지 않는다. 혼동을 방지하기 위해 이 방식의 `gross_exposure`는 `1`만 허용한다.
`gross_exposure_feature`를 지정하면 기존 의미대로 양쪽 목표에 같은 배율을 적용한다.

`long_exposure_feature`, `short_exposure_feature`를 지정하면 각각 해당 방향에만 피처 배율을
곱한다. 기본값은 둘 다 없음(배율 1)이며 `long_short_equal`에서만 지원한다. 예를 들어
`long_exposure: 0.5`, `long_exposure_feature: "btc30_long_scale"`에서 피처가 `0.5`이면
롱 총목표는 25%가 되고 숏 목표와 선정 종목은 바뀌지 않는다. 해당 방향 후보끼리는 계속
동일가중이며, 줄인 몫을 다른 방향에 재배분하거나 총노출을 100%로 맞추지 않는다.

- 피처는 시장 전체에 공통인 한 열 또는 행별로 동일한 값이 방송된 여러 열이어야 한다.
  음수·무한값·종목별 상이한 값은 거부한다. 같은 값 판정은 절대 1e-12 또는 상대 1e-9
  이내다. `market:BTC/USDT:USDT:...`처럼 한 시장 값을 열마다 복사한 뒤 rolling 통계를 열별로
  계산하면 종목별 시작점 차이로 상대 1e-12 정도의 부동소수 차이가 생기는데 이를 허용한다.
  여러 열이면 행마다 첫 유효 열의 값을 쓴다(`defensive_sleeve.risk_on_feature`도 같은 판정).
  0은 해당 방향 청산, 1은 기존 배율,
  1보다 큰 값은 확대다. 방향 배율은 별도로 자동 clipping하지 않는다.
- `long_exposure_lag`, `short_exposure_lag`는 각각 기본 0인 음이 아닌 정수이며 입력 봉 수만큼
  피처를 지연한다. 양수 lag에는 해당 방향 피처가 필요하다. 피처 자체가 이미 지연됐다면
  같은 지연을 다시 넣지 않는다. 피처/lag를 생략하면 기존 결과와 식별 이름을 유지한다.
- 피처의 결측과 lag 초기 구간은 중립 배율 1로 처리한다. 미래 관측으로 채우지 않는다.
  피처 이름을 지정했는데 입력 프레임이 없으면 오류다. 기존 공통 `gross_exposure_feature`의
  결측 0·clip 규칙은 유지하며 방향 배율과 공통 배율은 곱해서 적용한다.
- 배율은 `rebalance_frequency`에 따른 목표 출력 시점에 반영한다. `weekly`에서는 주간
  리밸런싱 때만 반영되고 사이 봉의 수량 유지(`NaN`)는 그대로다. 기존 공통 배율의 별도
  갱신 주기를 지정해도 방향 배율 자체에 새로운 갱신 주기가 생기지는 않는다.

`long_weight_feature`, `short_weight_feature`를 지정하면 해당 방향 안의 배분만 종목별
피처 배수로 바꾼다. 기본값은 둘 다 없음(동일가중)이며 `long_short_equal`에서만 지원한다.
리밸런싱 행마다 그 방향에 최종 선정된 종목(cache 사용가능 마스크 적용 후)의 배수 `w`를
`w / Σw`로 정규화해 `long_exposure`/`short_exposure`를 나눈다. 방향 총노출은 바뀌지 않고,
그 뒤 방향 배율(`*_exposure_feature`)·공통 배율·`defensive_sleeve`를 기존 순서대로 적용한다.

- 선정 종목의 배수가 결측·0·음수·무한값이면 시각과 종목을 담아 오류를 낸다. 제외하거나
  중립값으로 채우지 않는다. 선정되지 않은 칸의 값은 사용하지 않는다. 배수 피처의 워밍업이
  선정 조건 피처보다 길면 이 오류가 나므로 universe 최소 이력이나 순위 조건으로 맞춘다.
- `long_weight_lag`, `short_weight_lag`는 기본 0인 음이 아닌 정수이며 배수 피처만 입력 봉 수만큼
  지연한다. 필터 `lag`나 universe `signal_lag`를 자동으로 더하지 않는다. lag 초기 구간의
  선정 종목은 결측이므로 오류다. 양수 lag에는 해당 방향 배수 피처가 필요하다.
- 배수는 상대 크기만 의미가 있다. 상한·하한은 피처 쪽 `clip`·`target_vol_weight`로 만든다.
- `target_average`에서는 일정마다 가중이 반영된 목표를 만든 뒤 평균한다. `change_only` 출력
  (`rebalance_frequency: "change_only"` 또는 `output_mode: "change_only"`)과는 함께 쓸 수 없다(배수가 계속 바뀌면
  `change_only`가 매 일정 재조정이 되므로 이 거부는 그대로 둔다).
- 지정하지 않으면 기존 결과와 식별 이름을 유지한다.

```json
{
  "feature_spec_template": [
    {"source": "trade_price", "steps": [
      {"kind": "simple_return", "params": {"window": 1}},
      {"kind": "rolling_std", "params": {"window": 168}},
      {"kind": "target_vol_weight", "params": {"target_annual_vol": 0.5, "periods_per_year": 8760,
                                               "min_weight": 0.2, "max_weight": 1.0}}],
     "column_name": "inv_vol7d"}
  ],
  "weight_spec_template": {
    "weighting": "long_short_equal", "long_exposure": 0.5, "short_exposure": 0.5,
    "short_weight_feature": "inv_vol7d"
  }
}
```

방향 입력은 다음 두 방식 중 하나다.

- 기존 `position_score_feature`: 양수는 롱, 음수는 숏, 0·결측은 제외한다.
  크기는 배분에 사용하지 않으며 `position_score_lag`를 적용한다. 무한값은 거부한다.
- `long_filter`와 `short_filter`: 기존 `universe.rank_filters`와 같은 필드의 순위 조건을
  양쪽에 각각 지정한다. `top_n`/`quantile`, `ascending`, `lag`, `scope`를 재사용한다.
  이 경우 `position_score_feature`를 함께 지정할 수 없고 `position_score_lag`는 `0`이어야 한다.
  `lag`는 각 필터에 직접 지정하며 universe의 `signal_lag`를 자동으로 더하지 않는다.

`long_filter`·`short_filter`는 단일 순위 조건 외에 `{"mode":"and","filters":[...]}` 또는
`{"mode":"sequential","filters":[...]}`도 받는다. 그룹의 기본 `mode`는 기존과 같은 `and`다.
`filters`는 비어 있지 않은 순위 조건 배열이다.

- `and`: 각 조건이 같은 후보 모집단에서 독립적으로 순위를 계산한 뒤 교차한다.
  `scope: "global"`이면 원래 적격 모집단, `filtered`이면 해당 방향을 나누기 전의
  최종 선택 모집단을 사용한다. 필터 순서를 바꿔도 결과가 같다.
- `sequential`: 배열 순서대로 후보를 줄인다. `scope: "global"`은 여전히 원래 적격
  모집단 기준이고, `filtered`는 앞 조건들을 통과한 현재 방향의 후보 안에서 순위를 계산한다.
  따라서 앞의 두 조건을 `global` 3분할로 지정하면 기존 독립 교차를 유지하면서,
  마지막 `filtered`·`top_n`으로 그 교집합 안에서 N개를 고를 수 있다. 필터 순서가 중요하다.

중첩 그룹·OR·빈 배열은 지원하지 않으며, 기존 단일 조건 형식은 그대로 사용할 수 있다.
거래대금 조건이 양쪽에 다르면 universe에서 한쪽 거래대금 그룹만 먼저 고르지 말고,
공통 적격 종목을 남긴 상태에서 각 방향의 AND 조건에 거래대금을 지정한다.

```json
{
  "weighting": "long_short_equal",
  "long_exposure": 0.5,
  "short_exposure": 0.5,
  "rebalance_frequency": "weekly",
  "long_filter": {"mode": "and", "filters": [
    {"feature_column": "turnover", "mode": "quantile", "quantiles": 3,
     "bucket_values": [3], "ascending": true, "scope": "global", "lag": 0},
    {"feature_column": "return7d", "mode": "quantile", "quantiles": 3,
     "bucket_values": [3], "ascending": true, "scope": "global", "lag": 0}
  ]},
  "short_filter": {"mode": "and", "filters": [
    {"feature_column": "turnover", "mode": "quantile", "quantiles": 3,
     "bucket_values": [1], "ascending": true, "scope": "global", "lag": 0},
    {"feature_column": "return7d", "mode": "quantile", "quantiles": 3,
     "bucket_values": [1], "ascending": true, "scope": "global", "lag": 0}
  ]}
}
```

`scope: "global"`은 종목선택에서 사용한 원래 적격 모집단을 기준으로 순위를 계산한 뒤
최종 선택 마스크와 교차한다. 따라서 거래대금 필터 후 그룹 안에서 수익률을 재분할하지 않는다.
`filtered`의 모집단은 위의 그룹 `mode`에 따른다. 동률은 기존 순위 필터의 열 순서
기준을 따른다. 한 종목이 같은 시각에 양쪽 조건을 만족하면 오류로 중단한다.
직접 Python 호출에서 global 필터를 쓰려면 `build_weight_frame_v2`에
`base_eligible_mask=universe_result.base_eligible_mask`를 전달해야 한다.
단일 v2 실행·grid·TPE 재평가·PBO·SPA·WF 경로는 이를 전달한다.

다음은 기존 전체 모집단에서 두 축을 독립 3분할한 뒤, 해당 롱 그룹 안에서
거래대금이 낮은 순으로 최대 10개를 고르는 예시다. 숏도 별도의 기준·방향·N을 지정할 수 있다.
`top_n`은 양의 정수여야 하며 `ascending: true`는 낮은 값 우선, `false`는 높은 값 우선이다.
한도보다 후보가 적으면 있는 종목만 동일가중하고, 해당 방향이 비면 그 몫은 현금으로 남긴다.
선택 한도는 목표 종목 수의 상한이며 미체결·청산을 반영한 실제 보유 수를 보장하지 않는다.

```json
{
  "mode": "sequential",
  "filters": [
    {"feature_column": "turnover", "mode": "quantile", "quantiles": 3,
     "bucket_values": [1], "ascending": true, "scope": "global"},
    {"feature_column": "return7d", "mode": "quantile", "quantiles": 3,
     "bucket_values": [1], "ascending": true, "scope": "global"},
    {"feature_column": "turnover", "mode": "top_n", "top_n": 10,
     "ascending": true, "scope": "filtered"}
  ]
}
```

```json
{
  "weighting": "long_short_equal",
  "long_exposure": 0.5,
  "short_exposure": 0.5,
  "rebalance_frequency": "weekly",
  "long_filter": {
    "feature_column": "return7d", "mode": "quantile", "quantiles": 3,
    "bucket_values": [3], "ascending": true, "scope": "global", "lag": 0
  },
  "short_filter": {
    "feature_column": "return7d", "mode": "quantile", "quantiles": 3,
    "bucket_values": [1], "ascending": true, "scope": "global", "lag": 0
  }
}
```

이 방식을 선택하지 않으면 기존 배분 동작을 변경하지 않는다.
리밸런싱 행에만 목표를 출력하고 그 사이의 `NaN`은 기존처럼 수량 유지를 뜻한다.
미체결·최소 주문 제한과 이후 가격 변동으로 실제 비중은 목표와 달라질 수 있다.

### rank-fixed

```json
{
  "weighting": "rank_fixed",
  "rank_weight_feature": "rank_score_corr095_m9_skip1",
  "rank_weight_ascending": true,
  "rank_weights": ["{w1}", "{w2}", "{w3}"],
  "gross_exposure": 1.0,
  "rebalance_frequency": "change_only",
  "universe_name": "{run_name}"
}
```

`rank_fixed`는 선택된 종목을 다시 랭크해서 앞에서부터 고정 비중을 준다. 예를 들어 top2에 `rank_weights=[0.8, 0.2, 0.0]`이면 1등 80%, 2등 20%다.
`rank_weight_lag`(기본 0)는 이 순위에 쓰는 피처를 몇 행 늦출지 정한다.

종목별 상태에 따라 고정 비중을 줄이려면 `position_score_feature`를 배수로 지정한다.

```json
{
  "weighting": "rank_fixed",
  "rank_weight_feature": "rank_score_corr095_m9_skip1",
  "rank_weight_ascending": true,
  "rank_weights": [0.8, 0.2],
  "position_score_feature": "individual_risk_weight",
  "position_score_lag": 0,
  "rebalance_frequency": "change_only"
}
```

최종 비중은 `랭크 고정 비중 × 종목별 배수 × 전체 노출 배수`로 계산한다. 종목별 배수는 기존 transform으로 0\~1 범위의 피처를 만들어 사용하며, 결측값은 0으로 처리한다. 예를 들어 배수가 `[0.5, 1.0]`이면 top2의 `[0.8, 0.2]`는 `[0.4, 0.2]`가 되고 나머지 40%는 현금으로 남는다. 선택 종목 수보다 `rank_weights`가 짧으면 오류가 발생한다.

개별 종목의 목표 변동성 배수는 일간 수익률의 rolling 표준편차에 `target_vol_weight`를 적용해서 만든다. 아래 예시는 최근 20일 변동성을 기준으로 연환산 22%를 목표로 하며, 원래 비중의 40\~100% 범위에서만 조절한다.

```json
{
  "source": "signal_price",
  "steps": [
    { "kind": "simple_return", "params": { "window": 1 } },
    { "kind": "rolling_std", "params": { "window": 20 } },
    {
      "kind": "target_vol_weight",
      "params": {
        "target_annual_vol": 0.22,
        "periods_per_year": 252,
        "min_weight": 0.4,
        "max_weight": 1.0
      }
    }
  ],
  "column_name": "individual_target_vol_weight"
}
```

`target_vol_weight`는 `target_annual_vol / (rolling_std × sqrt(periods_per_year))`를 계산한다. 입력 변동성이 0이면 `max_weight`, 결측이면 결측을 반환한다. 미래정보 사용을 막으려면 `position_score_lag: 1`처럼 비중 단계에서 지연을 명시한다. 이 기능은 종목별 위험만 조절하며 종목 간 상관관계를 반영한 포트폴리오 전체 변동성 타기팅은 아니다.

연속형 비중 배수의 잦은 미세 조정을 줄이려면 `quantize_weight`를 뒤에 연결한다.

```json
{
  "source": "individual_target_vol_weight",
  "steps": [
    {
      "kind": "quantize_weight",
      "params": {
        "step_size": 0.1,
        "rounding": "nearest",
        "min_weight": 0.5,
        "max_weight": 1.0
      }
    }
  ],
  "column_name": "individual_target_vol_quantized_weight"
}
```

`rounding`은 가장 가까운 단계인 `nearest`, 항상 낮은 단계인 `floor`, 항상 높은 단계인 `ceil`을 지원한다. `min_weight=0.5`, `step_size=0.1`이면 가능한 배수는 `0.5, 0.6, 0.7, 0.8, 0.9, 1.0`이다. 입력 결측은 유지하고 범위를 벗어난 값은 상하한으로 제한한다. 단계 경계를 자주 왕복하면 `change_only`에서도 거래가 발생하므로 이 변환 자체가 히스테리시스를 제공하지는 않는다.

### 지표 값에 따른 비중 (`weighting: "feature_value"`)

`position_score_feature`(필수)의 값을 비중 배수로 쓴다. 값을 `feature_value_scale`(기본 1)로 나누고
`feature_value_clip_min`(기본 0)과 `feature_value_clip_max`(기본 1) 사이로 자른 뒤, 배수가 0보다 큰 종목 수로
`gross_exposure`를 나눠 곱한다. 배수가 모두 1이면 동일가중과 같고, 1보다 작으면 남는 몫은 현금이다.
비중 합을 다시 `gross_exposure`에 맞추지 않는다. 결측은 0으로 바꾼 뒤 자르므로, `feature_value_clip_min`이 0보다
크면 값이 없는 종목도 그 하한만큼 비중을 받는다.

### 상관을 반영한 비중 (`weighting: "hrp"`, `"cluster_equal"`)

선택된 종목의 과거 수익률로 비중을 정한다. 조정일 당일 가격은 쓰지 않고 직전 행까지만 쓴다.

- `hrp`(계층적 위험균등배분): 상관이 가까운 순서로 종목을 줄 세우고 둘씩 나누면서 변동이 작은 쪽에 더 준다.
- `cluster_equal`: 상관이 `cluster_corr_threshold` 이상인 종목을 한 묶음으로 잇고, 묶음끼리 같은 몫을 준 뒤 묶음
  안에서 똑같이 나눈다. A와 B, B와 C가 이어지면 A와 C의 상관이 낮아도 같은 묶음이다.

| `hrp` 키 | `cluster_equal` 키 | 기본값 | 의미 |
|---|---|---|---|
| `hrp_window` | `cluster_corr_window` | 126 | 상관을 계산할 수익률 행 수 |
| `hrp_min_valid_ratio` | `cluster_min_valid_ratio` | 0.9 | 종목마다 있어야 하는 수익률 비율 |
| `hrp_min_pair_obs_ratio` | `cluster_min_pair_obs_ratio` | 0.8 | 두 종목에 함께 있어야 하는 수익률 비율 |
| `hrp_price_feature` | `cluster_price_feature` | `trade_price` | 수익률을 계산할 가격 |
| `hrp_linkage_method` | 없음 | `single` | 가까운 종목을 잇는 방법(SciPy `linkage`의 `method`) |
| 없음 | `cluster_corr_threshold` | 0.85 | 한 묶음으로 볼 최소 상관(−1\~1) |

자료가 위 기준보다 부족하거나 계산할 수 없으면 오류 없이 그날만 동일가중으로 바뀐다. 두 방식 모두
`gross_exposure`를 곱한다.

### 시가총액 비례 비중과 종목 상한 (`weighting: "proportional"`)

```json
{
  "weighting": "proportional",
  "position_score_feature": "market_cap_raw", "position_score_lag": 5,
  "max_asset_weight": 0.15,
  "breach_weight": 0.2, "breach_lag": 3, "breach_price_feature": "total_return_price_raw",
  "rebalance_frequency": "quarter_end"
}
```

선택된 종목을 `position_score_feature` 값(시가총액 등)에 비례해 담는다. 값이 없거나 0 이하인 종목은 담지 않는다.

| 옵션 | 의미 (기본값) |
|---|---|
| `max_asset_weight` | 없음. 조정할 때 한 종목의 최대 비중. 넘는 몫은 나머지에 비례해 나눈다. 종목 수가 모자라 지킬 수 없으면 오류다 |
| `breach_weight` | 없음. 조정일 사이에 종가 비중이 이 값을 넘으면 `max_asset_weight`까지 줄인다. `max_asset_weight`보다 커야 한다 |
| `breach_lag` | `1`. 넘은 날부터 줄이는 날까지의 행 수. 줄이는 비율은 넘은 날 정한다. 그 사이 정기 조정이 오면 정기 조정이 대신한다 |
| `breach_price_feature` | `trade_price`. 조정 뒤 비중 변화를 따라갈 가격 피처. `price_column`과 같은 가격을 쓴다 |

- `rebalance_frequency: "quarter_end"`는 각 분기의 마지막 행이다. 분기가 끝났는지 알 수 없는 마지막 행은 조정일로 보지 않으므로 실거래 목표 계산에는 쓰지 않는다. `quarterly`는 분기의 첫 행이다.
- `breach_weight`는 `gross_exposure`(1이 아닌 값), `gross_exposure_feature`, `defensive_sleeve`, `portfolio_vol_target`, `hedge`, `target_average`와 함께 쓸 수 없다. 적용일 종가까지의 가격으로 비중을 정하므로 `engine="vectorbt"`와 종가 체결에서만 쓴다(시가 체결이면 오류).
- `change_only` 출력과 함께 쓸 수 없다. 목표가 직전과 같아도 그사이 변한 비중을 되돌려야 하기 때문이다.
- 규칙 계산은 `lib/weights_v2.py`에 있고 지수 재현 스크립트의 규칙 지수도 같은 코드를 쓴다.
- 예: `configs/stocks/grid_kr_index_kospi_top200_cap15_v2.json`(코스피 상위 200, 180위 진입·220위 이탈 완충, 상장 80일, 15% 상한, 비상선 끔/20%). `execution_availability`를 켜면 거래정지 종목의 주문이 다음 거래일로 밀려, 정지 종목도 마지막 가격으로 바꾸는 규칙 지수와 값이 조금 다르다(2014-03-31\~2026-12-22 최종값 3532.85 대 3542.98).

### 포트폴리오 변동성 타기팅

선택된 종목들의 변동성과 상관관계를 함께 반영해 포트폴리오 전체 비중을 줄일 때 사용한다. 기존 `top_n`, `equal` 또는 `rank_weights`, 종목별 `position_score_feature`, `gross_exposure_feature`가 만든 기본 비중을 그대로 사용하므로 종목 수와 비중을 다시 지정하지 않는다.

```json
{
  "weighting": "rank_fixed",
  "rank_weight_feature": "rank_score",
  "rank_weight_ascending": true,
  "rank_weights": [0.8, 0.2],
  "rebalance_frequency": "change_only",
  "portfolio_vol_target": {
    "price_feature": "signal_price",
    "window": 40,
    "target_annual_vol": 0.30,
    "periods_per_year": 252,
    "min_multiplier": 0.5,
    "max_multiplier": 1.0,
    "step_size": 0.1,
    "rounding": "floor",
    "min_valid_ratio": 0.9,
    "min_pair_obs_ratio": 0.8
  }
}
```

각 시점의 기본 비중 벡터를 `w`, 선택 종목의 최근 수익률 공분산 행렬을 `Σ`라고 하면 예상 연환산 변동성은 `sqrt(w'Σw × periods_per_year)`로 계산한다. 최종 비중은 기본 비중에 `target_annual_vol / 예상 연환산 변동성`을 곱한 뒤 `min_multiplier`와 `max_multiplier` 범위로 제한한다. `max_multiplier`는 1 이하만 허용하므로 이 옵션은 기존 비중을 늘리지 않고 감액만 한다.

| 키 | 기능 |
|---|---|
| `price_feature` | 공분산 계산에 사용할 가격 피처 |
| `window` | 일간 수익률 공분산 계산 구간 |
| `target_annual_vol` | 목표 연환산 변동성 |
| `periods_per_year` | 연환산 기간 수 |
| `min_multiplier`, `max_multiplier` | 전체 비중에 적용할 배수의 하한과 상한 |
| `step_size` | 0이면 연속형, 양수이면 단계형 배수 |
| `rounding` | 단계형 배수의 `floor`, `nearest`, `ceil` 방식 |
| `min_valid_ratio` | 종목별 최소 수익률 관측 비율 |
| `min_pair_obs_ratio` | 종목 쌍별 최소 동시 관측 비율 |

계산 시점의 가격은 사용하지 않고 직전 행까지의 수익률만 사용한다. 필요한 관측치나 유효한 공분산을 확보하지 못하면 추가 감액을 하지 않고 `max_multiplier`를 적용한다. 배수는 매 행 다시 계산하며, `change_only`에서는 최종 비중이 달라진 행만 출력한다. `step_size`를 사용하면 작은 변동에 따른 잦은 비중 변경을 줄일 수 있다.

### gross exposure feature

시장 필터로 전체 노출을 0 또는 1로 조절할 때 쓴다.

```json
{
  "gross_exposure_feature": "risk_on_breadth_top200_pos3m_gt45",
  "gross_exposure_lag": 0,
  "gross_exposure_clip_min": 0.0,
  "gross_exposure_clip_max": 1.0
}
```

`gross_exposure_feature`가 0이면 선택 종목이 있어도 전체 목표 비중이 0으로 줄어든다.

### hedge: 지정 자산으로 목표 노출 헤지

`weight_spec` 또는 그리드의 `weight_spec_template`에 선택적으로 추가한다. 기본값은
`null`(헤지 없음)이며 기존 배분·엔진 설정을 바꾸지 않는다. 기본 종목 선택·배분을 마친
**목표 비중**을 기준으로 헤지 비중을 만든다. 체결 후 실제 수량·가격 변동으로 생긴 노출을
계속 추적하여 상쇄하는 기능은 아니다.

```json
{
  "weighting": "fixed",
  "fixed_weight": 1.0,
  "position_score_feature": "strategy_position",
  "position_score_lag": 1,
  "hedge": {
    "market": "BTC/USDT:USDT",
    "mode": "beta",
    "beta_feature": "beta_to_btc",
    "beta_lag": 1,
    "ratio": 1.0
  },
  "rebalance_frequency": "change_only"
}
```

| 설정 | 의미·기본값 |
|---|---|
| `market` | 필수 헤지 자산. 일반 전략의 선택 대상에서 제외해야 한다. 비중 출력과 백테스트 가격 로딩에는 별도로 포함된다. |
| `mode` | `beta`(기본) 또는 `notional` |
| `beta_feature` | `beta` 모드에서 필수. 각 종목의 기준 자산 대비 베타를 담은 피처 |
| `beta_lag` | 베타를 지연할 행 수. 기본 1, 0 이상의 정수. `position_score_lag`와 별개로 해당 베타에 한 번 적용 |
| `ratio` | 헤지 강도. 기본 1.0, 유한한 0 이상의 값. 0.5면 절반 헤지 |

`beta` 모드의 헤지 비중은 `-ratio × Σ(기본 목표 비중 × 베타)`다. `notional`은
`-ratio × Σ(기본 목표 비중)`이며 베타 피처를 요구하지 않는다. 양수·음수 기본 비중과
음의 베타도 그대로 계산하므로 결과에 따라 헤지 자산이 롱 또는 숏이 될 수 있다.

예를 들어 A 비중 -0.4, 베타 1.0, B 비중 -0.6, 베타 1.5이면 BTC 비중은 +1.3이다.
A·B가 모두 0이 되는 갱신에서는 헤지도 0이다. 이후 공통 배율 0.5를 적용하면
A -0.2, B -0.3, BTC +0.65가 된다. 총 절대노출은 세 비중의 절댓값 합으로 별도 확인한다.
헤지 자체가 레버리지·증거금 제한을 자동으로 맞추지는 않는다.

계산 순서는 `기본 배분 → 헤지 추가 → 공통 노출 배율 → 포트폴리오 목표 변동성 → change_only`다.
`gross_exposure_update_frequency: "every_bar"`를 사용하면 기존 주기의 헤지 포함 비중을
유지하면서 공통 배율만 갱신한다. 일반 주기 설정은 그 주기의 갱신 시점에만 베타를 읽는다.
`change_only`에서는 기본 비중이 같더라도 베타가 변해 헤지 비중이 바뀌면 새 지시가 나간다.
변화폭 제한·주문 후 실제 포지션 피드백은 이 옵션에 포함하지 않는다.

거래 가능 기간 마스크가 있는 캐시에서는, 헤지가 최종 거래 금지용 `0`을 넣기 전의
기본 비중에서 주문 시점을 읽는다. 따라서 아직 사용할 수 없는 종목의 `0` 때문에
주문 없는 행을 리밸런싱으로 오인하지 않는다. 헤지를 합친 뒤의 공통 거래 금지 처리,
기존 비헤지 전략의 청산용 `0`, 활성 비중의 베타 결측 검사와 헤지 자산의 기간 검사는 유지한다.

헤지 자산을 일반 종목으로도 선택하면 오류로 거부한다. `allowed_markets`가 알트만 포함하면
그대로 사용할 수 있고, 헤지 자산도 포함한 전체 유니버스라면 `excluded_markets`에 지정한다.
`defensive_sleeve`와의 동시 사용은 지원하지 않는다. `portfolio_vol_target`을 함께 쓰면
그 `price_feature`에 헤지 자산 가격도 있어야 한다. 예를 들어 BTC 참조 소스가 로드된
`trade_price`를 지정하거나, 피처 출력 대상에 BTC를 포함하고 일반 선택에서는 제외한다.

활성 기본 포지션에 필요한 베타가 결측·무한대이면 계산을 중단한다. 베타를 0으로 채우거나
헤지 없이 진입하지 않는다. 워밍업에는 유니버스의 `value_filters` 등으로 베타가 유효한
종목만 선택해야 한다. 같은 `beta_feature`의 유효성을 검사할 때는 다음 실제 지연을 맞춘다.

`value_filters[].lag + universe_spec.signal_lag = hedge.beta_lag`

`signal_lag`는 종목 선택의 점수·값 필터·순위 필터에 공통으로 더해진다. 비중부의
`position_score_lag`나 `hedge.beta_lag`에 자동으로 더해지는 값은 아니다.
`signal_lag=1`, `beta_lag=1`이면 필터 자체 `lag=0`을 사용한다.
`signal_lag=0`, `beta_lag=1`이면 필터 `lag=1`이다. 모두 1로 맞추면 필터는 2봉 전,
헤지는 1봉 전 베타를 사용하므로, 베타가 중간에 결측으로 바뀔 때 필터를 통과한 뒤
활성 비중의 베타 검증에서 중단될 수 있다.

다음은 `universe_spec` 또는 그리드의 `universe_spec_template`에 넣는 관련 필드다.
위 비중 예시(`beta_lag=1`)와 같은 시점의 베타 결측을 제외한다.
유한한 베타 범위도 연구에 맞게 제한할 수 있다.

```json
{
  "signal_lag": 1,
  "value_filters": [
    {"feature_column": "beta_to_btc", "operator": "gt", "value": -1000000, "lag": 0}
  ]
}
```

#### rolling_beta 피처

베타는 가격 수준이 아니라 같은 주기의 수익률로 계산한다. 예시의 BTC 열은 모든 알트 열에
방송되며, 각 알트와 BTC의 공분산을 BTC 분산으로 나눈다.

양쪽 수익률에는 `missing_policy: "preserve"`를 지정한다. 이 옵션은 결측을 제거하지 않고
원본 행에서 `window`만큼 이동한 가격과 비교한다. `window=1`일 때 현재 또는 직전 가격이
결측이면 수익률도 결측이다. 따라서 누락 직후 여러 봉에 걸친 수익률이 한 봉 수익률로
베타에 섞이지 않는다. 0인 분모·비유한 입력·비유한 결과도 결측 처리한다.
원본 인덱스에 아예 없는 시각을 복원하지는 않으므로 캐시의 시간축은 먼저 맞춰져 있어야 한다.
`preserve`는 양의 `window`와 정렬된 고유 시간축을 요구한다.

기존 설정 호환성을 위해 `missing_policy`를 생략하면 `skip`이다. 이 경우 종목별 결측을
제거한 유효 관측 순서로 계산하므로, 결측이 있는 시계열의 기간 간 베타에는 사용하지 않는다.
새 옵션은 일반 `simple_return` 연산에 적용되며 전용 헤지 스크립트를 요구하지 않는다.

```json
[
  {
    "source": "trade_price", "column_name": "bar_return",
    "steps": [{"kind": "simple_return", "params": {"window": 1, "missing_policy": "preserve"}}]
  },
  {
    "source": "market:BTC/USDT:USDT:trade_price", "column_name": "btc_bar_return",
    "steps": [{"kind": "simple_return", "params": {"window": 1, "missing_policy": "preserve"}}]
  },
  {
    "source": "bar_return", "column_name": "beta_to_btc",
    "steps": [{"kind": "rolling_beta", "params": {"reference": "btc_bar_return", "window": 240}}]
  }
]
```

`window`는 2 이상의 정수이며, 현재 행까지의 과거 행을 사용한다. 입력·기준 양쪽 모두
유한한 관측이 `window`개 연속 있어야 하고, 기준 분산이 0이면 결측을 반환한다.
결측 행을 제거해 시간 구간을 압축하거나 미래 값으로 채우지 않는다. 상장 전·누락 이후에는
완전한 구간이 다시 쌓여야 한다. `beta_lag`는 이 계산 이후 비중부에서 적용한다.
피처가 이미 지연돼 있으면 중복 지연하지 않도록 0을 명시한다.

Numba의 float64 이동 공분산·분산 갱신으로 계산하며, 창마다 재계산하여 누적 반올림 오차를
제한한다. 계산량은 대략 행 수×종목 수에 비례하고 전체 종목 쌍의 공분산 행렬을 만들지 않는다.
기존 `residualize_reference`의 동작은 유지한다. 같은 입력·기준·창의 결과는 기존 피처 캐시로
재사용한다. 그리드에서는 `window`, `ratio`, 기준 피처명 등에 `{beta_window}`, `{hedge_ratio}`
같은 템플릿 변수를 넣어 기존 방식으로 탐색할 수 있다. 기준 자산을 바꾸면 참조 소스와
`hedge.market`도 함께 바꿔야 한다.

2026-11-02 로컬 검증: 실제 BTC·SOL 1시간봉 공통 구간 53,616행, `window=240`에서
Pandas 공분산/분산 방식과 비교한 최대 절대 차이는 약 `2.9e-13`이었다. 3회 반복 중앙값은
Pandas 12.1ms, Numba 1.21ms였으며 첫 호출(JIT 캐시 로딩 포함)은 259ms였다.
같은 실제 수익률을 32열로 복제한 처리량 비교에서는 371ms 대비 59.5ms였다.
전체 데이터 로딩·피처 그래프·백테스트 시간이 아닌 베타 함수 호출 시간이며,
실제 32개 종목이나 전체 유니버스의 성능·최대 메모리를 측정한 결과는 아니다.

### defensive_sleeve

위험 회피 시 현금이 아니라 방어자산으로 전환할 때 쓰는 옵션이다.

```json
{
  "defensive_sleeve": {
    "risk_on_feature": "risk_on_feature_name",
    "markets": ["TLT", "UGL"],
    "risk_on_lag": 0,
    "weighting": "equal",
    "gross_exposure": 1.0,
    "listed_feature": "trade_price"
  }
}
```

이 옵션은 방어자산이 같은 universe columns 안에 있어야 한다.

### strategy_sleeves: 독립 전략을 한 계좌로 결합

서로 다른 universe·비중 규칙을 가진 전략(sleeve)을 각각 만든 뒤 하나의 계좌 목표 비중으로 합친다.
`weight_spec_template` 전체를 아래 형태로 쓴다. 다른 최상위 비중 키와 함께 쓸 수 없다.
지원: 그리드(`scripts/run_cross_section_grid_v2.py`), 워크포워드(`scripts/walkforward/run_cross_section_grid_walkforward_v2.py`),
PBO·SPA(`scripts/research/analyze_pbo.py`, `analyze_spa.py`, 워크포워드 구간 함수 공유), `engine="numba_futures"`만.
단일 백테스트(`scripts/run_cross_section_backtest_v2.py`)·strategy_search(TPE)·다른 엔진은 오류로 중단한다.
단일 실행은 후보 1개짜리 그리드로 한다.

```json
"universe_spec_template": { "...": "계좌 universe: 모든 sleeve 종목을 포함" },
"weight_spec_template": {
  "strategy_sleeves": [
    {"name": "basic33", "capital": "{alt_cap}",
     "universe_spec": { "...": "알트 universe" }, "weight_spec": { "...": "기존 비중 spec" }},
    {"name": "btc_trend", "capital": "{btc_cap}",
     "universe_spec": { "allowed_markets": ["BTC/USDT:USDT"], "...": "..." },
     "weight_spec": { "...": "fixed, change_only 등" }}
  ]
}
```

| 키 | 의미 |
|---|---|
| `name` | 고유 이름. 결과 메타데이터 `strategy_sleeves`에 기록 |
| `capital` | 계좌 자산 대비 배율(0 이상, 합이 1을 넘어도 됨). 0이면 해당 sleeve 제외 |
| `universe_spec` | 생략하면 최상위 계좌 universe 사용 |
| `weight_spec` | 기존 비중 spec. `hedge`·`defensive_sleeve`·중첩 `strategy_sleeves`는 거부 |
| `zero_markets` | 종목 목록(기본 없음). 순위와 종목 수에는 넣고, 비중 계산(`target_average` 포함)이 끝난 뒤 이 sleeve에서만 뺀다. 빠진 몫은 다른 종목에 나누지 않는다. `excluded_markets`는 순위 전에 뺀다 |

동작 규칙:

- 피처는 `shared_feature_spec_template`(또는 `feature_spec_template`)에서 한 번 계산해 모든 sleeve가 쓴다.
  피처·가격·경고 데이터의 종목 범위는 최상위 계좌 universe가 정한다. sleeve의 `allowed_markets`가
  그 범위 밖이면 오류다. sleeve가 `exclude_warnings`를 쓰려면 계좌 universe도 `exclude_warnings`를 켜야 한다.
- sleeve마다 기존 순서대로 universe → 비중을 계산한다. sleeve는 종목에 처음 0이 아닌 목표를 낸 시각부터
  그 종목을 소유한다. 그 이전의 요청(빈 포지션에 대한 0)은 요청 없음으로 바꿔, 이후 데이터가 과거 요청을
  바꾸지 못하게 한다. 실행 가격은 소유 종목의 합집합만 불러온다(`prune_inactive_price_columns`와 무관).
- 기간 자르기는 모든 sleeve에 같은 시작 행을 적용한다. `first_weight`이면 어느 sleeve든 처음 목표를 낸 행이다.
  그 뒤 sleeve별로 `change_only` 변환(범위 `portfolio`/`asset` 포함)을 단독 실행과 같게 적용하고 결합한다.
- 결합: 어떤 시각에 종목을 소유한 sleeve 중 하나라도 요청하면 `Σ capital × sleeve의 최신 목표 비중`을
  주문하고, 아무도 요청하지 않으면 `NaN`(수량 유지)이다. 첫 요청 전 sleeve는 0으로 더한다.
  같은 종목의 롱·숏은 합산되어 순포지션으로 상쇄된다.
- 근사: 종목을 공유하는 sleeve들의 요청 시각이 다르면, 요청하지 않은 sleeve의 몫은 가격 변동 drift가 아니라
  마지막 목표 비중으로 다시 맞춰진다. 종목이 겹치지 않거나 같은 시각에 함께 리밸런싱하면 근사가 없다.
- 각 sleeve 목표는 계좌 전체 자산 기준이다. sleeve별 가상 자산은 추적하지 않는다.
- 엔진 단계 옵션(`position_exposure_cap`, 수수료, 레버리지, `margin_mode`)은 결합된 순포지션에 계좌 전체로 적용된다.
- `preselection`과 함께 쓸 수 없다. sleeve universe 결과는 그리드 universe 캐시에 저장하지 않는다.
- 워크포워드·PBO·SPA 구간: sleeve마다 전체 기간 비중을 만든 뒤 구간 `[시작, 끝)`을 잘라 sleeve별 `change_only`를 적용하고
  결합한다(단일 전략 구간과 같은 규칙: 구간 시작 시 빈 계좌, 관측 데이터 정책은 구간 기준, holding은 구간 이후 청산 무시).
  구간 안에서 0이 아닌 요청이 없는 종목은 제외한다. 소유 시작은 처음 0이 아닌 목표 시각이라 구간 이후 데이터가
  구간 결과를 바꾸지 않는다.
- 메모리·속도: sleeve 비중은 요청 행만 압축해 보관한다(`change_only`는 전체 기간 변환 행을 보관하고 구간 시작 상태를
  복원). 워크포워드는 같은 피처·경고 객체, sleeve 비중 설정, 구간 데이터 정책 적용 후 universe, holding 구간이
  같으면 sleeve 준비 결과를 구간 간에 재사용한다.

## VectorBT Spec

```json
{
  "price_column": "trade_price",
  "periods_per_year": 252,
  "fees": 0.0005,
  "slippage": 0.0,
  "benchmark_market": "PORTFOLIO_GROUP_REBALANCE",
  "benchmark_mode": "portfolio_group_rebalance",
  "benchmark_rebalance_frequency": "monthly",
  "benchmark_listed_normalize": true,
  "trim_start_mode": "timestamp",
  "trim_start_timestamp": "2008-03-03 00:00:00"
}
```

`periods_per_year`는 CAGR, Sharpe, Sortino, Calmar, Martin, 변동성, 트래킹에러와 벤치마크
성과지표에 공통으로 적용할 연간 bar 수다. 생략하면 일봉은 `252`, 분봉은
`365 × 일중 bar 수`를 사용한다. 따라서 24시간 암호화폐 60분봉은
`8760`으로 계산된다. 다른 거래일·거래시간 체계는 실제 연간 관측 수를
명시한다. 전략과 벤치마크에는 항상 같은 값이 적용된다.

주요 키:

| 키 | 의미 |
|---|---|
| `price_column` | 백테스트 수익률 계산 가격. 국내 ETF·국내 주식 캐시는 분배금·현금배당이 들어간 `total_return_price`를 쓴다(`trade_price`는 분배금·배당 누락, DATA-020·DATA-023). 국내 주식의 신호 피처는 `trade_price`로 계산한다 |
| `fees` | 거래 수수료 |
| `slippage` | 슬리피지 |
| `benchmark_market` | 단일 벤치마크 종목 또는 portfolio group benchmark 이름 |
| `benchmark_mode` | `single_market`, `portfolio_group_rebalance` 등 |
| `benchmark_rebalance_frequency` | 포트폴리오형 벤치마크 리밸런싱 주기 |
| `benchmark_listed_normalize` | 상장된 종목만으로 벤치마크 비중 정규화 |
| `benchmark_price_column` | 벤치마크 전용 가격 column을 따로 쓸 때 |
| `benchmark_source_cache_dir` | 단일 종목 벤치마크를 전략과 다른 wide cache에서 읽을 때. 생략하면 최상위 `source_cache_dir`를 사용한다. |
| `trim_start_mode` | 시작점 자르기 방식 |
| `trim_start_timestamp` | 고정 시작일 |
| `engine` | `vectorbt`(기본) 또는 선택 설치한 `freqtrade` 선물 백테스트 |
| `timeframe` | `daily` 또는 `60m` 같은 분 단위 주기. 생략하면 기존 가격 디렉터리 이름으로 추정한다. |
| `init_cash` | 초기 계좌 자산. 기본 `1000000`; USDT 선물에서는 단위가 USDT다. |
| `freqtrade` | 아래 선물 어댑터 설정. `engine="freqtrade"`일 때만 사용한다. |
| `execution_availability` | 거래정지·상장폐지 체결 처리. 아래 절 참조. `engine="vectorbt"` 전용, 생략하면 꺼짐 |
| `risk_free_rate` | Sharpe·Sortino·수정샤프·Jensen alpha의 무위험수익률. 아래 절 참조. 생략하면 0 |
| `factor_regression` | 다팩터 회귀(알파·팩터 노출, 선택적으로 시장 타이밍). 아래 절 참조. 생략하면 꺼짐 |

### 무위험수익률과 성과 지표 (`risk_free_rate`)

```json
"risk_free_rate": {"file": "data/macro/risk_free_rates_wide.csv", "column": "KR_CD91"}
"risk_free_rate": {"annual_pct": 3.0}
```

- 파일은 날짜별 연 % 금리 CSV다. 각 bar는 직전 bar 시각까지 알려진 금리를 쓰고(첫 bar는 자기 시각 기준),
  연 금리 `r`을 `(1 + r/100)^(1/periods_per_year) − 1`로 bar 수익률로 바꾼다. 금리가 첫 bar보다 늦게
  시작하면 오류다. 마지막 관측일 이후 bar는 마지막 값을 쓰며, 그 날짜를 `Risk-Free Rate Last Observation`에 기록한다.
- 적용 지표: `Sharpe Ratio`, `Sortino Ratio`(하방편차도 초과수익 기준), `Modified Sharpe Ratio`, 벤치마크의
  같은 지표, `Annualized Jensen Alpha [%]`(전략·벤치마크 초과수익으로 CAPM 회귀). 정보비율·트래킹에러·
  `Annualized Excess Return [%]`(전략 − 벤치마크)·CAGR·Calmar·Martin·`CVaR 5% Sharpe`는 무위험수익률과 무관하게 계산한다.
- 같은 키를 그리드(`vectorbt_spec`), walk-forward(창별·이어붙인 요약), TPE(`backtest.risk_free_rate`, Sharpe·Sortino 목적함수)가 읽는다.
  단일 백테스트는 `--risk-free-rate-json`으로 준다. PBO·SPA의 자체 Sharpe 계산에는 적용하지 않는다.
- 결과 열 `Risk-Free Rate Source`, `Risk-Free Rate Mean [%]`(bar 평균 연율)에 사용한 금리를 남긴다.

금리 파일 갱신(기존 다운로드 스크립트, ECOS는 `.env`의 `ECOS_API_KEY` 필요):

```powershell
py scripts/download_stock_prices.py --fred-series DTB3 --ecos-series 817Y002/D/010502000=KR_CD91 `
  --start 2000-01-01 --out-csv data/macro/risk_free_rates_wide.csv
```

`DTB3`는 FRED 미국 3개월 국채(일별), `KR_CD91`은 한국은행 ECOS CD(91일) 일별 금리다.

함께 출력하는 지표(무위험수익률 설정과 무관한 값은 기존과 같다):

| 열 | 정의 |
|---|---|
| `Annualized Volatility [%]`, `Benchmark Annualized Volatility [%]` | bar 수익률 모표준편차 × √`periods_per_year` |
| `Tracking Error [%]` | (전략 − 벤치마크) bar 수익률 모표준편차 × √`periods_per_year` |
| `Modified Sharpe Ratio`, `Benchmark Modified Sharpe Ratio` | Israelsen 방식. ER = 연환산 평균 초과수익, σ = 연환산 초과수익 표준편차일 때 ER ≥ 0이면 ER/σ, ER < 0이면 ER×σ |
| `Recent 3M/6M/3Y/5Y …` | 마지막 bar에서 거슬러 올라간 기간의 누적 수익률·벤치마크 수익률·IR·AIR·MDD. 3Y·5Y는 `CAGR [%]`과 `Benchmark CAGR [%]`도 낸다 |

`Recent 3M/6M/3Y/5Y`는 기간을 채워야 값을 낸다. 곡선 시작이 기간 시작보다 곡선의 최대 bar 간격(주말·휴장)을 넘게 늦으면 빈 값이다. 기존 `Recent 1Y/2Y`는 기간이 짧아도 있는 구간으로 계산하는 기존 동작을 유지한다.

### 다팩터 회귀 (`factor_regression`)

```json
"factor_regression": {
  "file": "data/factors/kr_stock/factor_returns_daily.csv",
  "columns": ["MKT", "SMB", "HML", "UMD"],
  "frequency": "M",
  "timing": "henriksson_merton"
}
```

- 파일은 날짜별 일별 팩터 수익률과 `RF` 열이 있는 CSV다(`scripts/build_factor_returns_v2.py` 출력, 위 "팩터 수익률 v2").
- 전략 자산곡선의 일별 수익률과 지정한 팩터·`RF`가 모두 있는 날짜만 쓴다. 각 계열을 `frequency` 기간(`M` 월, `W` 금요일 끝 주,
  `D` 일)으로 복리 합산한 뒤 `(전략 − RF) = α + Σ β·팩터 + ε`를 OLS로 추정한다. 팩터 열은 매일 재조정하는 무비용 포트폴리오 수익률로 보고 그대로 복리 합산한다.
  `RF`는 백테스트의 `risk_free_rate`가 아니라 팩터 파일의 값을 쓴다(MKT와 같은 금리).
- t값은 Newey-West 표준오차(Bartlett 가중, 소표본 보정 없음 — statsmodels `cov_type="HAC"` 기본과 같음)로 낸다.
  `newey_west_lags` 기본값은 ⌊4·(관측수/100)^(2/9)⌋. 관측수가 `min_observations`(기본 M 24, W 52, D 250) 또는 팩터 수 + 2보다 적으면 값을 비우고
  `Factor Regression Status`를 `insufficient_observations`로 둔다. 파일·열이 없거나 키가 잘못되면 오류로 멈춘다.
- 결과 열: `Factor Model`, `Factor Regression Frequency/Start/End/Observations`, `Factor Newey-West Lags`, `Factor Alpha [%]`(기간 알파 × 12·52·`periods_per_year`, 산술 연율),
  `Factor Alpha t`, `Factor Beta <팩터>`, `Factor t <팩터>`, `Factor R2`, `Factor Adj R2`, `Factor Regression Status`. 다른 결과 열은 바뀌지 않는다.
- `timing`(선택): 위 모델에 `timing_column`(기본 `MKT`, `columns` 중 하나) m으로 만든 항을 하나 더한 두 번째 회귀를 따로 추정한다.
  `henriksson_merton`은 max(0, m)을 더해 하락장 노출 = β, 상승장 노출 = β + γ로 본다. `treynor_mazuy`는 m²을 더한다.
  결과는 `Factor Timing Model/Alpha [%]/Alpha t/Gamma/Gamma t/Contribution [%]/R2` 열(Henriksson-Merton은 `Factor Timing Down Beta`, `Factor Timing Up Beta` 추가)에 따로 남기고,
  기본 모델의 열은 바뀌지 않는다. `Contribution`은 γ × 추가 항의 평균을 알파와 같은 방식으로 연율화한 값이다.
  월 단위로 현금 비중을 바꾸는 전략은 γ > 0(하락장 노출이 낮음)으로 나타날 수 있고, 모멘텀은 상승장 뒤 시장 노출이 커지는 성질 때문에 γ가 음수로도 나온다.
- 그리드(`vectorbt_spec`)와 단일 백테스트(`--factor-regression-json`)가 읽는다. walk-forward·TPE는 아직 읽지 않는다.

### 거래정지·상장폐지 체결 처리 (`execution_availability`)

```json
"execution_availability": {"volume_column": "candle_acc_trade_volume"}
```

`source_cache_dir`의 `<volume_column>.parquet`를 읽어 체결 단계에서만 적용한다. 캐시와 피처 값은 바꾸지 않는다.

- 거래 가능 bar = 실행 가격이 유한하고 거래량이 0보다 큰 bar. 거래량이 결측이면 거래 불가로 본다.
  가격은 있는데 거래량 관측이 전혀 없는 종목은 오류로 중단한다.
- 거래 불가 bar의 목표 비중 요청(매수·매도 모두)은 그 종목의 다음 거래 가능 bar에 같은 목표 비중으로 체결한다.
  그 전에 새 요청이 오면 새 요청으로 대체한다. vectorbt `targetpercent`이므로 미룬 매수 수량은 체결일 계좌 자산 기준이다.
  보유가 없고 대기 요청도 없을 때의 0 요청은 주문 없음으로 둔다.
- 보유 목표가 남은 종목의 가격이 이후 끝까지 나오지 않으면, 가격이 끊긴 첫 bar에 마지막 유효 가격으로 0까지 매도해 정산한다.
  수수료·슬리피지는 일반 매도와 같이 적용한다. 합병 신주 전환·실제 청산 대금은 재현하지 않는 근사다.
  "끝까지 나오지 않음" 판정에는 실행 구간의 이후 가격을 쓴다. 가격이 끊겼다 다시 나오면 위의 거래 불가 규칙을 따른다.
- 정산 시점까지 체결되지 못한 0이 아닌 대기 요청(신규 매수 또는 보유분 리밸런싱)은 취소로, 실행 구간 끝까지
  거래 불가인 대기 요청은 미체결로 집계한다. 보유분은 취소와 별개로 위 규칙대로 정산된다.
- 그리드·워크포워드·단일 백테스트 요약에 `Deferred Non-Tradable Requests`, `Superseded Deferred Requests`,
  `Unfilled Requests At End`, `Canceled Requests At Delisting`, `Delisting Settlements`를 기록한다.
  그리드는 산출물 저장 시 `execution_availability_audit.json`(정산 종목·날짜·가격 포함)을 남긴다.

## 국내 주식·ETF 가격과 분류 옵션

### 국내 주식 캐시와 현금배당 (`total_return_price`)

`build_kr_stock_source_cache.py --include-total-return`(`--close-source krx` 필요)은 `trade_price` 옆에 `total_return_price`를
만든다. 계산은 국내 ETF와 같다. 각 종목의 첫 종가에서 시작해 종가 행마다 `(종가 + 그 행의 배당금) ÷ 직전 종가`를 곱하므로,
현금배당을 배당락일 종가로 같은 종목에 재투자한 것과 같고 이후 행이 붙어도 과거 값은 바뀌지 않는다. `trade_price`는 KRX 기준가로
수정한 종가라서, 배당금은 직전 종가 행의 `수정종가 ÷ 원종가`를 곱해 같은 단위로 바꾼다. 그날 비율은
`수정종가_t ÷ 수정종가_직전 + 배당금 ÷ 원종가_직전`이며, 배당락일에 분할·병합이 같이 있어도 실제 수익률과 같다.

- 원천: `data/kr_stocks/raw/fundamental_stock_dividends.parquet`(금융위 주식배당정보, `update_kr_stock_fundamentals.py --dividends-only`)와
  `data/kr_stocks/raw/krx_isin_map.parquet`(KRX 상장·상장폐지 종목 검색 목록의 ISIN→단축코드, `build_kr_stock_raw_cache.py --krx-isin-map-only`).
  둘 다 없으면 오류로 멈춘다. 배당 원천은 전체를 다시 받지만 data.go.kr이 상장폐지된 종목의 과거 행을 빼고 주므로, 새 자료에
  같은 `isinCd`·`dvdnBasDt`·`stckDvdnRcd` 행이 없는 기존 행은 남긴다(DATA-026, 보고서 `stock_dividends.retained_from_earlier`).
- 대상 행: 현금배당(`02`)과 동시배당(`03`)의 `stckGenrDvdnAmt`(주당 현금배당, 원)가 0보다 큰 행. 금액 0 행은 적용하지 않는다.
  최근 기준일의 0은 아직 정해지지 않은 배당인 경우가 많으므로, 캐시 끝 120일 이내 0 행 수를 `zero_amount_recent_rows`로 남긴다.
- 종목 연결: KRX ISIN 목록을 먼저 쓰고, 목록에 없는 보통주(`scrsItmsKcd` 0101)는 ISIN 본체(`KR7` 뒤 6자리)를 쓴다.
  목록과 겹치는 보통주에서 두 방식은 모두 같았다. 목록에 없는 우선주는 ISIN에서 단축코드를 확정할 수 없어 적용하지 않는다(`code_mapping.unmapped`).
- 배당락일: 기준일 이전(당일 포함) 마지막 거래일의 바로 전 거래일(T+2 결제). 거래일은 캐시 날짜이고, 캐시 끝 이후는 평일로 계산한다.
  배당락일에 그 종목 종가가 없으면(거래정지) 다음 종가 행에 적용한다. 배당락일이 캐시 끝 이후면 적용하지 않는다.
- 가격 확인: 국내 ETF와 같은 규칙으로 판정하되 기초지수 대신 시장 지수(`market_code`에 따라 KOSPI·KOSDAQ)를 쓴다.
  가격으로 확인되지 않아도 제외하지 않고 `applied_unconfirmed`로 적용한다. 결산배당은 금액이 배당락일 뒤 이사회에서 정해져
  배당락일 하락이 예상 배당만큼만 나타나는 경우가 많기 때문이다. 확인되지 않았고 직전 종가의 30%를 넘는 배당만 제외한다(`excluded_implausible`).
  결과는 `source_cache_report.json`의 `dividends`에 남는다.
- 신호: 국내 주식 config의 피처는 `trade_price`로 계산하고 `total_return_price`는 `price_column`(평가·체결 수익률)에만 쓴다.
  배당 금액과 일부 기준일은 배당락일 뒤에 공시되고 원천에 공시일이 없어, 신호에 쓰면 미래 정보가 들어간다.
- 한계: 세전 금액이며 지급일까지 현금으로 남는 대신 배당락일 종가로 재투자한다. 원천에 상장폐지 종목의 배당 이력이 일부만 있다
  (2026-12-02 확인: 2020년 이후 상장폐지 보통주 중 배당 원천 행이 있는 종목 42.5%, 상장 종목 95.5%). 2014년 이후 전체를 T+2 결제로 본다.

`--total-return-index-columns NAME=가격열:ETF코드:시장`은 `index_price`에 총수익지수 열을 더한다. ETF 원천의 그 ETF `IndexValue`
(총수익지수를 추종하는 ETF의 기초지수)를 첫 값부터 그대로 쓰고, 그 전 날짜는 첫 값에서 거꾸로 이어 붙인다:
`TR_직전 = TR_t ÷ (가격열_t ÷ 가격열_직전 + 시장 배당수익률_t)`. 시장 배당수익률은 직전 행 시장 구분이 그 시장인 전 종목의
`Σ(직전 시가총액 × 배당금 ÷ 원종가_직전) ÷ Σ 직전 시가총액`이다. 가격열이 `NaN`인 날은 비워 둔다. 쓰는 값:
`KOSPI_TR=KOSPI:328370:KOSPI`(PLUS 코스피TR, 2019-06-25부터 공식값), `KOSPI200_TR=KOSPI200:278530:KOSPI`(KODEX 200TR, 2017-11-21부터).
KRX 지수 목록(pykrx 검색, 171개)에는 두 총수익지수가 없다. 공식값과 겹치는 구간에서 같은 방식으로 앞으로 이은 값과 공식값의
연간 차이(연환산 로그, 가격지수 대비)는 `total_return_index.<열>.overlap`에 남는다.

### 국내 기업 주요제품 (KIND 상장법인목록)

`build_kr_stock_raw_cache.py --kind-listing-only`는 KRX KIND 상장법인목록 다운로드(유가·코스닥·코넥스)를 받아
`data/kr_stocks/raw/kind_listing/YYYYMMDD.parquet`(수집일 KST)에 저장하고 끝난다. `--include-kind-listing`은 일반 실행(`--update` 포함)의
다른 단계 뒤에 같은 저장을 한다. 같은 날 다시 받으면 그날 파일만 바꾸고, 이전 날짜 파일은 남는다.

- 열: `stock_code`(6자리 문자열, `0091L0` 같은 영문 포함 코드 유지), `company_name`, `kind_market`(유가·코스닥·코넥스),
  `kind_industry`(KIND 업종. 캐시의 KRX 업종 `industry_id`, 기업개황 KSIC와 다른 분류), `main_products`, `listing_date`,
  `homepage`, `collected_date`, `fetched_at`. 빈 칸은 결측이다. 대표자명·결산월·지역은 저장하지 않는다.
- 2,000행 미만이거나 종목코드가 잘못되었거나 중복이면 아무것도 쓰지 않고 오류로 멈춘다(`lxml` 필요).
- 수집 시점에 상장 중인 회사의 그날 기준 정보다. 상장폐지 회사가 없고 과거 값도 없으므로 캐시 프레임과 백테스트에는 넣지 않는다.
- `export_kr_query_tables.py`는 `--kind-listing-dir`(기본 위 폴더)의 가장 최근 파일을 `company_products` 표로 내보낸다.
  파일이 없으면 이 표만 건너뛴다. manifest에 원본 파일명(`source_snapshot`)이 남는다.

### 국내 ETF 캐시와 분배금 (`total_return_price`)

`scripts/kr_etfs/build_kr_etf_source_cache.py`는 `trade_price`(pykrx 종가) 옆에 `total_return_price`를 만든다.
각 ETF의 첫 종가에서 시작해 종가 행마다 `(종가 + 그 행의 분배금) ÷ 직전 종가`를 곱한다. 분배금을 분배락일
종가로 같은 ETF에 재투자한 것과 같고, 이후 행이 붙어도 과거 값은 바뀌지 않는다. 국내 ETF 백테스트는
`"price_column": "total_return_price"`를 쓴다. 포트폴리오형 벤치마크도 같은 가격을 쓴다. 신호(피처 `source`,
`price_feature`, `compare.left_feature`, `market:종목:` 참조)도 같은 가격으로 계산한다. 라이브 주문 가격과 수량은
`trade_price`로 정한다. 같은 캐시의 `signal_price`(Yahoo 수정종가)는 갱신 방식 결함과 Yahoo 오류가 있어(DATA-021)
국내 ETF config에서 쓰지 않는다. 생성은 계속하며 다른 캐시를 만드는 스크립트가 읽는다.

- 분배금 원천: `data/kr_etfs/raw/distributions_yahoo.parquet`(`Date`, `Symbol`, `Amount` = 주당 원).
  `update_kr_etf_raw_prices.py`가 Yahoo 수정종가와 같은 요청(`actions=True`)에서 받는다. 분배금만 있고 가격이 없는
  Yahoo 행은 수정종가 파일에 넣지 않는다. `--update`는 수정종가와 같은 최근 구간만 받으므로, 파일이 없으면
  중단하고 `--distributions-only`로 과거 이력을 먼저 받게 한다(`--start`\~`--end` 구간을 종목별로 교체, 가격 파일은 건드리지 않음).
  캐시 빌드도 이 파일이 없으면 오류로 멈춘다.
- 적용 행: Yahoo 날짜에 그 ETF 종가가 있으면 그날, KRX 휴장일이면 그 ETF의 직전 종가 행, 거래일인데 그 ETF 종가가 없으면
  (거래정지 등) 다음 종가 행. 첫 종가 행 이전·마지막 종가 이후·캐시에 없는 종목의 분배금은 적용하지 않고 수를 남긴다.
- 가격 확인과 제외: 분배금 비율 = 분배금 ÷ 직전 종가, 초과수익 = ETF 수익률 − 기초지수(IndexValue) 수익률,
  잡음 = 직전 250행의 |초과수익| 중앙값(20개 이상, 현재 행 제외)이다. 비율이 잡음의 4배 이상이면 가격으로 확인할 수 있다고 보고,
  적용 행이나 그 ETF의 직전 종가 행에서 ETF 수익률 또는 초과수익이 `−0.5 × 비율` 이하이면 확인(`applied_confirmed`)한다.
  ETF 수익률도 보는 것은 편입 종목 배당락일과 겹쳐 가격지수가 함께 떨어지는 경우 때문이다.
  확인할 수 있는데 어느 쪽도 그만큼 떨어지지 않았으면 제외(`excluded_contradicted`)한다.
  비율이 작아 확인할 수 없으면(`applied_small`) 또는 지수·잡음 이력이 없으면(`applied_no_check`) 적용하되,
  확인되지 않은 분배금이 30%를 넘으면 제외(`excluded_implausible`)한다. 판정은 그 행까지의 데이터만 쓴다.
  결과는 `source_cache_report.json`의 `distributions`(규칙별 수, `status`별 수, 제외 목록 `excluded_bars`)에 남는다.
- 한계: 실제 분배금은 지급일에 현금으로 들어와 다음 매매 전까지 현금으로 남지만 여기서는 분배락일 종가로 재투자한다.
  세전 금액이다. Yahoo가 날짜를 틀리게 기록한 실제 분배금은 그 날짜에 가격 하락이 없어 제외될 수 있다
  (예: KOSPI200 ETF의 2022년 7월 분배금이 10-27로 기록). 작은 분배금의 날짜 오류·누락은 걸러지지 않는다.
  Yahoo 분배금은 2007년 이후만 있다.
- `augment_source_cache_with_synthetic_fx.py`는 원본 캐시에 `total_return_price`가 있으면 합성 종목을 붙여 함께 복사한다
  (합성 종목은 분배금이 없어 `trade_price`와 같다).

### 국내 ETF 분류 (`category_id`)

`build_kr_etf_source_cache.py --include-category`(기본 꺼짐)는 `--master-file`(기본 `data/kr_etfs/raw/etf_master.parquet`)의
`Category` 숫자를 `trade_price`와 같은 날짜·종목의 `category_id.parquet`(float64)으로 쓴다. master에 없거나 `Category`가 빈 종목은 `NaN`이다.
master에 `Category` 열이 없으면 오류로 멈춘다. 값은 1 국내 시장지수, 2 국내 업종·테마, 3 국내 파생, 4 해외 주식, 5 원자재, 6 채권, 7 기타다.
피처에서는 `"source": "custom:category_id"`로 읽고 `group_rank`의 `group_feature` 등에 쓴다. 가격과 같은 빌드에서 만들어지므로
사용자 정의 원천의 달력 검사(DATA-009)를 통과한다. 종목별 수·라벨·기준은 `source_cache_report.json`의 `category`에 남는다.

```
py scripts/kr_etfs/build_kr_etf_source_cache.py --include-category
```

- 한계: master는 현재 시점 목록 하나라서 시점별 분류가 아니다. 모든 행에 현재 분류가 들어가며, 분류가 바뀐 ETF는 과거에도 현재 분류로 묶인다.
  2026-12-02 캐시 기준 1,107개 종목 모두 master에 분류가 있다.
- `augment_source_cache_with_synthetic_fx.py`는 이 파일을 그대로 복사하며 합성 종목 열을 붙이지 않는다(합성 종목은 `NaN`).

## Grid 작성 규칙

`grid`에는 단순값만 넣는 것이 안전하다.

좋은 예:

```json
{
  "grid": {
    "top_n": [1, 2, 3],
    "weight_label": ["top1", "top2_8020"],
    "w1": [1.0, 0.8],
    "w2": [0.0, 0.2]
  }
}
```

피해야 할 예:

```json
{
  "grid": {
    "rank_weights": [[0.8, 0.2], [0.7, 0.3]]
  }
}
```

list를 grid 값으로 넣으면 결과 요약의 groupby나 plateau 계산에서 `unhashable type: 'list'`가 날 수 있다. 비중은 `w1`, `w2`, `w3`처럼 분해하고 `constraints`로 올바른 조합만 남긴다.

```json
{
  "constraints": [
    "(weight_label == 'top1' and top_n == 1 and w1 == 1.0 and w2 == 0.0) or (weight_label == 'top2_8020' and top_n == 2 and w1 == 0.8 and w2 == 0.2)"
  ]
}
```

### 그리드·검증 사전선별 (`preselection`, 선택 사항)

`scripts/run_cross_section_grid_v2.py`의 전수 grid와 같은 실행기의 TPE/random 후보 평가에서
사용하며, 같은 config를 받는 v2 PBO·SPA·WF 재계산에도 적용한다. 생략하거나 `null`이면
기존 로딩·유니버스·비중 경로를 유지하며 선별 파일도 읽거나
쓰지 않는다. 별도 선별 실행기나 새 피처 연산자를 만들지 않고 기존 FeatureSpec 의존성,
UniverseSpec 조건, Parquet 종목 열 제한 읽기를 연결한다.

```json
"preselection": {
  "rebalance_frequency": "daily",
  "universe_spec": {
    "feature_column": "liquidity_7d",
    "mode": "top_n",
    "top_n": 50,
    "ascending": false,
    "lag": 0,
    "signal_lag": 1
  }
}
```

- `universe_spec`는 필수다. 기존 `mode`, `value_filters`, `rank_filters`, `filter_stages`,
  `min_age_days`, 경고 제외, 허용/제외 종목 목록을 사용한다. 피처 이름은 기존
  `shared_feature_spec_template`와 렌더링된 `feature_spec_template`에서 찾고 필요한 선행
  피처만 계산한다. 원시 필드(`trade_price`, 거래량 등)를 직접 지정할 수도 있다.
  정의되지 않은 피처나 순환/상충 정의는 오류이며 임의의 대체 피처를 만들지 않는다.
- `rebalance_frequency` 기본값은 `daily`다. 기존 주기 판정으로 각 날짜/주/월 등의 첫 행에서
  선별 목록을 갱신하고 다음 갱신까지 유지한다. 기존 `every_bar`, `weekly`, `monthly`,
  `quarterly`, `semiannual` 등도 같은 의미로 사용한다. 실제 주문 주기는 기존 WeightSpec이
  담당한다. UTC 인덱스면 UTC 날짜 기준이며 로컬 날짜로 임의 변환하지 않는다.
- 지연은 기존처럼 `lag + signal_lag`이며 필터에도 `signal_lag`를 더한다. 위 예시는 직전
  물리 봉까지의 값을 사용한다. **전체 봉에서 지연 적용 후** 갱신 행을 추출한다. 일별로
  먼저 축약한 표에 1행 지연을 적용해 하루가 더 늦어지는 방식이 아니다. 조건의 지연은
  음이 아닌 정수여야 한다. 피처 자체의 시점/미래 정보 사용 규칙도 기존과 같다.
- 본 전략의 명시적 허용 종목과 사전선별의 허용 종목은 교집합, 제외 종목은 합집합이다.
  본 전략의 경고 제외와 최소 연령도 사전선별에 반영한다. 캐시 거래 가능 기간과 실제
  후보의 펀딩 시작/가격 제외 정책을 선별 피처·순위에 적용한다. 후보별 조건·정책이 다르면
  별도 선별 결과를 사용한다. grid 자리표시자는 이 블록에서도 렌더링된다.
- 전체 캐시 기간에 한 번이라도 선별된 종목의 합집합을 후속 계산의 허용 목록으로 전달한다.
  원래 `allowed_markets_file`를 함께 남겨 목록이 다시 확대되지 않게 한다. BTC 등 피처 참조,
  헤지·방어 자산은 계산에 보존한다. 종목별 이전 봉을 자르거나 미선별 날짜의 가격을 가리지
  않으므로 이후 진입의 롤링/베타 예열은 유지한다. 선별 합집합이 크면 절감 효과는 작다.
- 실제 UniverseSpec을 평가할 때 날짜별 선별 마스크를 **기본 자격에 먼저 교차**한다.
  이후 기존 값/순위/최종 선택 조건이 적용된다. 기간 합집합만으로 과거 진입을 허용하지
  않는다. 이 마스크는 비중 계산의 가격 사용 가능 마스크로 전달하지 않으며, 목록 변경을
  매 봉 강제 청산 명령으로 해석하지 않는다. 보유/청산은 기존 비중·주문 주기를 따른다.
- 후속 FeatureSpec에 `breadth`, `cross_rank`, `cross_percentile`, `group_demean`, `group_rank`,
  `group_percentile`, `corr_greedy_filter`가 있으면 입력 종목 범위를 유지하고 날짜별 선별만
  적용한다. 향후 선별 합집합이 과거 횡단면 계산값에 영향을 주지 않게 하기 위한 처리다.
  양수 `tail_hours`나 `portfolio_group`/`portfolio_group_rebalance` 벤치마크도 각각 원래
  시간축/벤치마크 종목 범위를 유지하기 위해 열 축소를 생략하고 콘솔에 사유를 출력한다.
- 결과 폴더의 `preselection/<key>.parquet`는 갱신 시점별 Boolean 목록,
  `<key>.json`은 원래 조건·피처·데이터 정책·선별 합집합·제외 기록·지문을 보관한다.
  같은 조건은 후보 간 공유하며 재실행에서도 재사용한다. 데이터 지문은 캐시 파일의
  크기·수정/생성 시각을 사용하며 코드·패키지 버전도 고려한다. Parquet 전체 내용의 해시는
  매번 계산하지 않으므로 내용을 바꾸면서 이 파일 속성까지 인위적으로 복원한 경우는
  감지하지 못할 수 있다. 이 경우 결과의 `preselection` 폴더를 비우고 재계산한다.
  저장된 선별 표 자체는 SHA-256으로 검사하며 손상되면 재계산한다. 조건·자료가 바뀌면
  새 key 파일이 생기고 이전 실험 기록은 자동 삭제하지 않는다.
- 요약 CSV에 `preselection_key`, `preselection_union_markets`, `preselection_candidate_markets`,
  `preselection_projection_enabled`가 추가된다. 상세 저장 시 specs의 `preselection.json`과
  백테스트 요약/선물 메타데이터에도 연결 경로를 남긴다. `features.json`·`universe.json`만으로
  단일 백테스트를 재실행하면 날짜별 선별이 재현되지 않으므로 원래 grid config와 선별
  기록을 함께 사용해야 한다.

검증 연결:

- `scripts/research/analyze_pbo.py`, `scripts/research/analyze_spa.py`,
  `scripts/walkforward/run_cross_section_grid_walkforward_v2.py`도 동일한 블록을 읽는다.
  기존 `--grid-config-json` 명령을 사용하며 새 CLI 인자는 없다. 선별·열 축소·날짜별
  조건 교차는 그리드와 같은 함수를 호출한다. 검증마다 결과 폴더의 `preselection/`에
  기록하며, 같은 실행 폴더에서의 재실행은 해당 선별 결과를 재사용한다.
- PBO/SPA는 후보별 전체 비중·자산곡선을 만들 때 이 조건을 적용한다. PBO의 CSCV 분할,
  점수 계산·상보 방향 계산·SPA 초과수익/부트스트랩 수식은 바꾸지 않는다. PBO/SPA의
  공용 피처 준비에는 후보별 펀딩 시작 정책과 `weight_market_scores_spec_template`도
  전달하며, 시작 정책이나 비중 점수가 다른 후보의 피처 캐시는 별도로 관리한다.
- WF는 fold 시작 전에 후보별 선별을 한 번 준비한다. IS·OOS 및 이어 붙이는 배포 구간
  모두 같은 후보의 날짜별 목록을 적용한다. 구간 첫날부터 선별 지표를 다시 예열하거나,
  주간/월간 선별의 갱신일을 구간 첫날로 옮기지 않는다. 기존 전체 과거 피처와 비중 이력을
  만든 뒤 평가 구간을 잘라 현재 목표를 재현하는 방식은 유지한다.
- 동적 유니버스의 미래 진입 종목 때문에 전체 검증 시작이 그 종목 상장일로 밀리지 않도록,
  옵션 사용 시 PBO는 공통 피처 시간축에서 출발해 자산곡선의 공통 구간을 정하고, SPA/WF는
  기본적으로 캐시의 시간축을 사용한다. 명시한 `trim_start_timestamp`는 그대로 적용한다.
  `tail_hours`를 쓴 SPA/WF는 기존 종목별 tail/기준 가격의 기간 처리를 유지한다.
- PBO/SPA 요약 JSON의 `preselection`에 후보별 key·기록 경로·열 축소 여부를 남긴다.
  SPA 후보 CSV에도 key를 기록하고 WF 후보 결과의 IS/OOS 열에도 key·기록 경로를 남긴다.
  선별 옵션이 잘못되면 검증에서도 명시적으로 오류를 낸다. 옵션 없는 기존 검증은 유지한다.

기존 48개 연구 config에는 자동으로 추가하지 않았으며, 활성화하면 기존 유니버스 조건에
앞단 선별이 추가된다. 특히 유동성→베타 순서와 베타 유효 종목 안에서 유동성을 고르는
순서는 서로 다른 전략 정의이므로 기존 조건을 자동 삭제하거나 순서를 바꾸지 않는다.

2026-11-03 실제 캐시의 선별 단계만 진단했다. 653종목×59,808시간봉에서 최근 168봉
거래대금 추정치 상위 50개를 매일 고르면 2,492개 갱신 시점의 선별 합집합은 585종목,
BTC 헤지를 더한 후속 대상은 586종목이었다. 48개 후보가 하나의 선별 결과를 공유했다.
단일 초기 실행의 선별 준비는 약 24.4초였고 전체 백테스트·최대 메모리는 측정하지 않았다.
현재 조건에서 종목 수 감소는 약 10%라 큰 속도 개선을 보장하지 않는다. 진단 산출물은
임시 폴더에서 확인 후 제거했으며 기존 실험 config·성과·원본 캐시는 변경하지 않았다.

### 그리드 피처 메모리 관리

별도 설정 없이 기존 피처·그리드 경로에서 적용한다. 원본 입력은 변경하지 않고 한 번만
작업 사본을 만들며, 동일한 거래 가능 마스크를 같은 의존성에 반복 적용하지 않는다.
피처 그래프의 재귀 함수 참조는 계산 종료 시 해제해 큰 배열이 순환 가비지 수거를
기다리지 않도록 한다. 수치 정밀도·워밍업·시점별 거래 가능 조건은 유지한다.

공통 피처는 첫 후보의 실제 펀딩 시작 정책으로 바로 준비한다. 다른 시작 정책이 있는
후보는 각 설정에 맞게 준비한 피처를 사용하며, 시작 정책이 없는 후보와도 섞지 않는다. 개별 후보에는
그 후보가 읽는 외부 피처만 전달하고, 이미 공통 입력에 있는 원시 필드는 다시 읽지 않는다.
`save_run_artifacts=false`이면 전체 후보의 피처·유니버스·비중·시장점수가 참조하지 않는
공통 중간 표를 계산 후 버린다. 비중의 중첩 기본값과 다른 후보의 베타 창도 보존한다.
상세 산출물을 저장하는 실행은 기존 전체 피처 구성을 유지한다. 필요한 이름을 안전하게
판정할 수 없는 잘못된 후보는 표를 버리지 않고 기존 오류 기록 경로에서 처리한다.

128MiB 노드 캐시에 들어갈 수 없는 큰 수치 피처는 재사용되지 않을 키를 만들기 위해
원본 전체를 해싱하지 않는다. 캐시에 들어가는 피처의 내용·기간·데이터 정책 기반 무효화는
유지한다. 디스크 피처 캐시나 새 CLI 옵션을 추가하지 않았다.

## 예시 1: 기본 월별 랭크모멘텀

```json
{
  "candle_dir": "data/stocks/daily",
  "source_cache_dir": "data/stocks_cache/kr_etf_daily",
  "out_dir": "data/grid/example_rank9_topn_v2",
  "run_name_template": "example_rank9_top{top_n}_v2",
  "shared_feature_spec_template": [
    {
      "source": "total_return_price",
      "steps": [
        { "kind": "simple_return", "params": { "window": 1 } },
        { "kind": "cross_rank", "params": { "descending": true } },
        { "kind": "calendar_mean", "params": { "freq": "M", "signal_timing": "same_period" } },
        { "kind": "calendar_rolling_sum", "params": { "freq": "M", "periods": 9, "skip_periods": 1, "signal_timing": "next_period" } }
      ],
      "column_name": "rank_score_m9_skip1"
    }
  ],
  "universe_spec_template": {
    "name": "{run_name}",
    "feature_column": "rank_score_m9_skip1",
    "lag": 0,
    "mode": "top_n",
    "top_n": "{top_n}",
    "ascending": true
  },
  "weight_spec_template": {
    "weighting": "equal",
    "gross_exposure": 1.0,
    "rebalance_frequency": "change_only",
    "universe_name": "{run_name}"
  },
  "vectorbt_spec_template": {
    "price_column": "total_return_price",
    "fees": 0.0005,
    "slippage": 0.0,
    "benchmark_market": "PORTFOLIO_GROUP_REBALANCE",
    "benchmark_mode": "portfolio_group_rebalance",
    "benchmark_rebalance_frequency": "monthly",
    "benchmark_listed_normalize": true
  },
  "grid": {
    "top_n": [1, 2, 5]
  }
}
```

## 예시 2: breadth로 전체 노출 조절

```json
{
  "shared_feature_spec_template": [
    {
      "source": "signal_price",
      "steps": [
        { "kind": "period_simple_return", "params": { "freq": "M", "periods": 3, "signal_timing": "next_period" } }
      ],
      "column_name": "return_3m"
    },
    {
      "compare": { "left_feature": "return_3m", "operator": "gt", "right_value": 0.0 },
      "column_name": "return_3m_pos"
    },
    {
      "source": "candle_acc_trade_price",
      "steps": [
        { "kind": "calendar_mean", "params": { "freq": "M", "signal_timing": "next_period" } }
      ],
      "column_name": "liquidity_prev_month_avg"
    },
    {
      "breadth": {
        "driver_feature": "liquidity_prev_month_avg",
        "signal_feature": "return_3m_pos",
        "mode": "top_n",
        "top_n": 200,
        "ascending": false
      },
      "column_name": "breadth_top200_pos3m_ratio"
    },
    {
      "compare": { "left_feature": "breadth_top200_pos3m_ratio", "operator": "gt", "right_value": 0.45 },
      "column_name": "risk_on_breadth45"
    }
  ],
  "weight_spec_template": {
    "weighting": "equal",
    "gross_exposure": 1.0,
    "gross_exposure_feature": "risk_on_breadth45",
    "gross_exposure_lag": 0,
    "gross_exposure_clip_min": 0.0,
    "gross_exposure_clip_max": 1.0,
    "rebalance_frequency": "change_only",
    "universe_name": "{run_name}"
  }
}
```

실제 config에서는 위 feature들을 기존 rank score feature와 함께 넣어야 한다. 이 예시는 breadth 블록만 보여준다.

## 예시 3: 월별 고정 개별 변동성 컷

```json
{
  "feature_spec_template": [
    {
      "source": "signal_price",
      "steps": [
        { "kind": "simple_return", "params": { "window": 1 } },
        { "kind": "rolling_std", "params": { "window": "{rv_window}" } },
        { "kind": "rolling_percentile", "params": { "window": "{rv_pct_window}" } },
        { "kind": "calendar_mean", "params": { "freq": "M", "signal_timing": "next_period" } }
      ],
      "column_name": "monthly_individual_rv{rv_window}d_pct{rv_pct_window}d"
    }
  ],
  "universe_spec_template": {
    "value_filters": [
      {
        "feature_column": "monthly_individual_rv{rv_window}d_pct{rv_pct_window}d",
        "operator": "le",
        "value": "{rv_cutoff}",
        "lag": 0
      }
    ]
  },
  "grid": {
    "rv_window": [12, 16],
    "rv_pct_window": [42, 63],
    "rv_cutoff_label": ["p80", "p84"],
    "rv_cutoff": [0.8, 0.84]
  },
  "constraints": [
    "(rv_cutoff_label == 'p80' and rv_cutoff == 0.8) or (rv_cutoff_label == 'p84' and rv_cutoff == 0.84)"
  ]
}
```

주의: 위 `universe_spec_template`는 부분 예시다. 실제 config에서는 `name`, `feature_column`, `mode`, `top_n` 등 기본 universe 키가 같이 있어야 한다.

## 예시 4: 월별 점수 2개월 유지

이미 월별로 계산된 점수를 2개월 동안 유지하려면 최종 점수 뒤에 `calendar_hold`를 붙인다.

```json
{
  "source": "rank_score_raw_m9_skip1",
  "steps": [
    {
      "kind": "calendar_hold",
      "params": {
        "freq": "M",
        "hold_periods": 2,
        "signal_timing": "same_period",
        "anchor": "calendar"
      }
    }
  ],
  "column_name": "rank_score_raw_m9_skip1_hold2m"
}
```

주의:

- 앞 단계에서 이미 `calendar_rolling_sum(..., signal_timing="next_period")`를 썼다면 `calendar_hold`는 보통 `signal_timing="same_period"`를 쓴다. 둘 다 `next_period`로 두면 한 달 더 늦어질 수 있다.
- 원천 일별 값을 바로 월별로 확정하고 다음 기간부터 N개월 유지하려면 `calendar_hold`에서 `signal_timing="next_period"`를 쓸 수 있다.
- 이 기능은 점수 자체를 덜 자주 바꾸는 기능이다. 주문만 덜 자주 내는 `rebalance_frequency="quarterly"`와 다르다.

## Live profile과 grid 조합

라이브 profile은 보통 연구 config 전체를 다시 쓰지 않고, 연구 config와 특정 grid context를 연결한다.

```json
{
  "name": "kr_etf_example_live",
  "strategy": {
    "config_json": "configs/live/grid_kr_etf_cat24_rank9_top_weight_breadth_validation_v2.json",
    "source_cache_dir": "data/stocks_cache/kr_etf_daily",
    "feature_tail_rows": 1000,
    "live_extend_to_as_of": true,
    "live_extend_max_stale_days": 7,
    "live_extend_weekdays_only": true,
    "context": {
      "weight_label": "top2_w8020",
      "top_n": 2,
      "w1": 0.8,
      "w2": 0.2,
      "w3": 0.0,
      "breadth_label": "breadth200_gt45",
      "risk_feature": "risk_on_breadth_top200_pos3m_gt45"
    }
  }
}
```

라이브로 연결하기 전에 확인할 것:

- `context`가 grid/constraints에서 실제 valid 조합인지 확인한다.
- 연구 config의 `source_cache_dir`와 live profile의 `source_cache_dir`가 일치하는지 확인한다.
- live에서 필요한 원천 column이 cache에 있는지 확인한다.
- `change_only` 전략은 수동매매 후에도 다음 실행에서 현재 보유와 목표 비중을 다시 비교하는지 preview로 확인한다.

### 주식 라이브의 현금 보충과 참조 종목 캐시

`trading.cash_topup_enabled`(기본 false)와 `trading.cash_topup_min_cash_pct`(기본 0)는 국내·해외 주식 라이브에서
이미 실행한 신호 변화 이후 남은 현금으로 목표 비중까지 매수만 하는 보충 매매를 켠다. 보충 판정은 현금 비율에서
목표 현금 비율 `max(1 − 목표 비중 합, 0)`을 뺀 초과 현금이 `cash_topup_min_cash_pct` 이상일 때다(경계 포함).
목표 비중 합이 1이면 현금 비율만 보는 이전 판정과 같다. 변동성 목표·노출 축소처럼 목표 합이 1보다 작은
전략은 의도한 현금을 보충 대상으로 보지 않는다(2026-12-04 변경 전에는 이 현금도 보충 매수했다).
계획 파일에 `cash_topup_target_cash_pct`, `cash_topup_excess_cash_pct`를 함께 기록한다.

해외 주식 라이브 profile의 `data.reference_tickers`는 전략 순위에 넣지 않을 참조 종목 가격을 별도 캐시 파일로 만든다.

```json
"data": {"reference_tickers": {"tip_price": ["TIP"]}}
```

`us_stock_live/data/update_cache.py`가 같은 기간·가격 필드·환율 설정으로 signal 가격(USD)을 받아
`source_cache_dir/tip_price.parquet`(열 `TIP-KRW`)에 쓰고, `signal_price.parquet`의 마지막 날짜 이후 행과
미완성으로 지운 날짜를 같이 지운다. 피처에서는 `market:TIP-KRW:custom:tip_price`로 참조한다. 이름은
Python 식별자여야 하며 `signal_price`, `trade_price`, `market_warning`, `market_meta`는 쓸 수 없다.
참조 종목을 `tickers`에 넣고 `signal_price`로 참조하면 피처 계산 종목(허용 종목 ∪ 참조 종목)에 들어가 일별 순위가 바뀐다.
옵션이 없으면 기존 명령만 실행한다.

## 작성 체크리스트

- 새 전략은 먼저 기존 transform/config로 표현 가능한지 확인한다.
- 전용 스크립트보다 범용 config 옵션을 우선한다.
- 새 transform이 필요하면 `features_v2.py`에 추가해야 하며, 기존 config가 그 transform을 쓰지 않으면 기존 동작은 바뀌지 않아야 한다.
- `calendar_mean`과 `rebalance_frequency`를 혼동하지 않는다.
- `grid`에는 list/dict 값을 직접 넣지 않는다.
- `rank_weights`는 `w1`, `w2`, `w3`처럼 나눠서 넣고 `constraints`로 묶는다.
- 그리드를 돌리기 전에 실제 후보 수를 센다. 백테스트는 돌지 않는다.

```powershell
@'
import json
from pathlib import Path
from lib.candidate_targets_v2 import _grid_combinations, _passes_constraints
config = json.loads(Path("configs/stocks/YOUR_CONFIG.json").read_text(encoding="utf-8"))
raw = _grid_combinations(config.get("grid", {}))
valid = [combo for combo in raw if _passes_constraints(combo, config.get("constraints", []))]
print(f"raw={len(raw)} valid={len(valid)}")
'@ | py -X utf8 -
```

- 일별 필터를 월별 전략에 붙이면 거래가 과도하게 늘 수 있다. 월별 전략에는 `calendar_mean(freq="M", signal_timing="next_period")` 같은 고정화가 필요한지 먼저 검토한다.
- 최종 후보는 `summary_results.csv`뿐 아니라 실제 `weights.csv`나 artifacts로 선택 종목과 거래 빈도를 확인한다.
- 국내 주식(`kr_stock_daily*` 캐시) config는 `vectorbt_spec_template.execution_availability`(`{"volume_column": "candle_acc_trade_volume"}`)를 넣는다. 상장폐지 종목이 포함된 캐시에서 빠지면 거래정지 가격으로 체결되거나 폐지 보유분 손익이 NaN이 되어 중단된다(DATA-001, DATA-019).

## Public release manifest v2

`configs/public_release_v2.json`은 비공개 저장소에서 공개 저장소로 동기화할 파일을 명시적으로 제한한다. 새 파일은 자동 공개되지 않으며, 공개하려면 `include`에 경로를 추가하고 검토해야 한다.

| 필드 | 역할 |
|---|---|
| `schema_version` | manifest 형식 버전. 현재 값은 `2`다. |
| `include` | 비공개 저장소를 원본으로 관리할 공개 파일의 명시적 allowlist다. |
| `preserve` | 공개 저장소에서만 관리하며 동기화나 prune으로 건드리지 않을 README와 예제 파일이다. 백테스트 사례 보고서 `notes/strategy_examples.md`는 비공개 저장소의 `include` 원본에서 동기화한다. |
| `deny` | 데이터, 캐시, 실계좌 설정, 로그, 상태 및 credential 계열 경로를 차단한다. |
| `ignore` | `__pycache__`처럼 Git에 공개되지 않는 로컬 생성물은 드리프트 계산에서 제외한다. |
| `forbidden_content_patterns` | 선택된 파일에서 private key나 알려진 token 형식을 탐지한다. |

먼저 쓰기 없는 검사를 수행한다.

```powershell
py scripts/export_public_release_v2.py --check --public-dir "C:\path\to\quant-trading-system-public"
```

검토가 끝난 뒤에만 동기화한다. 원본과 공개 저장소 Git 작업트리가 모두 깨끗해야 하며, 미관리 파일이 있으면 기본적으로 중단한다.

```powershell
py scripts/export_public_release_v2.py --sync --public-dir "C:\path\to\quant-trading-system-public"
```

미관리 파일을 검토하고 삭제하기로 결정한 경우에만 `--prune`을 추가한다. `--check` 종료 코드는 동기화 상태면 `0`, 안전하지만 차이가 있으면 `1`, manifest 오류나 민감정보 차단이면 `2`다.

기본적으로 원본 작업트리가 dirty면 동기화를 거부한다. 긴급하게 검토 완료된 작업트리 내용을 공개해야 할 때만 `--allow-dirty-source`를 명시하며, 이 경우에도 공개 저장소 작업트리는 반드시 clean이어야 한다.
