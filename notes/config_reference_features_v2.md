# 피처 설정

[설정 레퍼런스](config_reference_v2.md)의 한 부분이다. 피처의 재료(source)와 계산(transform), 조합 방법을 정리한다.

## Feature Spec

피처는 크게 다섯 방식으로 만든다.

### 1. source + steps

가장 일반적인 형태다. 원천 frame 하나에서 transform을 순서대로 적용한다.

특정 종목의 값을 출력 대상 종목 전체에 복제하려면
`source="market:<종목>:<원천 또는 피처>"`를 사용한다.
`market:KRW-BTC:trade_price`, `market:BTC/USDT:trade_price`와 함께
선물 형식 `market:BTC/USDT:USDT:trade_price`도 지원한다. 선물 종목명의
정산통화 접미사 `:USDT`는 종목명에 포함된다. 별도 Parquet 원천은
`market:BTC/USDT:USDT:custom:funding_rate`처럼 지정하며
`funding_rate.parquet`의 `BTC/USDT:USDT` 열을 읽는다. 이 참조는 종목을
자동 수집하거나 신호를 지연하지 않는다. 같은 캐시 안에 원천과 참조 종목이 있어야 하며,
관측 시점·결측 처리·신호 지연은 기존 피처/비중 설정으로 따로 정한다.

```json
{
  "source": "signal_price",
  "steps": [
    { "kind": "simple_return", "params": { "window": 1 } },
    { "kind": "cross_rank", "params": { "descending": true } },
    { "kind": "calendar_mean", "params": { "freq": "M", "signal_timing": "same_period" } },
    { "kind": "calendar_rolling_sum", "params": { "freq": "M", "periods": 9, "skip_periods": 1, "signal_timing": "next_period" } }
  ],
  "column_name": "rank_score_raw_m9_skip1"
}
```

위 예시는 다음 의미다.

`일간 수익률 -> 횡단 랭크 -> 월평균 -> 9개월 합산, 최근 1개월 제외 -> 다음 달 적용`

### 2. compare

이미 만든 피처를 임계값이나 다른 피처와 비교해 0/1 신호를 만든다.

```json
{
  "compare": {
    "left_feature": "return_3m",
    "operator": "gt",
    "right_value": 0.0
  },
  "column_name": "return_3m_pos"
}
```

지원 연산자는 `gt`, `ge`, `lt`, `le`, `eq`, `ne`다. 다른 피처와 비교하려면 `right_value` 대신 `right_feature`에
피처 이름을 적는다.

### 3. breadth

특정 후보군 안에서 신호가 켜진 비율을 만든다.

```json
{
  "breadth": {
    "driver_feature": "liquidity_prev_month_avg",
    "signal_feature": "return_3m_pos",
    "mode": "top_n",
    "top_n": 200,
    "ascending": false
  },
  "column_name": "breadth_top200_pos3m_ratio"
}
```

위 예시는 전월 평균 거래대금 상위 200개 안에서 3개월 수익률이 양수인 비율을 만든다.

### 4. components

여러 피처를 가중합으로 합친다.

```json
{
  "components": [
    { "feature_column": "score_a", "weight": 0.7 },
    { "feature_column": "score_b", "weight": 0.3 }
  ],
  "combine": "weighted_sum",
  "column_name": "combined_score"
}
```

### 5. logical / state

여러 0/1 피처를 논리 결합하거나, entry/exit 상태를 유지하는 데 쓴다. 사용할 때는 기존 예시를 확인하고 작은 테스트를 먼저 돌리는 편이 안전하다.

보유 상태에 신호 기준 최대 보유기간을 설정할 수 있다. 예시는 다음과 같다.

```json
{
  "column_name": "short_holding",
  "state": {
    "entry_feature": "short_entry",
    "exit_feature": "short_exit",
    "cooldown_bars": 6,
    "max_holding_bars": 24
  }
}
```

- `max_holding_bars`는 생략/`null`이면 기존처럼 명시한 청산 조건까지 보유한다. 지정하면
  양의 정수만 허용한다. 0·음수·Boolean·실수·문자열은 오류다. 그리드에서는
  `"max_holding_bars": "{hold_bars}"`, `"hold_bars": [12, 24, 48]`처럼 기존 템플릿을 쓴다.
- `entry`가 참이 되어 보유 신호가 시작된 행을 k라 하면, N봉 제한은 k+N행에서 상태를 0으로
  전환한다. 진입 조건이 계속 참이어도 시계를 초기화하지 않는다. 일반 청산이 먼저 발생하면
  그 청산과 기존 재진입 대기가 우선한다. 이는 **실제 체결 시각이 아니라 신호상 진입 기준**이다.
- 만료는 같은 행에서 재진입하지 않으며 기존 `cooldown_bars` 대기를 적용한다. 추가로 진입
  조건이 한 번 거짓이 된 뒤에만 새 참 신호를 허용해, 지속된 동일 조건의 주기적 재진입을 막는다.
  만료 행에서 진입 조건이 거짓이면 초기화로 인정한다. 이는 시간 만료에만 적용하며 기존 일반
  청산의 재진입 동작을 바꾸지 않는다. `cooldown_bars`는 기존처럼 양쪽 신호가 유효한 행에서 센다.
- 단위는 입력 시계열의 물리 행이다. 연속 1시간봉 24행은 24시간, 연속 5분봉 24행은
  2시간이다. 불규칙/거래일 자료에서는 벽시계 시간이 아니다. 결측 행도 최대 보유기간에는
  포함하며 만료 행에는 입력 조건이 결측이어도 알려진 시간 만료로 0을 출력한다. 캐시의 거래
  가능 기간 마스크와 보유 중 필수 가격 검사는 그대로 적용한다.
- 출력 상태를 기존 `position_score_feature`로 사용하고 `position_score_lag: 1`을 적용하면
  다음 관측 봉 시가에 실행한다. 진입·청산에 동일한 지연이 적용된다. **시간청산을 매 봉 반영하려면**
  `rebalance_frequency: "change_only"` 또는 `every_bar`를 사용한다. `daily` 같은 주문 주기를
  지정하면 신호가 먼저 0이 되어도 실제 비중 갱신은 다음 주문 시점으로 늦어질 수 있다.
- 헤지는 기존처럼 최종 알트 목표 비중으로 계산한다. 두 알트가 서로 다른 시각에 만료되면
  해당 알트 목표를 0으로 만들고 BTC 헤지도 같은 갱신에서 부분 축소한다. BTC 자체에 별도의
  피처 보유 시계를 만들 필요가 없다. 모든 알트가 0이면 BTC 목표도 0이다. 실제 주문 거절이나
  시간 경과에 따른 실제 수량 노출까지 자동 보정하는 기능이라는 뜻은 아니다.
- 신호 기준 청산을 쓰는 전략은 `numba_futures.max_holding_hours`를 생략/`null`로 둔다.
  엔진 옵션은 실제 체결 기준의 별도 안전장치이며, 동시에 켜면 어느 쪽이 먼저 종료할 수 있다.
  이 기능은 `state`를 쓰는 기존 v2 계산 경로에 적용되며 엔진의 기본값을 바꾸지 않는다.

## 지원 source

현재 자주 쓰는 원천 column:

| source | 의미 |
|---|---|
| `trade_price` | 백테스트/거래 기준 가격 |
| `total_return_price` | 국내 ETF 캐시(`kr_etf_daily`)와 국내 주식 캐시(`kr_stock_daily`). KRX 종가에 분배금·현금배당을 배당락일 종가로 재투자한 총수익 가격. 백테스트 `price_column`과 피처 원천(`source`, `price_feature`)으로 쓸 수 있고, 주문 가격은 `trade_price`다. 국내 주식은 배당 금액이 배당락일 뒤에 정해지는 경우가 많아 신호에 쓰지 않는다. 아래 "국내 ETF 캐시와 분배금", "국내 주식 캐시와 현금배당" 참조 |
| `signal_price` | 신호 계산용 가격. 환산가격과 거래가격을 분리할 때 쓴다(해외 ETF 캐시: 원화 환산 `trade_price`, 현지 통화 `signal_price`). 국내 ETF 캐시의 값은 Yahoo 수정종가이며 결함이 있어(DATA-021) `total_return_price`를 쓴다. |
| `index_price` | 지수 벤치마크 가격 |
| `opening_price`, `high_price`, `low_price` | OHLC 보조 가격 |
| `candle_acc_trade_volume` | 거래량 |
| `candle_acc_trade_price` | 거래대금 |
| `market_cap` | 시가총액 |
| `market_code` | 시장 구분 |
| `price_available`, `marcap_available` | 가격/시총 사용 가능 여부 |
| `custom:fundamental_beginning_total_equity` | 현재 공시 사업연도의 직전 연도말 자기자본. 사업연도가 연속되고 재무제표 유형이 같을 때만 제공 |
| `custom:fundamental_issued_shares` | 결산일 기준 발행주식수. 시장 자료의 주식수와 정확히 일치한 공시 상세행만 사용 |
| `custom:fundamental_treasury_shares` | 발행주식수에서 유통주식수를 차감한 자기주식수 |
| `custom:fundamental_outstanding_shares` | 자기주식을 제외한 유통주식수 |
| `custom:fundamental_treasury_share_ratio` | 자기주식수 / 발행주식수 |
| `custom:fundamental_outstanding_share_ratio` | 유통주식수 / 발행주식수 |
| `custom:fundamental_outstanding_market_cap` | 시가총액에 유통주식 비율을 적용한 시가총액 |
| `custom:fundamental_stock_issuance_available`, `custom:fundamental_outstanding_share_available` | 주식발행 공시 및 유통주식 지표 사용 가능 여부 |
| `custom:fundamental_preferred_outstanding_share_ratio` | 상장 우선주 종목의 유통주식 / 발행주식. 같은 공시에서 발행주식수가 상장주식수와 맞는 우선주 행에서 구하고, 여러 우선주가 한 행에 합쳐 적혔으면 합계가 맞을 때 그 비율을 함께 쓴다 |
| `custom:fundamental_company_outstanding_market_cap` | 회사 유통 시가총액: 보통주 유통 시가총액 + 같은 회사 상장 우선주 시가총액 × 우선주 유통 비율(비율을 모르면 1). 우선주 코드는 보통주 코드 앞 5자리 + 0으로 묶는다. 보통주 값이 없으면 비운다 |
| `custom:fundamental_company_preferred_treasury_known` | 1 = 상장 우선주가 없거나 모든 우선주의 자기주식을 확인함, 0 = 자기주식을 모르는 우선주가 있어 빼지 않고 더함 |
| `custom:fundamental_net_share_supply_latest_fy_change` | 최근 완료 사업연도의 분할조정 유통주식수 전년 대비 변화율 |
| `custom:fundamental_net_share_supply_latest_fy_available` | 연속된 두 사업연도의 유통주식수 변화율 사용 가능 여부 |
| `custom:fundamental_cash_dividend_ttm_amount_proxy` | 주당배당금과 배당기준일 발행주식수로 추정한 최근 달력 12개월 보통주 현금배당 총액 |
| `custom:fundamental_cash_dividend_available` | 금융위 주식배당 원천에서 해당 보통주를 식별할 수 있는지 여부 |
| `custom:fundamental_cash_dividend_latest_fy_amount_proxy` | 기업별 최근 완료 사업연도에 속한 보통주 현금배당 총액 추정치 |
| `custom:fundamental_cash_dividend_latest_fy_available` | 최근 완료 사업연도 배당총액의 지급일·배당기준일 주식수 연결이 완전한지 여부 |
| `custom:financial_sector_flag` | 1 = 은행·보험·증권·기타금융(일반 지주회사 제외)·리츠, 0 = 그 외. 재무 캐시 빌드 `--include-financial-sector-flag`로 만들며 규칙은 아래 연간 재무값 절 |

주식 수 프레임은 공시 접수 다음 날부터 쓰고, 결산일이 지금 값보다 새롭거나 같은 공시만 값을 바꾼다(옛 보고서의 늦은 정정은 새 값을 덮지 않는다, DATA-052). 원천은 금융위 주식발행정보(사업보고서, 정정되면 마지막 정정만 남음)다. 재무 캐시 빌드 `--include-dart-share-counts`를 켜면 DART 정기보고서 주식 총수(`update_kr_stock_fundamentals.py --share-counts-only`, 분기·반기 포함)와 정정 전 원래 보고서 본문의 "주식의 총수" 표(`--share-count-documents-only`)를 더하고, 합계 행의 발행주식수가 상장 보통주 수와 같으면 합계 행을 보통주 행으로 쓴다(의결권 유무로 나눠 적은 공시, 보통주 행 숫자가 서로 안 맞는 공시). 두 다운로드는 한 번에 보낼 요청 수 상한(`--share-count-max-requests`, `--share-count-document-max-requests`)이 있고, `--share-count-priority-codes`의 종목부터 받는다.

배당수익률은 `fundamental_cash_dividend_ttm_amount_proxy`를
`market_cap`으로 나누어 계산합니다. 주당배당금을 배당기준일의
발행주식수로 환산하므로 주식분할 전후의 주당 단위가 섞이지 않습니다.
사업연도 기준 배당수익률은
`fundamental_cash_dividend_latest_fy_amount_proxy`를 `market_cap`으로
나누어 계산합니다. 사업연도 배당총액은 해당 사업보고서와 그 사업연도의
모든 양수 현금배당 지급일이 확인된 뒤부터 사용합니다. 무배당 사업연도는
사업보고서 제출 다음 거래일부터 `0`으로 반영합니다.
주주환원수익률은 이 배당수익률에서
`fundamental_outstanding_market_cap / trade_price`의 12개월 변화율을
차감하여 구성할 수 있습니다. 배당 캐시는 실제 현금 지급일을 기준으로
하므로 배당 공시일을 추정하지 않습니다.
사업연도 기준 주주환원수익률은 사업연도 기준 배당수익률에서
`fundamental_net_share_supply_latest_fy_change`를 차감하여 구성합니다.
유통주식수가 감소하면 변화율이 음수이므로 주주환원수익률에는 양수로
기여하고, 신규 발행으로 증가하면 음수로 기여합니다. 사업연도
유통주식수는 결산일의 `market_cap / trade_price`에 해당 사업보고서의
유통주식 비율을 적용해 분할조정합니다. 따라서 결산 후 발생한 분할이나
합병을 이전 사업연도의 신규 발행으로 오인하지 않습니다.

연간 재무값(`fundamental_roe`, `fundamental_net_income` 등)의 공개 규칙
(`scripts/kr_stocks/build_kr_stock_fundamental_cache.py`):

- 기본: 값은 data.go.kr 요약재무의 값이고, 해당 사업연도의 마지막 사업보고서(정정 포함)
  접수일 다음 날부터 사용합니다. 요약재무는 정정 후 값이므로 원공시일로 앞당기지
  않습니다. 몇 년 뒤 일괄정정이 나온 종목은 그 정정일까지 해당 연도 값이 없습니다.
- `--use-xbrl-versions`(빌드 옵션): 사업보고서의 원공시·정정공시를 각각 접수일 다음
  날부터 반영합니다. 마지막 공시는 요약재무 값을 쓰고, 그 이전 공시는 OpenDART
  사업보고서 XBRL(`fnlttXbrl`)에서 읽은 그 공시 자체의 값을 씁니다. 이전 공시의
  XBRL이 없거나 같은 재무제표 유형(연결/별도)이 없으면 그 버전은 건너뜁니다.
  XBRL에서 읽지 못한 항목과 자본금은 그 버전에서 결측입니다(최종값을 빌려 쓰지 않음).
  요약재무에서 결측·0인 항목은 마지막 공시의 XBRL 값으로 채웁니다. 기초자본은 해당
  이벤트 공개일에 알려진 직전 사업연도 버전의 자본입니다. 필요한 XBRL은
  `update_kr_stock_fundamentals.py --include-xbrl-versions`(또는 `--xbrl-versions-only`)로
  받으며 `data/kr_stocks/raw/fundamental_xbrl_values.parquet`와 압축 인스턴스 폴더
  `fundamental_xbrl_instances/`에 저장합니다. `--reparse-xbrl`은 API 호출 없이 저장된
  인스턴스를 다시 파싱합니다. 각 행에는 그 공시가 함께 실은 전기 값(`prior_end`, `{항목}_prior`)도 있습니다.
- `--fix-unit-scale`(빌드 옵션, `--use-xbrl-versions` 필요, DATA-027): 원 단위 숫자를 "천원"·"백만원"
  표기 아래 실어 값이 1,000배·100만 배로 들어간 공시를 그 배수로 나눕니다.
  - 판정: 공시의 전기 비교값(직전 사업연도 자산·부채·자본, 매출·영업이익·순이익·세전이익)을 그 공시가
    반영되는 날 이미 반영된 직전 사업연도 값(이 규칙으로 고친 뒤의 값)과 비교합니다. 값이 있는 항목이 2개 이상이고
    비율의 중앙값이 1,000 또는 1,000,000의 ±10% 안이면 그 배수로 봅니다. 재무상태표 항목(자본금 포함)과
    손익 항목은 따로 비교하고, 공시 하나에는 배수 하나를 씁니다(DATA-032). 재무상태표 판정이 그 배수이고,
    재무상태표를 비교할 수 없을 때만 손익 판정을 씁니다. 재무상태표가 맞는데 손익만 1,000배로 보이면
    (전기 손익을 다시 작성한 경우 등) 나누지 않습니다. 그 공시만 보고 판정하므로 나중 정보를 쓰지 않습니다.
  - 작게 들어간 쪽(비율 1/1,000)은 고치지 않습니다. 이 경우 틀린 쪽은 직전 연도 값입니다.
  - 직전 연도 값이 없거나 반영 전이거나, 비교값의 날짜가 직전 연도 결산일과 다르면 판정하지 않습니다.
    `fundamental_cache_report.json`의 `unit_scale`에 고친 건수(`corrected_rows`)와 판정이 1이 아닌 공시 목록
    (`corrected`: 적용 배수 `factor`, 찾은 배수 `balance_factor`·`flow_factor`)이 남습니다.
  - 비교값 출처: 정정 전 버전은 `fundamental_xbrl_values.parquet`의 `_prior` 열(필요하면
    `--xbrl-versions-only --reparse-xbrl`로 다시 파싱), 최종 버전은 `fundamental_quarterly_values.parquet`의
    사업보고서 행입니다.
  - 여러 해 내내 같은 배수로 틀린 회사는 비교 대상도 틀려 있어 찾지 못합니다.
- 분기 원천: `update_kr_stock_fundamentals.py --include-quarterly`
  (또는 `--quarterly-only`)가 `data/kr_stocks/raw/fundamental_quarterly_values.parquet`를 만듭니다.
  - 행 단위: 공시(`rcept_no`) × 재무제표(`statement` 110 연결·120 별도). 매출·영업이익·순이익·세전이익은
    분기 3개월(`_3m`, 사업보고서는 비움)과 회계연도 누적(`_ytd`, 사업보고서는 1년), 자산·부채·자본은 기말값입니다.
  - `source=multi_acnt`: OpenDART `fnlttMultiAcnt`(2016년 이후)로 받은, 받는 시점의 최신 공시 값입니다.
    `source=xbrl`: 같은 결산기의 다른 분기·반기 공시 버전(정정 전 원공시, 수집 뒤 정정)을 그 공시 XBRL에서
    읽은 값입니다. 사업보고서의 정정 전 값은 기존 `fundamental_xbrl_values.parquet`에 있습니다.
  - 그 공시가 함께 실은 전기 비교값: 재무상태표는 직전 사업연도 말(`prior_balance_date`, `{항목}_prior`),
    손익은 1년 전 같은 기간(`prior_period_end`, `{항목}_prior_3m`·`_prior_ytd`)입니다.
  - 다중회사 API 응답 원본은 `fundamental_quarterly_multi_raw/{사업연도}_{보고서코드}.parquet`에 그대로 저장합니다.
    `--reparse-xbrl`이면 값 파일을 이 원본과 저장된 XBRL에서 API 호출 없이 다시 만듭니다.
  - `--quarterly-refresh-years`(기본 2): 저장된 해도 최근 N개 사업연도는 다시 받습니다. 그 이전 해는
    새로 매핑된 회사만 받습니다. 연도·보고서 묶음은 모든 호출이 성공해야 저장합니다.
  - 공개일은 공시 목록의 접수일입니다. 접수번호 앞 8자리보다 1\~3일 늦은 경우가 있어 둘 중 늦은 날을 씁니다.
  - 원화가 아닌 통화로 보고하는 회사가 있어 `currency`를 함께 둡니다.
- `--include-quarterly`(빌드 옵션): 분기 원천으로 분기 프레임 16개를 씁니다(`scripts/kr_stocks/quarterly_fundamentals.py`).
  config에서는 `custom:fundamental_q_revenue`처럼 읽습니다.
  - 공시 하나가 이벤트 하나이고, 접수일(목록 접수일과 접수번호 앞 8자리 중 늦은 날) 다음 날부터 반영합니다.
    분기·반기·사업보고서와 그 정정 공시가 각각 자기 접수일에 반영됩니다. 연결재무제표가 있으면 연결, 없으면 별도를 씁니다.
  - 이미 반영된 결산기보다 오래된 결산기의 정정공시는 최신 값을 덮어쓰지 않습니다. 최신 공시에 없는 항목은
    이전 분기 값을 이어 쓰지 않고 결측입니다.
  - 프레임(금액은 원, 비율은 소수):
    - `fundamental_q_revenue`·`_operating_profit`·`_net_income`: 최근 분기 3개월 값. 4분기는 사업보고서 1년 값에서
      그 사업보고서가 반영되는 날 이미 반영된 같은 회계연도 3분기 누적값을 뺍니다.
    - `fundamental_ttm_revenue`·`_operating_profit`·`_net_income`: 최근 4개 분기 합. 누적값 + 직전 사업연도 값 − 그 공시가
      실은 전년 같은 기간 누적값입니다. 사업보고서는 1년 값 자체입니다. 직전 사업연도 값은 그날 이미 반영된 버전입니다.
    - `fundamental_q_revenue_yoy`·`_operating_profit_yoy`·`_net_income_yoy`: 같은 공시가 실은 1년 전 같은 분기 값 대비
      변화율 `(현재 − 전년) / |전년|`. 전년이 0이면 결측입니다. 4분기의 전년 값은 전년 사업연도 값 − 전년 3분기 누적값이고,
      전년이 1년이 아닌 사업연도(결산월 변경)면 결측입니다.
    - `fundamental_ttm_roe`(TTM 순이익 / 기말 자본, 자본 0 이하는 결측), `fundamental_ttm_operating_margin`
      (TTM 영업이익 / TTM 매출).
    - `fundamental_q_total_assets`·`_total_liabilities`·`_total_equity`: 그 공시의 기말값.
    - `fundamental_q_period_end`(최근 반영 결산일, `YYYYMMDD` 숫자, float64), `fundamental_q_available`(1 = 반영된 공시 있음).
  - 단위 오류(DATA-027, DATA-032)는 `--fix-unit-scale`과 같은 판정(`unit_scale_factors`, 공시 하나에 배수 하나)을
    결산일 순서로 적용하며, 이 옵션과 상관없이 항상 적용합니다. `--fix-unit-scale`을 함께 쓰면 두 가지가 더해집니다.
    앞 분기 공시가 없어 재무상태표 비교 대상이 없으면, 같은 회사·재무제표 종류·통화의 보정된 연간 공시 값(그 공시가 반영되는 날
    이미 반영된 것)과 비교합니다. 사업보고서는 연간 판정이 결정한 같은 공시의 배수(1 포함)를 그대로 씁니다.
    목록은 보고서 `quarterly.unit_scale.corrected`에 전부 남습니다.
  - 원화가 아닌 공시의 금액은 결측이고 비율은 둡니다. 4분기·TTM·단위 오류 판정은 통화가 같은 공시끼리만 합치거나 비교해서,
    보고 통화를 바꾼 직후에는 TTM 비율과 4분기 YoY가 결측입니다. 사업보고서의 정정 전 버전은 통화가 없어 같은 회사의 가장 가까운
    결산기(같은 결산기 사업보고서 우선) 통화를 씁니다. 1년이 아닌 사업연도(350\~380일 밖)의 사업보고서는 4분기·TTM이 결측입니다.
  - TTM은 원천(`fnlttMultiAcnt`)이 2016년부터라 대략 2017년부터 나옵니다. 사업보고서의 정정 전 버전은 `--use-xbrl-versions`일
    때만 이벤트로 쓰고, 아니면 최종 사업보고서만 씁니다. 이 경우 나중에 정정된 사업연도는 정정일까지 4분기 값과 다음
    분기들의 TTM이 결측입니다.
  - 분기 원천에 사업보고서가 없는 회사·사업연도(주로 2015년)는 빌더의 연간 이벤트(단위 보정 뒤, 1년이 아닌 기간은 제외)를
    사업보고서 이벤트로 넣어 2016년 TTM의 직전 연도로 씁니다(DATA-034). 이 이벤트에는 전기 비교값이 없어 그 자신의 전년 대비 값은
    결측입니다. 넣은 건수는 보고서 `quarterly.annual_reports_added`에 남습니다.
  - 분기 원천도 원천 시각 검사 대상입니다(`quarterly`). 갱신 스크립트는 실패한 묶음과 남은 XBRL 대상이 없을 때만 시각을
    기록합니다. 분기 원천이 목록보다 나중인 것은 허용합니다(각 공시는 자기 접수일에 반영). 분기 누적값과 3개월 값 합의
    불일치는 고치지 않고 `fundamental_cache_report.json`의 `quarterly.ytd_consistency`에 건수만 남깁니다.
- 공시 목록(`fundamental_disclosures.parquet`) 갱신(DATA-028): 기본 실행(`--skip-disclosures` 없이)은 시장 전체
  정기공시를 날짜 구간으로 받아, 이번 실행 대상 회사의 것만 합칩니다.
  - 시작일은 대상 회사별 마지막 공시일 가운데 가장 이른 날에서 `--disclosure-overlap-days`(기본 120)를 뺀 날입니다.
    일부 회사만 갱신한 실행(`--codes` 등)이 다른 회사의 빈 구간을 건너뛰게 하지 않으려는 규칙입니다.
  - 가장 최근 공시보다 400일 넘게 공시가 없는 회사는 상장폐지 등으로 보고 시작일 계산에서 뺍니다.
    목록을 400일 넘게 갱신하지 않으면 그 구간은 이 규칙으로 되찾지 못합니다.
  - 원천별로 실제로 받은 시각은 보고서 `fundamental_download_report.json`의 `source_refreshed_at`에 남습니다
    (`disclosures`, `summary`, `xbrl_versions`, `stock_issuance`, `stock_dividends`, `quarterly`). 각 파일을 저장하는 즉시 기록하므로
    실행이 중간에 실패해도 파일과 맞습니다. 받지 않고 저장 파일로 통계만 다시 쓴 실행은 시각을 바꾸지 않고,
    `xbrl_versions`는 목록의 모든 대상 공시를 받았을 때만 기록합니다.
  - 국내 주식 라이브 프로필의 `data.fundamental_update.raw_update_interval_days`(기본 7)는 `disclosures` 시각으로
    갱신 주기를 판단합니다. 분기·배당·XBRL만 받는 실행이 보고서를 고쳐도 주기가 늦춰지지 않습니다.
    이 값이 없는 보고서는 바로 갱신 대상입니다.
- 원천 시각 검사(캐시 빌드, DATA-028): 요약재무·주식 수(`--include-stock-issuance`)·배당(`--include-dividends`)은
  받는 시점의 최신 공시 값만 주고, 어느 공시가 최신인지는 공시 목록이 정합니다. 빌드는 다음이면 멈춥니다.
  - 요약재무가 목록보다 1일 넘게 새로움: 목록이 모르는 나중 정정 값이 원공시일부터 쓰입니다(미래 정보).
  - 사용하는 원천(요약재무, 주식 수, 배당, `--use-xbrl-versions`의 XBRL, `--include-quarterly`의 분기 값)이 목록보다 1일 넘게 오래됨: 목록이 아는
    정정 공시에 값이 없어 그 구간이 비거나 건너뛰어집니다.
  - 주식 수·배당·XBRL·분기 값을 목록보다 나중에 받는 것은 값이 빌 수 있을 뿐이라 허용합니다(예: `--dividends-only`).
  - 원천 갱신을 같은 `--include-*` 옵션으로 한 번에 실행하면 맞춰집니다. `--allow-source-time-mismatch`는
    검사를 경고로만 바꿉니다. 검사 결과는 `fundamental_cache_report.json`의 `source_times`에 남습니다.
- `fundamental_pretax_income`은 법인세차감전순이익입니다(요약재무 `iclsPalClcAmt`, XBRL
  `ProfitLossBeforeTax`). 이전 이름 `fundamental_comprehensive_income`은 의미와 달라 바꿨습니다.
- 요약재무가 누락을 0으로 주는 경우가 있어 영업이익·순이익·세전이익·자산·부채·자본·자본금의
  정확한 0은 결측으로 봅니다. 매출 0은 실제 값일 수 있어 그대로 둡니다.
- 최신 사업연도 값이 결측이면 결측으로 남고 이전 사업연도 값을 이어 쓰지 않습니다.
- 외화 보고(DATA-029): 요약재무 통화 코드(`curCd`)가 원화가 아닌 사업연도는 금액(매출·영업이익·순이익·세전이익·자산·부채·
  자본·자본금)과 기초자본이 결측입니다. 같은 통화끼리 나눈 비율(ROE·ROA·이익률·부채비율)은 그대로 씁니다. 외화 연도 다음
  해의 기초자본도 결측입니다. 통화 코드가 비면 원화로 봅니다. 건수는 `fundamental_cache_report.json`의 `non_krw_amount_rows`에 남습니다.
  `--fix-unit-scale`은 통화가 다른 직전 연도를 비교 대상으로 쓰지 않습니다(환율이 1,000 근처면 단위 오류처럼 보이기 때문).
- 이미 공개된 사업연도보다 오래된 사업연도의 정정공시는 최신 값을 덮어쓰지 않습니다.
  사업연도 기준 배당·유통주식 변화 프레임도 같습니다.
- 금융업(은행·보험·증권·금융지주)은 요약재무 원천에 행이 없어 연간 재무값이 없습니다.
- 1년이 아닌 사업연도(DATA-024·025): 공시 목록의 사업보고서 결산월로 판정하며, 그 행보다 먼저
  끝난 결산기만 봅니다.
  - 같은 해에 먼저 끝난 결산기가 있는 행(6·3개월 결산 리츠, 결산월 변경 해)은 요약재무 값을
    쓰지 않습니다. 요약재무가 이런 해를 한 행으로 합치면서 자산·자본 같은 시점 값을 더해 둔 경우가
    있기 때문입니다(롯데리츠 2024 자본 22,076억 = 6월 말 10,381억 + 12월 말 11,695억).
    `--use-xbrl-versions`이면 마지막 공시 XBRL의 결산일 자산·부채·자본을 씁니다(갱신 스크립트가
    이 공시를 `final_multi_period_year`로 받음). 매출·이익은 1년치가 아니라 결측입니다.
  - 그 밖에 직전 결산기와 350일 미만 차이 나는 행(결산월 변경으로 생긴 짧은 사업연도)은
    매출·영업이익·순이익·세전이익과 이를 쓰는 비율(ROE·ROA·이익률)이 결측이고, 자산·부채·자본·
    자본금은 그대로 씁니다.
  - 결산월이 12월이 아닌 회사(3·6·9월 결산 등)는 결산 종료월로 공시와 연결되므로 해당하지 않습니다.
- 공시 단위 이벤트 표(빌드가 항상 씀): 출력 폴더의 `events/`에 `annual`(사업보고서 버전별), `quarterly`(`--include-quarterly`),
  `shares`(`--include-stock-issuance`), `dividends`(`--include-dividends`, 지급 1건당) parquet를 씁니다. 프레임을 만드는 같은
  이벤트를 float64 원값 그대로 저장하고(프레임 금액은 float32), 접수번호·접수일·`activation_date`를 함께 둡니다.
  `annual`·`quarterly`의 `used_in_cache`는 프레임이 쓰는 이벤트(옛 결산기의 늦은 정정과 같은 날 더 오래된 결산기는 거짓)입니다.
  해당 옵션 없이 빌드하면 그 표 파일은 지웁니다. 프레임과 백테스트는 이 폴더를 읽지 않습니다.
  `scripts/kr_stocks/export_kr_query_tables.py`가 이 표와 일별 프레임으로 조회용 표(`data/kr_stocks/query/`)를 만듭니다.
- `--include-financial-sector-flag`(빌드 옵션): `financial_sector_flag.parquet`(`custom:financial_sector_flag`,
  1 = 금융·리츠, 0 = 그 외, 결측 없음)를 씁니다. 날짜별 KRX 업종(소스 캐시의 `industry_id`, 그날까지의
  마지막 월별 스냅샷)이 은행·보험·증권이면 1, 기타금융(KOSDAQ은 금융)이면 일반 지주회사를 빼고 1입니다.
  일반 지주회사는 OpenDART 기업개황 업종코드가 지주회사(KSIC 64992)이면서 상호에 "금융지주"가 없는
  회사입니다(SK·CJ·LG 등). 업종코드로는 금융지주와 일반 지주를 가를 수 없고, 금융지주회사가 아닌
  회사는 상호에 그 문자를 쓸 수 없습니다(금융지주회사법 제5조의3). 리츠는 상호의 "부동산투자회사"
  (부동산투자회사법상 의무 명칭)로 모든 날짜에 1입니다. 업종코드는 현재 기업개황 값이라 시점 기준이
  아닙니다. 코스피 날의 기타금융은 업종코드가 금융(KSIC 64·65·66)일 때만 1입니다(KRX가 2017-07\~2019-05쯤
  코스피 사업 지주회사를 기타금융으로 분류해서, DATA-046). 업종코드가 빈 회사는 그대로 둡니다. 세 자리 `649`는
  창업투자회사도 있어 금융으로 두고, 사업보고서로 금융이 아님을 확인한 9곳(빌더의 `CHECKED_NON_FINANCIAL_649`)만
  모든 날짜에 뺍니다. 확인 안 된 코스피 `649` 회사는 진단의 `kospi_other_finance_649_unchecked`에 나옵니다.
  코스닥 날은 이 규칙을 쓰지 않습니다(현재 업종코드로 옛 날짜를 고치면 나중에 합병한 스팩 등이 미래 정보로 바뀜).
  회사 매핑 행이 없는 우선주는 보통주의 상호·업종코드를 씁니다. 소스 캐시에 `industry_id`·`industry_labels.json`·
  `market_code`가, 회사 매핑에 `induty_code`가 있어야 합니다.
- 회사 매핑(`fundamental_corp_map.parquet`)의 `induty_code`는 OpenDART 기업개황의 업종코드입니다.
  새 회사는 일반 갱신에서 함께 저장되고, 기존 행의 빈 값은
  `update_kr_stock_fundamentals.py --company-industry-only`로 채웁니다(다른 열은 바꾸지 않음).
- 재무 사실 표(`data/kr_stocks/raw/fundamental_facts/`, `scripts/kr_stocks/dart_bulk_financials.py`): 재무제표의 모든 항목을
  회사·결산일·보고서(`Q1`·`H1`·`Q3`·`FY`)·연결(`110`)/별도(`120`)·항목코드 단위의 긴 표로 둡니다. 원천은 둘입니다.
  - `facts_bulk_<연도>.parquet`: OpenDART 재무정보 일괄다운로드 zip(`data/kr_stocks/raw/dart_bulk/`, 재무상태표·손익계산서·
    포괄손익계산서·현금흐름표). zip 생성일 시점의 최신 공시 값이라 그 기간의 마지막 공시에 붙입니다. 마지막 공시가 zip 생성일보다
    늦으면 `bulk_stale`이 참입니다(zip이 정정 전 값일 수 있음). 자본변동표는 자본 구성요소별 가로 표라 읽지 않습니다.
  - `facts_xbrl_<연도>.parquet`: 저장된 XBRL(`fundamental_xbrl_instances/`)의 모든 숫자 항목. 원공시·중간 정정 등
    정정 전 버전이 여기서만 나옵니다. 연결·별도 구분 차원 하나만 있는 값만 읽습니다.
    `label`은 그 공시의 한국어 이름표(라벨 링크베이스)의 표준 이름, `sheet`는 표시 링크베이스에서 그 항목이 처음 나오는
    재무제표(`BS`·`IS`·`CIS`·`CF`·`CE` 순, DART 역할 코드 D2·D3·D4·D5·D6)입니다. 링크베이스가 없거나 그 안에 없는 항목
    은 빈 문자열입니다. 2022년 이전 공시 파일에는 회사 자체 코드의 이름만 있어 IFRS·DART 표준 코드는 대부분 비고
    (이름 34\~51%), 2024년 이후 새 형식 파일에는 표준 코드 이름도 있습니다(99.6\~100%).
  - `calc_xbrl_<연도>.parquet`: XBRL 공시의 계산 링크베이스(어느 항목들을 더하면 어느 항목이 되는지).
    열은 `stock_code`·`corp_code`·`report`·`period_end`·`rcept_no`·`rcept_dt`·`role`(DART 역할 코드, 예 `D431410`)·
    `parent`·`child`·`weight`(+1/−1)입니다.
  - 링크베이스 원본(`data/kr_stocks/raw/fundamental_xbrl_linkbases/<공시번호>.zip`): fnlttXbrl zip에서 한국어 라벨·계산·표시
    링크베이스만 골라 둔 것입니다(없으면 빈 zip). `update_kr_stock_fundamentals.py`가 XBRL을 새로 받을 때 함께 저장하고,
    이미 저장된 XBRL의 것은 `--xbrl-linkbases-only`로 받습니다(받지 않은 공시만, 요청 한도에서 멈추면 다음 실행이 이어 받음).
  - 열: `value`는 재무상태표 시점 값, 손익·현금흐름의 사업연도 누적 값(연간은 그 사업연도 전체, 12개월이 아닌 해도 그대로),
    `value_3m`은 분기보고서의 3개월 값입니다. 일괄파일은 손익·포괄손익만 3개월 값이 있고(금융업 분기 파일은 누적만 있어 결측),
    XBRL은 현금흐름도 3개월 값이 있으면 둡니다. 1분기는 한쪽이 비면 다른 쪽으로 채우고, 일괄파일에서 둘이 다르면 그대로 둡니다
    (건수는 보고서 `q1_disagree`). `value_prior`·`value_prior_3m`은 그 공시에 실린 비교 값입니다. 손익·현금흐름은
    전년 같은 기간 누적·3개월(일괄 `전기 1분기 누적`·`전기 1분기 3개월`·`전기3분기`, 사업보고서는 `전기`), 재무상태표는
    전기말 값입니다. 분기 현금흐름 파일에 전년 같은 기간 칸이 없으면(전년 전체 `전기`만 있으면) 결측입니다. XBRL은 가장 긴
    기간의 시작 전날 시점 값과, 1년 전 같은 달에 끝나는 가장 긴 기간·80\~100일 기간 값입니다. 비교 값만 있는 항목은 행이
    생기지 않습니다. 2010년 IFRS 코드 `ifrs_`는 `ifrs-full_`로 씁니다. XBRL 행의 `currency`는 값의 단위에서 읽습니다.
    공시 열은 `rcept_no`·`rcept_dt`·`version`(0 = 원공시)·`n_versions`입니다. 일괄 행은 `file_date`(zip 생성일)를 둡니다.
    `n_versions`와 마지막 여부는 현재 공시 목록 기준이라, 시점 기준으로 쓸 때는 `rcept_dt`로만 버전을 고릅니다.
  - 보고서 구분: 사업보고서 `FY`, 반기보고서 `H1`(6개월 결산 리츠의 3개월짜리 반기도 `H1`), 분기보고서는 누적 기간이
    260일 이상이면 `Q3`, 아니면 `Q1`입니다.
  - XBRL에는 연결·별도 구분만 붙은 주석·자본변동표 합계 항목도 들어 있어 두 원천의 항목 구성이 완전히 같지 않습니다.
    같은 회사도 버전에 따라 표준 코드와 자체 코드를 바꿔 쓰는 경우가 있습니다(2022\~2025년 순이익·자본 76건).
  - 같은 회사·기간·항목이 손익계산서와 포괄손익계산서에 함께 있으면 손익계산서 값을 둡니다.
  - 일괄파일도 회사가 단위를 잘못 적은 값(DATA-027, 1,000배·100만 배)이 그대로 있습니다. 사실 표는 보정하지 않습니다.
  - 항목별 대체 코드나 항목명 매칭은 하지 않습니다. 회사가 자체 코드(`entity…`)로 적은 항목은 그 코드로만 남습니다.
  - 일괄 zip 다운로드 주소(`/cmm/downloadFnlttZip.do?fl_nm=<파일명>`)는 브라우저 형식이 아닌 요청에 오류 페이지를 줍니다.
    2026-12-11에 176개(2015\~2026년)를 브라우저 형식 요청으로 5초 간격으로 받았습니다. 자동 갱신은 아직 없습니다.
  - 재실행: `py -X utf8 scripts/kr_stocks/dart_bulk_financials.py [--years 2024,2025] [--sources bulk,xbrl]`.
    연도·원천별 행 수와 공시 미연결·`bulk_stale` 행 수는 `facts_report.json`에 남습니다.
  - 일별 캐시 연결: `build_kr_stock_fundamental_cache.py --fact-items 이름=항목코드,...`
    (`--facts-dir` 기본값 `<raw-dir>/fundamental_facts`). 항목마다 `fundamental_fact_<이름>.parquet`이 생기고
    전략에서는 `custom:fundamental_fact_<이름>`으로 읽습니다. 이름은 소문자·숫자·밑줄이고 `q_`·`ttm_`으로 시작할 수 없습니다.
    기본값은 빈 목록이고, 이때
    기존 출력은 바뀌지 않습니다(2026-12-12 운영 캐시와 53개 파일 동일 확인). 목록에서 뺀 항목의 이전 파일은 지웁니다.
    - 값은 기존 연간 재무와 같은 사업보고서 공시 버전(원공시·정정)에 붙고 같은 시점부터 보입니다. 정정 전 버전 값은
      `--use-xbrl-versions`가 있어야 나옵니다. 연간 공시 표(`events/annual.parquet`)에도 같은 열이 붙습니다.
    - 공시 하나의 값은 한 원천에서만 가져옵니다. 같은 공시번호·연결/별도의 일괄 행(`bulk_stale` 제외)이 있으면 일괄,
      없으면 같은 공시번호의 XBRL입니다.
    - 단위 오류(DATA-027): 같은 공시의 자산·부채·자본·매출·순이익을 캐시의 보정된 값과 비교해 1,000배·100만 배이면
      그 공시의 모든 항목을 같은 배율로 나눕니다. 외화 보고 공시(DATA-029)는 모든 항목이 결측입니다.
    - 손익·현금흐름 항목(일괄파일의 재무상태표에 한 번도 나오지 않는 코드, 일괄파일에 없는 코드 포함)은 12개월이 아닌
      사업연도(DATA-024, DATA-025)에서 결측입니다.
      재무상태표 항목은 남습니다.
    - 지배주주 순이익(`ifrs-full_ProfitLossAttributableToOwnersOfParent`)은 표준 코드 값을 쓰고, 없을 때 순서대로:
      1. 손익·포괄손익계산서에서 이름이 지배주주 몫인 행("지배"를 포함하고 "비지배"는 없으며
         소유주·소유지분·지분·귀속·주주 중 하나를 포함, 표준 포괄이익 코드 제외)과 이름이 "비지배"인 행의 합이
         순이익과 1원 이내로 같은 지배주주 값이 하나뿐이면 그 값을 씁니다. 그 공시가 값을 가져온 원천의 행만 씁니다
         (일괄파일 이름, 또는 XBRL 링크베이스의 이름·시트).
      2. 그 공시의 계산 링크베이스가 손익·포괄손익계산서 역할에서 순이익을 이루는 항목 중 두 항목이 있고, 그중 하나만
         비지배(이름 "비지배" 또는 `NoncontrollingInterests` 코드)이며 둘의 합이 순이익과 1원 이내이면 다른 하나를
         씁니다(이름에 "지배"가 없어도 됨). 값은 그 공시의 원천 행에서 읽습니다.
      3. XBRL에서 값을 가져온 공시: 같은 회사·같은 재무제표 구분의 앞선 공시(접수일이 하루 이상 빠른 것)에서
         1번 검산을 통과한 지배·비지배 코드 쌍을 이 공시의 XBRL에서 찾아, 다시 합이 순이익과 1원 이내로 같은
         지배주주 값이 하나뿐이면 그 값을 씁니다. 접수일은 접수번호의 날짜와 `rcept_dt` 중 앞선 공시는 늦은 쪽,
         이 공시는 이른 쪽으로 비교합니다.
      4. 비지배지분이 없으면(별도 재무제표, 또는 비지배 순이익·비지배지분 표준 항목이 없거나 0이고 0이 아닌 "비지배" 행도
         없음) 순이익(`ifrs-full_ProfitLoss`)과 같게 둡니다.
    - 지배주주 자본(`ifrs-full_EquityAttributableToOwnersOfParent`)은 표준 코드 값을 쓰고, 없을 때 순서대로:
      1. 재무상태표에서 이름이 지배주주 몫인 행(위 1번과 같은 이름 조건)과 이름이 "비지배"이거나 `NoncontrollingInterests`
         코드인 행의 합이 자본총계(`ifrs-full_Equity`)와 1원 이내로 같은 지배주주 값이 하나뿐이면 그 값을 씁니다.
         그 공시가 값을 가져온 원천의 행만 씁니다.
      2. 비지배지분의 흔적이 없으면 자본총계와 같게 둡니다. 별도 재무제표는 항상 해당합니다. 연결은 다음을 모두 만족할 때입니다:
         비지배지분 표준 항목이 없거나 0, 재무상태표에 0이 아닌 "비지배" 행이 없음, 재무상태표의 지배주주 몫 이름 행이 없거나
         자본총계와 1원 이내, 비지배 순이익·비지배 포괄이익 표준 항목이 없거나 0, 지배주주 순이익 표준 항목이 없거나 순이익과
         1원 이내(손익 항목은 12개월이 아닌 사업연도 결측 처리 전 값으로 봅니다).
      자본총계 − 비지배지분 같은 차감 규칙은 쓰지 않습니다.
      다른 항목에는 대체 규칙이 없고 0은 0입니다.
    - 출처·단위 보정·외화·결측 건수는 `fundamental_cache_report.json`의 `fact_items`에 남습니다.
    - 분기(`--include-quarterly`와 함께): 분기 재무와 같은 공시 사건(1분기·반기·3분기·사업보고서)에 같은 규칙(원천 선택·단위
      보정·외화·지배주주 순이익·자본 규칙)으로 값을 붙여 `fundamental_fact_q_<이름>`(최근 분기 3개월, 재무상태표 항목은 분기말 값)과
      `fundamental_fact_ttm_<이름>`(손익·현금흐름 항목만)을 만듭니다. 분기 공시 표(`events/quarterly.parquet`)에도 붙습니다.
      - 3개월: 그 공시의 3개월 값, 없으면 누적 − 직전 분기 공시의 누적(1분기는 누적 그대로). 4분기 = 사업보고서 누적 − 3분기 누적.
      - TTM: 누적 + 직전 사업연도 − 그 공시의 전년 같은 기간 누적(`value_prior`). 사업보고서는 그 해 값입니다.
      - 앞선 공시 값은 이 공시가 보이는 날에 이미 보이던 같은 재무제표 구분·같은 통화의 공시에서만 가져옵니다. 12개월이
        아닌 사업연도의 4분기와 TTM은 결측입니다. 분기별 건수는 보고서 `quarterly.fact_items.quarterly`에 남습니다.
    - 예: `--fact-items owners_net_income=ifrs-full_ProfitLossAttributableToOwnersOfParent,inventories=ifrs-full_Inventories`
- 재무 캐시(보통주 플래그 포함)는 빌드 시점의 주가 달력으로 만들어집니다. 주가 캐시만 갱신한 뒤
  `custom:` 원천의 마지막 날짜가 같은 캐시의 `trade_price`보다 이르면 피처 계산이 오류로 멈춥니다
  (늘어난 기간이 조용히 결측이 되어 종목이 빠지는 것을 막기 위함). 이때
  `fundamental_cache_report.json`의 `build_args`와 같은 옵션으로 재무 캐시를 다시 빌드합니다.

## 주요 transform

| transform | 핵심 params | 의미 |
|---|---|---|
| `simple_return` | `window`, `missing_policy` | `price / price.shift(window) - 1`. `skip`(기본)는 유효 관측 기준, `preserve`는 원본 행 기준으로 결측 보존 |
| `momentum` | `window` | 가격 모멘텀 계열 |
| `delta` | `periods` | 현재 값에서 `periods`행 전 값을 뺀 차이. 기본 1 |
| `rolling_mean` | `window` | rolling 평균 |
| `ewma` | `window` | EMA. 첫 window개 유효값의 SMA로 시작하고 이후 alpha=2/(window+1)로 갱신 |
| `wma` | `window` | 최근 값일수록 큰 가중치(1, 2, …, window)를 주는 이동평균 |
| `vwma` | `window`, `reference` | 거래량가중이평. reference는 거래량 원본 컬럼 또는 거래량 피처 이름 |
| `rolling_sum` | `window` | rolling 합 |
| `rolling_std` | `window` | rolling 표준편차 |
| `rolling_max` | `window` | 최근 `window`개 값의 최댓값(현재 값 포함) |
| `rolling_zscore` | `window` | (현재 값 − 최근 `window`개 평균) / 표준편차. 표준편차가 0이면 결측 |
| `expanding_std` | `min_periods` | 처음부터 현재까지 모든 값의 표준편차. 값이 `min_periods`개 모이기 전은 결측 |
| `expanding_percentile` | `min_periods` | 처음부터 현재까지의 값 가운데 현재 값의 분위(0\~1, 클수록 높은 값). 값이 `min_periods`개 모이기 전은 결측 |
| `true_range` | `low`, `close` | 고가 source에 적용한다. 고가−저가, 고가와 직전 종가의 차이, 저가와 직전 종가의 차이 가운데 가장 큰 값. 기본 `low_price`, `trade_price` |
| `rolling_percentile` | `window` | 현재 값의 rolling 분위 |
| `downside_vol` | `window`, `annualize` | 하락 수익률만 이용한 변동성 |
| `rolling_drawdown_min` | `window` | rolling 기간 내 최대 낙폭 계열 |
| `efficiency_ratio` | `window` | 추세 효율성 지표 |
| `cross_rank` | `descending` | 같은 날짜의 종목 간 랭크 |
| `cross_percentile` | `descending` | 같은 날짜의 종목 간 percentile |
| `group_demean` | `group_feature`, `min_group_size` | 같은 날짜·그룹의 평균을 각 종목 값에서 차감 |
| `group_rank` | `group_feature`, `descending`, `min_group_size` | 같은 날짜·그룹 안에서 종목별 랭크 계산 |
| `group_percentile` | `group_feature`, `descending`, `min_group_size` | 같은 날짜·그룹 안에서 최상위 0, 최하위 1의 percentile 계산 |
| `calendar_hold` | `freq`, `hold_periods`, `signal_timing`, `anchor`, `broadcast_sparse` | 기간 마지막 값을 N개 기간 동안 유지 |
| `calendar_start_value` | `freq` | UTC 달력 기간의 정확한 시작 시각 값을 그 기간에 유지. 기본 `D`, 주간 `W`/`W-SUN`은 월요일 00시 시작 |
| `calendar_mean` | `freq`, `signal_timing` | 기간 평균을 일별 frame에 매핑 |
| `calendar_rolling_robust_mean` | `freq`, `periods`, `skip_periods`, `signal_timing`, `mode`, `trim_count` | 기간별 마지막 값의 절사평균 또는 윈저평균 |
| `calendar_rolling_median` | `freq`, `periods`, `aggregation`, `min_count`, `signal_timing` | UTC 달력 기간별 집계값의 연속 기간 중앙값. 완료된 기간만 다음 기간에 적용 |
| `calendar_rolling_sum` | `freq`, `periods`, `skip_periods`, `signal_timing` | 기간별 마지막 값을 rolling 합산 |
| `period_simple_return` | `freq`, `periods`, `signal_timing` | 월/주/분기 단위 수익률 |
| `corr_greedy_filter` | `threshold`, `corr_window`, `liquidity_window`, `freq` | 상관이 높은 후보를 유동성 기준으로 제거 |
| `residualize_reference` | `reference`, `beta_window` | 기준 자산 베타를 제거한 잔차 |
| `subtract_reference` | `reference` | 기준 피처를 차감 |
| `ratio_to_reference` | `reference` | 기준 피처 대비 비율 |
| `multiply_reference` | `reference` | 같은 날짜·종목의 기준 피처와 곱함. 한쪽이 결측이면 결측 유지. 거래대금 근사 등 범용 곱셈 |
| `mask_by_feature` | `feature` | 다른 피처가 켜진 곳만 남김 |
| `select_by_state` | `state_<값>_feature`, `default_feature` | 상태값에 따라 사용할 피처를 선택 |
| `clip` | `lower`, `upper` | 값 상하한 제한 |
| `abs` | 없음 | 절댓값 |
| `log` | `mode` | 자연로그. 기본 `log`는 0 이하를, `log1p`(1을 더한 뒤 로그)는 음수를 결측으로 둠 |
| `elementwise_min`, `elementwise_max` | `reference` | 같은 날짜·종목에서 기준 피처와 비교해 작은 값 또는 큰 값. 한쪽이 결측이면 결측 |
| `gaussian_signed` | 없음 | `x × exp(−x²/2)`. 부호는 유지하고 0에서 멀리 떨어진 극단값의 영향을 줄임 |
| `linear_ramp_weight` | `start`, `end`, `min_weight`, `max_weight` | 값이 `start`에서 `end`로 커질 때 비중 배수를 `min_weight`에서 `max_weight`(기본 1)까지 직선으로 올림. 범위 밖은 양 끝 값 |
| `stepped_cap_weight` | `start`, `end`, `min_weight`, `steps` | 값이 `start` 이하이면 1, 커질수록 `steps`단계로 낮춰 `end` 이상이면 `min_weight` |
| `hump_step_weight` | `entry`, `peak`, `exit`, `min_weight`, `end_weight`, `steps` | 값이 `entry` 이하이면 0, `entry`를 넘으면 `min_weight`에서 단계로 올려 `peak`에서 1, 이후 단계로 낮춰 `exit` 이상이면 `end_weight` |
| `hmm_filtered_state` | `momentum_short_bars`, `momentum_long_bars`, `vol_bars`, `states`, `warmup_bars`, `refit_every_bars`, `random_state`, `n_iter` | 가격의 수익률·모멘텀 2종·변동성으로 은닉 마르코프 모형을 학습해 가장 확률이 높은 상태 번호를 냄 |
| `hmm_filtered_prob` | `target_state`와 위 params | 같은 모형에서 `target_state` 상태일 확률 |
| `target_vol_weight` | `target_annual_vol`, `periods_per_year`, `min_weight`, `max_weight` | 실현변동성을 목표 연환산 변동성에 맞추는 종목별 비중 배수 |
| `quantize_weight` | `step_size`, `rounding`, `min_weight`, `max_weight` | 연속형 비중 배수를 일정한 단계로 변환 |
| `rolling_beta` | `reference`, `window` | 기준 피처 대비 과거 `window`행의 롤링 베타. 완전한 유효 관측 구간 필요 |
| `shift` | `periods` | 종목마다 값이 있는 관측 기준 lag(결측 행은 세지 않고, 결과도 값이 있는 행에만 생김). 달력 행 기준으로 밀려면 universe 필터의 `lag`를 쓴다(DATA-054) |
| `age_days` | 없음 | 종목별 입력의 첫 유효값 시각부터 현재 행까지의 경과일(소수). 입력이 결측인 칸은 NaN |

`age_days`는 상장 후 경과일 용도로 가격 source(`trade_price`)에 바로 적용한다. rolling 계열
단계 뒤에 붙이면 기준점이 창 길이만큼 늦어진다. 기준점은 거래소 상장일이 아니라 캐시의 첫
사용 가능 가격이다. 따라서 캐시 시작 이전에 상장한 종목은 캐시 시작일이 0일이고,
`research_start_time_utc`가 있는 재개 계약은 재개 시점, 데이터 사용 시작이 늦춰진 종목은
그 시작 시점이 0일이다. 라이브처럼 `tail_rows`로 최근 이력만 읽으면 읽은 구간 시작에서
잘리므로, "N일 이내" 판정에는 N일보다 긴 이력이 필요하다. 신규 상장 마스크 예:

```json
[
  {"source": "trade_price", "steps": [{"kind": "age_days", "params": {}}], "column_name": "listing_age_days"},
  {"compare": {"left_feature": "listing_age_days", "operator": "le", "right_value": 30.0}, "column_name": "new30"}
]
```

`new30`은 상장 전 NaN, 이후 0/1이며 `mask_by_feature`의 `feature`로 쓸 수 있다.
"N일 이상"만 필요하면 유니버스 `min_age_days`도 같은 방식으로 경과일을 계산한다.

`hmm_filtered_state`와 `hmm_filtered_prob`는 `warmup_bars`(기본 `momentum_long_bars`의 2배)만큼
쌓인 뒤부터 값을 내고, `refit_every_bars`(기본 `momentum_long_bars`)행마다 그 전까지의 자료만으로
다시 학습한다. 기본 `states`는 3이다. 상태 번호에는 상승·하락 같은 뜻이 정해져 있지 않고, 다시 학습할
때마다 같은 번호가 다른 상태를 가리킬 수 있다.

`calendar_start_value`는 기간 시작 시각의 원래 행만 읽는다. 예를 들어 `opening_price`에
`{"kind":"calendar_start_value","params":{"freq":"W-SUN"}}`를 적용하면 UTC 월요일
00시 시가를 그 주 내내 유지한다. `M`은 매월 1일 00시다. timezone이 있는 입력은 UTC로
판정하고 원래 출력 인덱스는 보존하며, timezone이 없으면 UTC로 취급한다. 시작 행이 없거나
그 종목의 시작값이 결측/무한대면 기간 전체를 결측으로 두며 나중 첫 유효값으로 채우지 않는다.
따라서 이력 첫 주가 중간부터 시작하거나 주중 상장된 종목은 다음 정상 기간부터 기준값이 생긴다.
기간 시작값 자체는 그 시각부터만 사용한다. 시가에 알 수 있는 기준 가격에는 `opening_price`를
사용하고, 종가 조건의 다음 시가 실행 지연은 기존 `signal_lag` 등에서 별도로 지정한다.

주의:

- `vwma`는 현재 봉까지의 연속된 window개 행에 대해 `Σ(가격×거래량) / Σ거래량`을 계산한다.
  거래량은 음수일 수 없으며, 가격·거래량이 결측/비유한 값인 행이 창에 포함되거나 거래량 합이
  0이면 NaN이다. 빠진 행을 제거해 이전 관측값으로 창을 늘리거나 0으로 채우지 않는다.
  `reference` 의존성은 피처 그래프가 자동으로 읽고 정렬한다. 예: 가격 source에
  `{"kind":"vwma","params":{"window":20,"reference":"candle_acc_trade_volume"}}`를 적용한다.
- `calendar_mean(freq="M", signal_timing="next_period")`은 월평균을 다음 달 날짜들에 매핑한다. 그래서 결과적으로 한 달 고정처럼 보인다.
- `calendar_rolling_robust_mean`은 `periods - skip_periods`개의 값을 집계한다. `mode="trimmed"`는 양쪽에서 `trim_count`개씩 제외하고, `mode="winsorized"`는 양쪽 극단값을 각각 경계값으로 대체한다.
- `calendar_rolling_median`은 `freq="D"`, `aggregation="last"`, `min_count=1`,
  `signal_timing="next_period"`가 기본이며 `periods`는 양의 정수로 지정한다. `aggregation`은
  `last`, `sum`, `mean`이다. `min_count`개 이상의 유한 관측이 있는 기간만 인정한다.
  빠진 달력 기간은 결측으로 남기고, 연속 `periods`개 집계가 모두 유효해야 중앙값을 낸다.
  중앙 두 값이 있는 짝수 길이는 두 값의 평균을 쓴다. 순서가 뒤집히거나 중복/결측인 시각은 거부한다.
  timezone-aware 입력은 UTC로 집계하고 출력 인덱스의 원래 timezone은 보존한다.
  `same_period`는 미래 정보를 사용할 수 있어 지원하지 않는다. 현재 기간의 원시 관측이
  없어도 이미 알려진 이전 기간 통계는 유지하며, 거래 가능 여부는 기존 캐시 자격 마스크가 담당한다.
  1시간봉 거래대금에 `freq="D", periods=30, aggregation="sum", min_count=24`를 적용하면
  완전한 UTC 일별 거래대금 30개의 중앙값을 다음 날 00:00부터 사용할 수 있다.
  이 피처로 선별할 때 `signal_lag=0`으로 두면 추가 하루 지연이 생기지 않는다.
- `calendar_rolling_sum(freq="M", periods=9, skip_periods=1, signal_timing="next_period")`은 월별 값 9개 합에서 최근 1개월을 제외하고 다음 달에 적용한다.
- `calendar_hold(freq="M", hold_periods=2)`는 월별 마지막 값을 2개월 동안 유지한다. `anchor="calendar"`면 1-2월, 3-4월처럼 달력 기준으로 묶고, `anchor="first_valid"`면 첫 유효 기간부터 묶는다.
- `calendar_hold(..., broadcast_sparse=true)`는 기간 중 일부 날짜에만 값이 있는 피처의 마지막 유효값을 다음 보유 기간 전체에 매핑한다. 기본값은 `false`이며 기존처럼 원본 피처의 결측 마스크를 유지한다.
- `group_demean`, `group_rank`, `group_percentile`의 `group_feature`에는 먼저 정의한 피처 이름을 넣는다. 그룹 피처나 원본 값이 결측이면 결과도 결측이며, 유효 종목 수가 `min_group_size`보다 작은 그룹도 제외한다.
- `rebalance_frequency`는 주문/weight 출력 주기이고, 피처 점수 산출 주기가 아니다.
- `rebalance_frequency: "3d"`처럼 양의 정수와 `d`를 쓰면 N일마다 목표비중을 출력한다.
  UTC `1970-01-05 00:00`(월요일)를 고정 기준으로 N개의 달력 일을 묶는다. 시간대가 없는
  인덱스는 UTC로 해석하고, 시간대가 있으면 UTC로 환산하되 출력 인덱스는 보존한다.
  각 구간의 첫 관측 봉에서 출력하며 첫 입력 봉도 초기 배분 대상이다. 경계 봉이 없으면
  그 구간의 첫 관측 봉을 사용하고, 관측이 없는 구간은 건너뛴다. 시작일을 바꾸어도 이후
  구간의 경계는 이동하지 않지만, 새 입력의 첫 봉은 별도 초기 배분으로 출력될 수 있다.
  `7d`는 UTC/시간대 없는 입력에서 기존 월요일 시작 `weekly`와 같고 `1d`는 `daily`와 같다.
  기존 `daily`, `weekly`, `monthly`, `quarterly`, `semiannual`, `every_bar` 동작은 유지한다.
- `"Nd+K"`는 N일 구간의 시작을 K일 늦춘다(1 ≤ K < N). `7d+3`은 매주 목요일 00 UTC(또는 그
  구간의 첫 관측 봉), `14d+7`은 `14d`보다 한 주 늦은 2주 주기다. 위상은 `Nd`처럼 전역 UTC 달력에
  고정되어 워크포워드 구간 시작과 무관하다. `+0`은 받지 않으며 `Nd`를 그대로 쓴다(실행 이름 유지).
  `weekly` 등 달력 이름에는 오프셋을 붙일 수 없다. weight의 `rebalance_frequency`,
  `preselection.rebalance_frequency`, `position_exposure_cap.reset_frequency`에서 같은 의미이고
  `strategy_sleeves`에서는 sleeve마다 다른 오프셋을 줄 수 있다(예: 같은 전략을 `7d`와 `7d+3`
  두 sleeve로 나눔). 이때 공유 종목은 기존 sleeve 결합 근사를 따른다. 한 sleeve의 요청 시각에
  다른 sleeve 몫은 실제 보유 수량이 아니라 그 sleeve의 마지막 목표 비중으로 다시 맞춰지므로,
  같은 종목을 겹쳐 보유하는 요일 분산은 두 계좌를 따로 운용한 결과와 다를 수 있다.
  `partial_exit.reset_frequency`는 기존대로 `daily`, `weekly`, `monthly`만 지원한다.
  같은 주기 함수를 쓰는 `gross_exposure_update_frequency`와 `preselection.rebalance_frequency`에도
  사용할 수 있다. 체결 지연·`output_mode`와 거래 가능 마스크는 기존 규칙을 그대로 따른다.
- `target_average`(분할 리밸런싱): `{"periods": N, "frequency": "1d", "method": "mean"}`. `frequency`
  일정(위 `Nd`·`Nd+K`·`daily` 등과 같은 규칙, 기본 `1d`)마다 원래 방식으로 목표를 계산하고, 그 시점까지의
  최근 N개 목표를 평균해 그 일정 행에 낸다. 사이 행은 `NaN`(보유 유지)이다. 이후 데이터는 쓰지 않는다.
  - `method: "mean"`(기본)은 균등 평균이다. 데이터 시작 전 빈 기간은 첫 목표로 채운다(요일 sleeve가 첫 행에서
    모두 진입하는 것과 같음). `"ewm"`은 첫 목표에서 시작해 일정마다 새 목표 쪽으로 `1/N`씩 옮긴다.
  - 일정 행의 목표 칸이 `NaN`이면 그 종목의 직전 일정 목표를 쓴다. 거래 가능 마스크 밖 칸은 평균 뒤 기존처럼
    모든 행에서 0이다.
  - `rebalance_frequency`는 생략하거나 `frequency`와 같아야 한다(원래 리밸런싱 주기 대신 이 일정에서 목표를 만든다).
    `weighting`은 `long_short_equal`·`equal`·`fixed`·`rank_fixed`를 지원한다. `hedge`, `rebalance_frequency: "change_only"`,
    `gross_exposure_update_frequency`, `universe.holding`과 함께 쓰면 거부한다. 실행 이름에 `_tavg{method}{N}`이 붙는다.
  - 일정 행의 목표에는 순위 가중(`rank_fixed`)·`position_score_feature`·`gross_exposure_feature`·`defensive_sleeve`가
    평소처럼 들어간 뒤 평균된다(방어 자산 칸도 함께 평균).
  - `portfolio_vol_target`은 평균이 끝난 목표에 적용한다. 배수는 일정 행에서만 그 행의 평균 목표와 그 행 이전
    `window`개 수익률의 공분산으로 다시 계산하고, 사이 행은 `NaN`(보유 유지)이다. 매 행 배수를 다시 계산하는
    일반 `portfolio_vol_target`과 달리 일정 사이에는 배수 변화로 인한 주문이 생기지 않는다.
  - `output_mode: "change_only"`는 평균·변동성 목표를 적용한 뒤, 직전 일정과 목표가 같은 일정 행을 `NaN`으로 바꾼다
    (`change_only_scope` 규칙은 기존과 같다). 마지막 `NaN`이 아닌 행을 신호 변화로 보는 라이브 `signal-change-only`
    매매에서 같은 목표로 반복 재조정 주문이 나가지 않게 한다.
  - 같은 전략을 `7d`\~`7d+6` 일곱 sleeve(자본 각 1/7)로 나눈 결합과 `mean`, `periods` 7, `frequency` `1d` 한 개는
    요청이 있는 칸의 목표가 같다. 차이는 그날 리밸런싱하는 요일 sleeve가 아직 목표로 삼은 적 없는 종목을 sleeve 결합이
    `NaN`(보유 유지)으로 두는 반면, 평균은 매 일정마다 모든 종목에 평균 목표를 낸다는 점이다. `strategy_sleeves`의
    sleeve `weight_spec`에도 쓸 수 있다(예: 알트 sleeve에 `target_average`, BTC sleeve는 `change_only`).
    예: `{"weighting": "long_short_equal", ..., "target_average": {"periods": 7, "frequency": "1d"}}`

### 상태별 피처 선택

`select_by_state`는 시장 전체에 같은 상태값을 적용하면서 상태마다 다른 점수 산식을 사용할 때 쓴다.

```json
{
  "source": "regime_state",
  "steps": [
    {
      "kind": "select_by_state",
      "params": {
        "state_0_feature": "momentum_12m_skip1",
        "state_1_feature": "momentum_6m",
        "state_2_feature": "momentum_3m",
        "default_feature": "momentum_12m_skip1"
      }
    }
  ],
  "column_name": "active_momentum_score"
}
```

- 상태값은 숫자여야 하며 `state_<값>_feature`를 필요한 만큼 추가할 수 있다.
- 상태와 선택 대상 피처는 index와 market column을 맞춰 계산한다.
- 상태가 결측이면 결과도 결측이다.
- 매핑되지 않은 상태는 `default_feature`가 있으면 해당 피처를 사용하고, 없으면 결측이다.
- 상태 신호의 시점과 지연은 이 변환이 자동으로 바꾸지 않는다. 월말 정보는 `signal_timing="next_period"` 같은 기존 시점 규칙으로 먼저 확정해야 한다.

### 그룹 피처 예시

```json
[
  {
    "source": "custom:industry_id",
    "column_name": "industry_id"
  },
  {
    "source": "custom:fundamental_roe",
    "steps": [
      {
        "kind": "group_demean",
        "params": {
          "group_feature": "industry_id",
          "min_group_size": 3
        }
      }
    ],
    "column_name": "roe_industry_demeaned"
  },
  {
    "source": "market_cap",
    "steps": [
      {
        "kind": "group_rank",
        "params": {
          "group_feature": "industry_id",
          "descending": true,
          "min_group_size": 3
        }
      }
    ],
    "column_name": "rank_score_within_industry"
  },
  {
    "source": "custom:fundamental_roe",
    "steps": [
      {
        "kind": "group_percentile",
        "params": {
          "group_feature": "industry_id",
          "descending": true,
          "min_group_size": 3
        }
      }
    ],
    "column_name": "roe_percentile_within_industry"
  }
]
```
