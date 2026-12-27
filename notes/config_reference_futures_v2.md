# 선물 실행 엔진과 검증 연결

[설정 레퍼런스](config_reference_v2.md)의 한 부분이다. 자료를 받는 방법은 [바이낸스 선물 데이터 수집](binance_futures_data_collection_v2.md)에 있다.

`backtest_spec_template`는 그리드, PBO, SPA, 워크포워드가 함께 읽는다.
기존 `vectorbt_spec_template`도 동일하게 지원한다. 엔진을 생략한 기존 config는
계속 vectorbt를 사용한다. 피처·유니버스·비중 계산은 기존 v2 함수를 재사용하며,
PBO 조합, SPA bootstrap, WF 후보 선정 방식은 바뀌지 않는다.

선택 의존성은 `python -m pip install -r requirements-futures.txt`로 설치한다.
검증 대상은 Freqtrade `2026.9`이다. 이 어댑터는 해당 버전의 내부 백테스트
호출부를 사용하므로 다른 버전은 자동으로 허용하지 않는다. 기존 환경에서
선물 엔진을 사용하지 않으면 추가 설치가 필요 없다.

```json
"backtest_spec_template": {
  "engine": "freqtrade",
  "timeframe": "60m",
  "price_column": "opening_price",
  "init_cash": 1000,
  "fees": 0.0005,
  "slippage": 0,
  "periods_per_year": 8760,
  "benchmark_market": "BTC/USDT:USDT",
  "benchmark_mode": "single_market",
  "freqtrade": {
    "exchange": "binance",
    "margin_mode": "isolated",
    "leverage": 2,
    "funding_interval_hours": 8
  }
}
```

`freqtrade`에서 지원하는 키:

| 키 | 기본값과 의미 |
|---|---|
| `exchange` | `binance`. Freqtrade에서 지원하는 거래소 이름. 거래소별 지원 범위는 Freqtrade를 따른다. |
| `margin_mode` | `isolated`; `cross`도 선택 가능. 교차증거금 백테스트의 계좌 상호 영향은 Freqtrade의 제한을 따른다. |
| `leverage` | `2`. 거래소 증거금 배수인 양의 정수. 계좌 대비 실제 노출은 목표비중으로 정한다. |
| `pair_map` | `{}`. 캐시 종목명을 Freqtrade 쌍으로 매핑. 예: `{"BTCUSDT":"BTC/USDT:USDT"}`. 원천 데이터 자체는 해당 선물의 데이터여야 한다. |
| `funding_interval_hours` | `8`. UTC 자정 기준 예상 정산 간격. 하루를 나누는 양수이며 실제 시장의 정산 일정에 맞춰야 한다. |
| `funding_schedule` | 없음. 기간별 `{"start": "UTC 시각", "interval_hours": 간격}` 배열. 있으면 고정 `funding_interval_hours` 대신 이 일정을 검증한다. |
| `rebalance_tolerance` | `0.01` USDT. 이 금액 이하의 수량 차이는 재조정하지 않는다. 거래소 수량 정밀도도 적용한다. |
| `liquidation_buffer` | `0`. Freqtrade가 청산가에 적용하는 완충 비율. |
| `metadata_dir` | `data/research/freqtrade_metadata_v2`. 공개 계약 정보·증거금 구간 캐시 위치. API 키를 받지 않는다. |

`cross`의 지갑잔액은 Freqtrade 실현손익에 열린 거래의 정산된 펀딩과 남은 포지션의
진입수수료를 반영한다. 부분청산 손익에 이미 포함된 비용은 다시 차감하지 않는다.
미실현손익은 지갑잔액에 넣지 않는다. 목표 주문 수량에는 별도로 계산한 마크 평가자산을 사용한다.
정산 후와 체결·부분청산이 완료된 후 지갑을 갱신하고 Freqtrade의 기존 청산 함수를
다시 호출한다. 매 봉의 지갑잔액 + 미실현손익을 기존 평가 장부와 대사하며 불일치는 오류다.
`futures_account.csv` 또는 `.parquet`의 `wallet_balance`는 이 보정된 cross 지갑잔액이다.
이 보정은 내부 클래스 상속을 사용하는 버전 고정 연동이며 공식 전략 콜백만의 구현은 아니다.
설치된 Freqtrade 파일은 수정하지 않는다. 격리증거금의 담보 배분과 여러 교차 포지션 간
가격·증거금 상호 영향은 기존 Freqtrade 모델의 범위와 제한을 유지한다.

피처에서 숏 신호를 만들 때도 기존 `custom:` 원천, `select_by_state`,
`position_score_feature` 등의 범용 기능을 사용할 수 있다. 어댑터 입력은
완성된 부호 있는 목표비중이다. `+1.1`은 계좌 자산 대비 롱 110%, `-0.5`는
숏 50%이고, `leverage=2`는 그 포지션의 증거금 배수다. 전략 지표에 펀딩을
사용하려면 기존 피처의 `source="custom:funding_rate"`처럼 지정할 수 있다.

`source_cache_dir`에는 같은 종목 column과 UTC timestamp index를 가진
다음 wide parquet가 필요하다. 기존 `scripts/build_price_only_source_cache.py`의
`--output-column-name`으로 각 원천 CSV를 변환할 수 있다. 바이낸스 USDT
무기한 선물 분봉·1시간봉은 아래 수집기로 wide cache를 직접 만들 수 있다.

- `opening_price`, `high_price`, `low_price`, `trade_price`: 선물 OHLC.
- `candle_acc_trade_volume`: 거래량.
- `mark_price`: 각 bar 시작 시점의 마크가격. 종가 마크를 같은 시각의 시가처럼 넣지 않는다.
- `funding_rate`: 실제 정산 시각의 비율. 그 외 시각은 NaN 또는 행 생략.

## Numba 선물 엔진: `engine="numba_futures"`

기존 피처·유니버스·비중 입력을 그대로 사용하는 선택형 연구 엔진이다.
`backtest_spec_template.engine`을 `numba_futures`로 지정하고 같은 객체 아래에
`numba_futures` 설정을 넣는다. 단일 CLI는 `--engine numba_futures
--numba-futures-spec-json <설정 JSON>`을 사용한다. 기존 엔진의 기본값은 바뀌지 않는다.
설치는 공통 `requirements.txt`의 `numba==0.68.0`을 사용하며 Freqtrade 설치나
거래소 API 연결은 필요하지 않다. 최초 실행에는 Numba 컴파일 시간이 추가된다.

지원 범위는 USDT 선형 무기한·시장가·종목별 단일 순포지션이며 증거금은 격리(기본) 또는
계좌 전체 교차다. 격리에서는 여러 종목이 공통 USDT 현금을 공유하고 각 포지션의 담보는
분리한다. 교차는 아래 「교차증거금」 절을 따른다.
`NaN`은 수량 유지, `0`은 청산, 유한 양수·음수는 계좌 자산 대비 목표 명목노출이다.
`opening_price`, 공유 현금, `size_type=targetpercent`, `call_seq=auto`를 요구한다.
신호 지연은 기존 비중 계산에서 적용하며 엔진이 추가로 한 봉 밀지 않는다.

`portfolio_group` 벤치마크는 처음부터 대상 종목마다 동일한 초기 자금을 배정한다.
상장 전 배정분은 현금으로 유지하고 첫 유효 관측 가격에 매수한 뒤 보유한다.
기간 내 미상장 종목의 배정분도 현금으로 남는다. 상장 시 다른 종목의 자금을
재분배하지 않는다. 데이터 끝의 결측은 마지막 관측 가격으로 평가하며 별도
상장폐지 정산을 재현하지 않는다. 이 정책은 공통 선물 결과 객체에 적용되고
`single_market` 벤치마크 계산은 기존과 같다.

| `numba_futures` 항목 | 기본값·의미 |
|---|---|
| `margin_mode` | `isolated`. `cross`는 모든 대상 종목을 하나의 교차 지갑으로 운용하며 `liquidation_model=mark_open`만 허용. 종목별 혼합 모드는 미지원. 아래 「교차증거금」 참조. |
| `leverage` | `2`. 증거금 배수인 양의 정수, 또는 모든 대상 종목을 명시한 객체. 목표 노출과 별개다. |
| `contracts` / `contract_specs_json` | 둘 중 하나 필수. 종목별 계약 규칙 객체 또는 그 JSON 경로. 파일은 `{"contracts": {...}}` 형태도 허용. |
| `liquidation_model` | **명시 필수**. `mark_open` 또는 `mark_ohlc`. 아래 데이터 제약 참조. |
| `negative_margin_policy` | `insurance_cover`. 전량 종료한 포지션의 음수 반환액을 0으로 정산하고 부족액을 별도 기록하는 연구 가정. 강제청산뿐 아니라 일반·반전·최종 전량 종료에도 적용. 부분 종료는 남은 자기 담보에서 손실을 차감한다. `error`는 전량 종료의 실제 부족액 발생 시 중단하는 선택형 진단 정책. |
| `funding_interval_hours` | `8`. UTC 정산 달력. 모든 종목에 공통 기본값이며 종목별 계약 설정으로 재정의 가능. |
| `funding_schedule` | 없음. 기존 기간별 정산 일정 형식. 종목별 계약 설정으로 재정의 가능. |
| `rebalance_tolerance` | `0.01` USDT. 같은 방향의 목표 차이만 이 금액 이하일 때 생략. 0 청산·반전에는 적용하지 않음. |
| `max_holding_hours` | 생략 또는 `null`이면 비활성. 양의 유한 숫자로 최대 보유시간을 지정. 실제 첫 진입 체결부터 계산하고, 만료 이상이 되는 첫 봉 시가에 전량 청산. 부분 조정으로 시계를 초기화하지 않음. 아래 재진입 규칙 참조. |
| `partial_exit` | 생략 또는 `null`이면 비활성. 기존 0/1 피처 조건으로 실제 보유 수량의 일부를 청산. 종목별·UTC 기간별 1회 시도하고, 다음 초기화까지 증가·반전·재진입을 차단. 추가 축소·전량 청산은 허용. 아래 설정 참조. |
| `max_records` | `1000000`. 체결·펀딩·거부·취소 이벤트 수 상한. 넘으면 명시적 오류로 중단하며 기록을 버리지 않음. |
| `auto_add_margin` | `false`만 허용. |
| `save_events` | `true`. 이벤트 상세 저장. `false`여도 내부 회계 검산과 거래 집계는 수행. |
| `data_policy_preset` | `strict`. `research`는 아래 7개 데이터·종료 정책의 연구용 값을 묶어서 적용. 명시한 개별 항목이 묶음보다 우선. |
| `unverified_lifecycle_policy` | `error`. `observed_prices`는 계약 기간 미확인 종목의 실제 거래·마크 관측 구간을 연구용으로 허용. 가격·펀딩 품질 검사는 유지. 아래 설명 참조. |
| `funding_missing_policy` | `error`. `previous_observation`은 확정된 정산 시각의 누락 요율을 직전 원래 실측 요율로 메모리에서 대체. 이전 실측값이 없으면 중단. |
| `funding_transition_policy` | `error`. `observed_only`는 명시적으로 기록된 주기 변경 불확실 구간에서 실제 정산 행만 반영. 없는 정산은 만들지 않음. |
| `conflicting_price_policy` | `error`. `exclude_market`은 실행 구간과 가격 충돌 경고가 겹치는 종목 전체를 제외하고 사유를 기록. |
| `funding_start_policy` | `error`. `first_observation`은 직전 실측이 없는 초기 펀딩 누락을 첫 원래 정산 관측 시점까지 사용 구간에서 제외. 피처/상태도 그 경계부터 계산. |
| `missing_price_policy` | `error`. `exclude_market`은 거래 시가·종가·마크의 내부 가격 공백이 실행 구간과 겹치는 종목 전체를 제외. 앞/뒤의 정상 미관측 경계는 제외 사유가 아님. |
| `delisting_policy` | `error`. `last_available_open`은 종료 시각이 확인된 종목을 종료 직전 마지막 완전한 봉의 거래 시가로 정산하는 연구 옵션. 필요한 마지막 가격이 없으면 중단. |
| `execution_price_source` | `opening_price`. 캐시의 다른 가격 파일 이름(예: `opening_price_m1`)을 주면 전략이 내는 주문(목표 비중 주문·`partial_exit`·`position_exposure_cap`·`max_holding_hours` 청산)의 체결 기준가만 그 값으로 바꾼다. 수량 계산·`rebalance_tolerance`는 봉 시가, 강제청산·상장폐지 종료·최종 정산은 봉 시가, 평가·펀딩·청산 판정은 마크를 그대로 쓴다. 슬리피지·호가 단위는 그 위에 적용. 종목이 거래되는 봉에 양의 값이 없으면 중단. 아래 「지연 체결 가격」 참조. |

지연 체결 가격: `scripts/research/build_delayed_open_prices_v2.py --cache <캐시> --minutes 1,5,15`가
바이낸스 공개 보관소 1분봉으로 `opening_price_m1/_m5/_m15.parquet`(각 봉 h의 h:N 분봉 시가)를 캐시
달력에 만든다. h:N 분봉이 없으면 h:00\~h:N 사이 마지막 1분봉 종가, 그것도 없으면 h:00 시가로 채우고
대체 칸 수를 `opening_price_delayed_report.json`에 남긴다. `--dataset markPriceKlines`는 같은 방식의
`mark_price_m<N>`을 만든다(엔진 옵션은 체결가만 바꾸므로 현재 쓰지 않음). 사용 예:
`"numba_futures": {..., "execution_price_source": "opening_price_m1"}`. 신호 시각과 수량 계산은 그대로라
1분 늦게 체결된 경우의 가격 차이만 반영한다.

시간청산은 기존 `numba_futures` 블록에 `"max_holding_hours": 24`처럼 추가한다. 별도 실행기나
피처가 필요 없으며, 같은 backtest 설정을 전달하는 단일 백테스트·grid·TPE·PBO·SPA·WF에서
적용한다. Freqtrade·현물 엔진이나 라이브에 자동으로 추가되는 기능은 아니다.

- 단위는 시간이다. 실행 봉 수로 올림하므로 1시간봉에 1.5를 지정하면 2시간 뒤 시가,
  5분봉에 0.1을 지정하면 10분 뒤 시가에 청산한다. 마지막 평가 시점이 먼저 오면 기존 최종
  정산을 적용한다. `0`, 음수, 문자열, Boolean, NaN/무한대는 허용하지 않는다.
- 주문 요청·거절이 아니라 **실제 첫 진입 체결**이 시작점이다. 추가 진입·부분 축소는 시계를
  유지하고, 전량 종료 후 신규 진입 또는 반전의 새 포지션은 새 시계를 시작한다.
- 기존 펀딩 정산·시가 강제청산·관측 이력/상폐 종료가 우선한다. 시간청산은 시가 주문 전
  공통 자산 스냅샷 이후, 일반 목표 주문보다 먼저 실행한다. 시간청산 반환 현금은 다른 종목의
  같은 시가 주문에 사용할 수 있지만 모든 목표 수량은 같은 청산 전 스냅샷으로 계산한다.
- 만료 시 기존 대기 주문을 취소한다. 청산 봉의 비중 증가·반전 요청으로 재진입하지 않는다.
  이후 해당 종목의 **명시적 목표 0을 한 번 관측하고, 다음 행 이후 새 비영 목표**가 와야 다시
  진입한다. 만료 봉의 0도 초기화로 인정하되 그 봉 재진입은 금지한다. NaN·같은 목표 재전송·
  반대 방향 비중만으로는 초기화되지 않는다. 다른 종목 변경 때문에 생긴 change_only 행도
  새로운 진입 사건으로 간주하지 않는다.
- 목표가 계속 비영인 전략은 시간청산 후 계속 현금으로 남을 수 있다. 시간청산이 상위 피처의
  보유 상태를 자동 변경하지는 않으며, 청산 후 대기시간만으로 반복 재진입을 허용하지 않는다.
- 체결은 기존 거래 시가·슬리피지·수수료·수량·격리담보 장부를 재사용한다. 주문/거래 종료
  사유는 `time_exit`, 차단된 비영 요청은 취소 이벤트 `time_exit_requires_flat_reset`로 남긴다.
  연속 차단은 한 번만 상세 기록하고 요청 취소 수에는 각각 반영한다.
- 사용 시 요약에 `Max Holding Hours`, `Max Holding Bars`, `Time Exits`, 메타데이터에
  `time_exit` 규칙을 기록한다. 종목별로 진입 봉 번호와 재진입 차단 여부만 추가 저장하며,
  전체 시간×종목 보유시간 행렬은 만들지 않는다. ATR 손절·익절이나 최대 4개 슬롯 관리는
  이 옵션에 포함되지 않는다.

실제 보유 포지션의 비중을 제한하려면 같은 `numba_futures` 블록에 선택 옵션을 넣는다.
이는 `weight_spec`의 목표비중 생성과 별개인 Numba 선물 엔진 전용 보유 중 위험 관리다.

```json
"position_exposure_cap": {
  "long": {"trigger": 0.20, "reduce_to": 0.15},
  "short": null,
  "reset_frequency": "weekly"
}
```

- 기본값은 미사용이다. 객체 생략·`null`·양쪽 방향 미설정/`null`은 검사·상태·주문을 추가하지
  않는다. `long`·`short`는 독립적으로 켜며 각 방향은 양의 유한 `trigger`,
  `0 <= reduce_to < trigger`가 필수다. 비율은 증거금 비율이 아닌
  `abs(실제 수량) × 현재 봉 마크 시가 / 공통 계좌 자산`이다. 1을 넘는 노출도 표현할 수 있다.
- 매 봉 펀딩·시가 강제청산·이력 종료 후의 기존 공통 자산 스냅샷을 사용한다. 시간청산·최종
  정산·기존 조건부 일부 청산이 우선하며, 명시적 목표 0은 비중 축소 대신 전량 청산한다.
  상한 검사는 일반 목표 주문 전에 실행하고, 같은 봉의 다른 종목 축소 비용으로 판단 기준을
  바꾸지 않는다. 현재/미래 봉의 고저가·종가는 사용하지 않는다.
- `trigger + 1e-12`를 넘으면 남길 수량을 `reduce_to × 공통 자산 / 마크 시가`로 계산하고
  수량 단위로 내림한다. 거래 시가·슬리피지·가격 단위·수수료·격리담보 처리는 기존 체결을
  재사용한다. 반환 담보와 실현손익에서 비용을 뺀 돈은 공통 현금으로 돌아간다. 현금이
  생겼다는 이유로 다른 종목의 새 목표를 생성하지 않으며, 기존 대기/신규 주문은 사용할 수 있다.
- 상한 초과 시 해당 종목의 이전 대기 주문을 취소하고 증액·직접 반전·같은 방향 재진입을
  초기화까지 막는다. 같은 방향의 추가 수량 축소와 목표 0은 허용한다. 전량 축소한 같은 봉의
  반대 방향 재진입도 금지한다. 이후 봉에서 새로 요청한 반대 방향은 그 방향 규칙을 따른다.
  `reset_frequency` 기본은 `weekly`이며 `daily`, `monthly`, 양의 정수 `Nd`, 위상 오프셋 `Nd+K`도 지원한다.
  UTC 기준 기존 리밸 캘린더를 재사용한다. 초기화가 새 주문을 만들지는 않는다.
- 최소 주문·수량 제한에 걸리면 사유와 거부 시도를 기록하고 다음 봉에도 초과하면 재시도한다.
  반복된 동일 거부는 상세 이벤트를 중복 저장하지 않는다. 전량 청산은 기존처럼 최소 주문
  제한을 면제한다. 수량 내림 때문에 잔여 수량이 0이면 전량 청산할 수 있다.
- 봉중 연속 감시나 비용 차감 후의 엄격한 상한 보장은 아니다. 신규 진입·증액 결과는 다음 봉에
  검사한다. 봉중 급등·갭·상태 변화로 상한을 넘을 수 있으며, 격리담보의 감소로 남은 포지션이
  청산될 가능성도 기존 장부·유지증거금 규칙으로 판정한다.
- 체결 이벤트는 `position_exposure_cap`, 차단 주문은
  `position_exposure_cap_requires_reset`이다. 켠 경우에만 요약에
  `Position Exposure Cap Exits`와 롱·숏 건수, 메타데이터에 판단·체결·초기화 정책을 저장한다.
  배치 후보 사이에는 읽기 전용 설정·초기화 배열만 공유하고 종목별 잠금 상태는 공유하지 않는다.

조건부 일부 청산은 기존 `numba_futures` 블록에 다음 객체를 추가한다. 조건은 기존
`feature_spec`/`feature_spec_template`의 `compare`, `logical`, 가격·수익률 계산으로 만든다.
`signal_feature`는 **비중이나 연속 점수가 아닌 0/1 피처 이름**이며 NaN은 신호 없음이다.

```json
"partial_exit": {
  "signal_feature": "surge_signal",
  "fraction": 0.5,
  "signal_lag": 1,
  "side": "long",
  "reset_frequency": "weekly"
}
```

롱·숏의 조건을 다르게 쓰려면 같은 위치에 다음 방향별 형식을 쓴다. 조건 피처는 기존
피처 그래프로 각각 계산하며, 아래 이름 자체가 상승·하락 기준을 정하지는 않는다.

```json
"partial_exit": {
  "long": {
    "signal_feature": "long_trim_signal",
    "fraction": 0.5,
    "signal_lag": 1,
    "reset_frequency": "weekly"
  },
  "short": {
    "signal_feature": "short_trim_signal",
    "fraction": 0.3,
    "signal_lag": 1,
    "reset_frequency": "daily"
  }
}
```

`long`·`short` 중 필요한 방향만 적거나 사용하지 않는 방향을 `null`로 둘 수 있다.
각 방향의 `signal_feature`·`fraction`은 필수이고, 지연·초기화 기본값은 각각 1·`weekly`다.
중첩된 규칙에는 `side`를 쓰지 않는다. 단일형의 `signal_feature`/`side` 등과 방향별 키를
같은 객체에 섞으면 오류다. 둘 다 `null`이면 일부 청산을 실행하지 않는다.

방향별 형식은 **종목·방향별로 발동과 초기화 상태를 독립 관리**한다. 발동한 방향의
증가·직접 반전·같은 방향 재진입은 해당 방향의 초기화까지 차단한다. 명시적 목표 0으로
전량 청산한 뒤에는 반대 방향이 잠겨 있지 않으면 그 방향으로 진입할 수 있다. `fraction=1`로
전량 청산해도 같은 봉의 직접 반전은 차단한다. 전량 청산 이후 봉에 새로 들어온 반대 방향
목표는 해당 방향의 잠금 상태를 따르며, 차단된 목표를 자동으로 재시도하지 않는다. 숏의 일별
초기화가 롱의 주간 발동 상태를 풀지는 않는다. 기존 단일형은 종전대로 종목 전체를 잠근다.
이는 한 종목에서 롱·숏을 동시에 보유하는 기능이 아니며, 기존 순포지션 구조를 유지한다.

- `fraction`은 필수이며 `0 < fraction <= 1`의 유한 숫자다. `0.5`는 당시 **실제 보유
  수량의 절반 청산**이며 목표비중 0.5배와 다르다. 수량 단위로 내림하고, 최소 수량·최소
  주문금액 미달은 거부 사유를 기록한다. 자동으로 전량 청산하거나 다음 봉에 재시도하지 않는다.
- `signal_lag`는 기본 1, 양의 정수다. 원래 피처의 UTC 시각에서 지정 봉 수를 지연해
  다음 시가에 주문하며, 평가 구간을 자르기 전 피처 이력도 읽는다. 0·음수는 거부한다.
  지연 시간은 초기화 주기보다 짧아야 한다(일 24시간, 주 168시간, 월은 최단 월 28일 기준).
  일봉·일별 초기화나 1시간봉·주간 초기화·지연 168 이상처럼 기간 안에 신호가 남을 수 없는
  조합은 시작 시 오류로 거부한다. 일봉은 주간/월간 초기화 등 더 긴 주기를 선택한다.
  피처 자체의 미래 정보 누출을 자동 판별하지는 않으므로 확정된 자료로 조건을 만들어야 한다.
- 단일형의 `side`는 기본 `long`, `short`와 `both`도 지원한다. 숏의 일부 청산은 매수로 수량을 줄인다.
  실제 포지션이 없거나 지정 방향과 다르면 주문하지 않는다. 피처에는 실행 종목 열이 모두
  있어야 하며, 일부 종목만 대상으로 삼으려면 다른 종목의 조건을 0으로 만든다.
- `reset_frequency`는 기본 `weekly`, `daily`·`monthly`도 지원한다. UTC 일·ISO 주(월요일
  00:00)·월 경계에서 종목별 발동 상태를 초기화한다. 이 주기는 기존 종목 선정·비중 리밸
  주기를 바꾸지 않는다. 이전 기간에서 지연되어 넘어온 신호는 새 기간에 사용하지 않는다.
  같은 기간에는 조건이 사라졌다가 다시 참이어도 재매도하지 않으며, 주문 거부도 1회 시도에
  포함한다. 별도 백테스트/WF 계좌의 시작에서는 발동 상태를 새로 시작한다.
- 펀딩·시가 강제청산·관측 종료·시간청산·마지막 봉 전량 정산이 우선한다. 같은 봉의 명시적
  목표 0도 전량 청산하므로 일부 청산을 생략한다. 일부 청산은 기존 시가·슬리피지·수수료·
  담보 반환을 재사용하고, 이후 유지증거금을 다시 검사한다. 반환 현금은 다른 종목의 같은
  시가 주문에 사용 가능하며 목표 수량 계산은 기존 공통 사전 자산 스냅샷을 유지한다.
- 단일형은 발동하면 해당 종목의 기존 대기 목표를 취소하고, 다음 초기화까지 **수량 증가·반전·청산 후
  재진입 요청을 차단**한다. 새 목표는 기존 공통 자산 스냅샷으로 수량을 계산해 현재 실제
  보유 수량과 비교한다. 같은 방향의 추가 축소와 동일 수량 유지, 명시적 0 전량 청산은 허용하며
  기존 최소 주문·수량 단위 규칙을 따른다. 목표비중 숫자만 비교하지 않는다. 따라서 다른
  종목 변경으로 목표가 재전송되어도 수량이 늘지 않는다. 거부한 증가 요청은 안전한 기존 축소
  대기 주문을 교체하지 않는다. 초기화 후에도 실제 새 목표 요청이 있어야 재조정하며, 축소 전
  수량을 자동 복원하지 않는다. 다른 종목은 그대로 처리한다.
- 체결 사유 `partial_exit`, 증가·반전·재진입 차단 사유 `partial_exit_requires_reset`, 요약
  `Partial Exits`·`Long Partial Exits`·`Short Partial Exits`, 메타데이터 `partial_exit`에 규칙과
  지연 후 신호 해시, `state_scope`(`per_market`/`per_market_and_side`)를 기록한다.
  `save_events=false`이면 상세 신호/거부 이력 파일은 저장하지 않지만 집계·메타데이터는 남긴다.
- Numba 선물의 단일·grid·grid TPE·PBO·SPA·WF 경로가 피처를 전달한다. Python API는
  `run_backtest_v2(..., feature_frames=frames)` 또는 Numba 단일/배치 API의 같은 인자를 쓴다.
  배치는 모든 후보가 같은 일부 청산 신호·설정을 공유할 때 사용한다.
  그리드는 백테스트 설정에서만 참조하는 공통 청산 피처도 보존하며,
  `save_run_artifacts`는 상세 산출물 저장을 조절한다. 전략 조립 탐색기는
  해당 후보에서 이미 생성하는 피처 이름을 사용해야 하며 조건을 별도로 자동 생성하지 않는다.
  Freqtrade·현물 엔진·실거래에는 적용하지 않는다. 헤지 목표를 실제 축소 수량에 맞춰 다시
  계산하는 기능도 포함하지 않는다.

예를 들어 아래 기존 피처 뒤에 `surge_signal` 비교를 붙이면 **직전 168개 시간봉 대비
수익률이 +200% 이상인 조건**을 사용한다. 주초 가격 기준이나 실제 체결가 기준 수익률과는
다르며, 어떤 기준으로 조건을 만들지는 피처에서 정한다. 수익률 조건은 아래처럼 별도로
작성해야 하고 `partial_exit` 옵션이 가격 기준이나 임계값을 암묵적으로 정하지 않는다.
실제 체결 진입가는 피처 계산부로 되돌려 받지 않으므로, 체결가 기준 수익률 조건을 이
설정만으로 생성하는 기능은 포함하지 않는다.

```json
[
  {"source": "trade_price", "column_name": "return168", "steps": [
    {"kind": "simple_return", "params": {"window": 168, "missing_policy": "preserve"}}
  ]},
  {"column_name": "surge_signal", "compare": {
    "left_feature": "return168", "operator": "ge", "right_value": 2.0
  }}
]
```

계약 기간 미확인 종목을 연구에 사용하려면 기존 `numba_futures` 객체에
`"unverified_lifecycle_policy": "observed_prices"`를 추가한다. 공용 관측 캐시는 실제 값을
보존하고 `instruments.json`에 `data_usage_basis="observed_prices"`, `data_start_inclusive`,
`data_end_exclusive`를 기록한다. 이 구간은 거래 시가·종가와 마크 시가가 함께 양수·유한한
첫 봉부터 마지막 봉까지이며, 공식 상장·상폐 기간으로 인증하지 않는다. 기존에 전체 열이
가려진 캐시는 종목별 체크포인트로 한 번 갱신해야 하며, 원본 재다운로드는 필요 없다.

구간 전후의 피처·상태·선택·목표비중을 제한하고 엔진에서는 같은 구간의 거래·마크가격만
사용한다. 마지막 사용 가능 봉에서는 펀딩·시가 위험 판정 후 남은 포지션을 거래 시가에
정산하며 수수료·슬리피지를 적용한다. 그 봉의 새 진입은 실행하지 않고 대기 주문도 취소한다.
이것은 데이터 종료에 따른 연구용 강제 정산으로, 실제 상폐 정산이나 사전에 알 수 있었던
청산 신호가 아니다. 이후 데이터를 추가하면 과거 데이터 종료 봉의 강제 정산은 바뀔 수 있다.
`futures_metadata.json.unverified_lifecycle_assumptions`에 종목·관측 경계·정산 가정을 남기며,
엔진에서 직접 배치 실행하거나 준비 데이터를 재사용해도 같은 정책을 적용한다.

이 옵션은 `unresolved_lifecycle`만 허용한다. 내부 가격 공백·가격 충돌·불완전한 펀딩·계약
주문/증거금 규칙 부족은 계속 오류다. 자동 펀딩 대체나 충돌 종목 자동 제외 옵션이 아니다.
원본의 `lifecycle_verified=false`, `onboard_time_utc=null`, `tradable=false`는 그대로 보존한다.
따라서 전략이 원본 `custom:tradable`을 필수 조건으로 쓰면 해당 종목은 여전히 선택하지 않는다.
기본 실행과 Freqtrade/vectorbt 전략 실행은 미확인 계약을 계속 거부한다. 넘바 실행에서 계산한
벤치마크도 같은 사용 정책과 관측 경계를 따르며, 미확인 구간을 공식 거래기간으로 바꾸지 않는다.

데이터 연구 정책을 함께 사용하려면 기존 `numba_futures` 객체에 아래 항목 하나를 추가한다.
계약 규칙·레버리지·체결 설정은 기존 값을 유지한다. 새 실행기나 대체 캐시를 만들지 않는다.

```json
{
  "data_policy_preset": "research"
}
```

`research`는 `unverified_lifecycle_policy=observed_prices`,
`funding_missing_policy=previous_observation`, `funding_transition_policy=observed_only`,
`conflicting_price_policy=exclude_market`, `funding_start_policy=first_observation`,
`missing_price_policy=exclude_market`, `delisting_policy=last_available_open`을 기본으로 선택한다.
예를 들어 같은 객체에 `"delisting_policy": "error"`를 명시하면 나머지는 연구용으로
처리하되 확인된 계약 종료의 자동 정산은 허용하지 않는다. 설정을 생략하거나 `strict`를
선택하면 종전처럼 7개 모두 `error`가 기본이며, 기존 개별 옵션만 쓰는 config도 유지한다.
잘못된 preset/개별 값은 오류로 처리한다. 프리셋이 피처·유니버스·그리드·WF·탐색·엔진에서
같게 해석되며, 원래 입력 config를 덮어쓰지 않는다. 선택한 묶음과 실제 적용한 7개 값은
결과의 `data_policy_audit.policy_preset`, `effective_policies` 및 저장 metadata에 남는다.
개별 처리의 가정과 차단 조건은 아래 설명을 따른다. 라이브·다른 엔진에는 적용하지 않는다.

펀딩 정책은 원본 Parquet을 수정하지 않는다. 확정된 정산 시각에만 요율을 보충하고,
매 봉에 요율을 전파해 비용을 부과하지 않는다. 실행 시작 전의 실측 요율도 같은 사용 이력
안에 있으면 사용할 수 있으며, 연구 시작 경계 이전의 구계약 관측은 빌려오지 않는다.
연속 누락 두 건을 채워도 두 번째의 출처는 첫 대체값이 아니라 원래 실측 행이다.
직전 실측값이 없으면 미래 실측값·0으로 대체하지 않는다. 초기 구간 제외 옵션을 생략하면
그대로 중단한다. 이 방식이 항상 비용을
크게 잡는 것은 아니며 추정한 정산 요율이라는 가정이 결과에 남는다.

`observed_only`는 캐시의 `funding_transition_uncertainties` 또는
`quality_intervals.unverified_funding_transition`으로 명시된 경계만 처리한다. 그 안의
실제 정산은 유지하고 없는 정산을 추가하지 않는다. 경계 밖 누락은 별도의
`funding_missing_policy`가 처리한다. 주기 자체가 미확인인 `unverified_funding_calendar`,
경계 밖의 예상하지 못한 정산·잘못된 숫자는 여전히 오류다.

펀딩 연구 정책 중 하나를 켜면 명시한 계약/엔진의 정산 설정을 우선한다. 명시한 설정이
없으면 같은 캐시 `instruments.json`의 종목별 일정/주기를 재사용하고, 그것도 없으면 기존
8시간 기본값을 사용한다. 사용한 일정과 출처를 audit에 기록한다. 정책을 모두 생략하면
기존 엄격 정산 검증 및 기본 일정 동작을 유지한다.

충돌 제외는 정상 봉만 골라 같은 종목을 계속 매매하는 방식이 아니라 해당 종목 전체를
그 실행에서 제외하는 방식이다. 기존 단일 실행·그리드·WF는 순위 선정 전에 제외하므로
남은 유니버스로 기존 비중 규칙을 계산한다. 이미 생성된 목표비중을 엔진에 직접 넘겼다면
제외 종목 비중만 제거하고 다른 비중을 임의로 키우지 않는다. WF는 각 평가 구간의 경고를
사용한다. grid의 timestamp 시작일은 반영하며, 첫 비중으로 시작을 정하는 모드에서는
선택 전의 잠재 실행 구간에 대해 보수적으로 제외한다. 단일 종목 탐색에서 그 종목이
제외되거나 실행 대상 전체가 제외되면 성공한 현금 전략으로 꾸미지 않고 명시적으로 중단한다.
직접 선택한 단일 벤치마크 또는 고정 벤치마크 자산이 충돌하면 임의로 다른 기준선을
고르지 않으며, 해당 벤치마크 설정/구간을 바꿔야 한다. 전략에 지정한 필수 헤지 자산이
충돌하거나 내부 가격이 누락될 때도 헤지를 조용히 생략하지 않고 중단한다.

종목별 대체 시각·요율·직전 원래 관측 시각, 실기록 정산 가정의 구간·생략 시각,
충돌 제외 종목·원인·구간은 `futures_metadata.json.data_policy_audit`에 기록한다.
요약의 `Replaced Funding Observations`, `Observed-Only Funding Intervals`,
`Excluded Conflicting Markets`는 건수이며 `Data Policy Audit`는 같은 내역의 JSON 문자열이다.
따라서 `save_run_artifacts=false`인 grid도 `summary_results.csv`에, WF도 구간 결과 CSV에
내역이 남는다. 자동 전략 탐색은 후보 metrics의 `data_policy_audit`를 trial JSON에 저장한다.
준비 데이터 재사용과 탐색 재개 지문에는 캐시의 instruments/manifest 변경도 반영한다.

초기 펀딩 누락을 제외하려면 `funding_start_policy="first_observation"`을 사용한다.
캐시의 초기 `missing_funding` 경고 전에 같은 사용 이력의 실측이 없을 때 해당 종목의 첫
원래 정산 관측부터 사용한다. 계약 기간 미확인 종목은 관측 가격 경계와 캐시의 정산 달력을
기준으로 정산이 확인되지 않은 앞부분도 제외할 수 있다. 이는 공식 개장/첫 정산의 인증이
아니며 audit에 근거를 기록한다. 원래 펀딩을 대체하거나 가격을 채우지 않는다.

단일/grid/WF는 피처 입력과 중간 상태부터 경계를 적용하므로 이전에 만들어진 보유 상태를
이어받지 않고 이동평균도 새 구간에서 워밍업한다. 공유 피처/후보별 피처 및 유니버스 캐시
키에도 이 경계를 반영한다. 자동 전략 탐색은 먼저 공통 소스의 앞부분을 잘라낸 뒤 기존
분할/워밍업을 계산한다. 완성 비중을 엔진에 직접 넘기면 경계 전 목표를 0으로 처리하지만
외부에서 이미 계산한 피처/상태를 되돌려 계산하지는 않는다. 포트폴리오 전체 평가 시작일은
임의로 변경하지 않으므로, 여러 자산의 미편입 기간은 기존처럼 현금으로 남을 수 있다.
관측이 전혀 없거나 첫 정산 이후에도 누락이 남으면 각각 명시적으로 중단하거나 기존
`funding_missing_policy`로 처리한다. 중간 누락을 건너뛰어 가장 좋은 시작일을 고르지 않는다.

`missing_price_policy="exclude_market"`은 원래 관측 가격에서 앞뒤로 공동 가격이 있는
내부 구멍을 찾는다. `quality_intervals`에 누락 표시가 없는 계약 기간 미확인 종목도
검사하며, 세 필드 중 일부만 NaN이거나 요청 구간 전체가 구멍 안에 있어도 제외한다.
초기 펀딩 사용 경계 이전의 구멍은 실행 대상이 아니므로 제외하지 않는다. 정규 상장 전·
관측 종료 뒤의 NaN만으로는 종목을 버리지 않는다. NaN 가격을 만들거나 보간하지 않으며,
음수/무한대 같은 잘못된 가격을 정상값으로 바꾸는 옵션도 아니다.

시작 변경은 `data_policy_audit.funding_start_adjustments`에 이전/새 경계와 누락 근거를,
가격 공백 제외는 `excluded_markets`에 필드·UTC 구간·봉 수를 기록한다. 요약의
`Funding Start Adjusted Markets`, `Excluded Missing-Price Markets`와 기존 JSON audit에도
남는다. 필수 헤지/선택한 벤치마크 또는 전체 자산이 제외되면 임의의 대체 전략을 만들지 않는다.

종료 시각이 확인된 종목을 정산하려면 기존 `numba_futures` 객체에
`"delisting_policy": "last_available_open"`을 추가한다. `instruments.json`에서
`lifecycle_verified=true`이고 `known_end_exclusive_utc`가 기록된 종목만 해당한다.
피처·유니버스·목표와 관측 캐시 벤치마크는 기록된 계약 종료 경계를 넘겨 사용하지 않는다.
이 공통 데이터 사용 경계는 정산 옵션이 꺼져 있어도 유효하며, 종료 뒤 값이 남아 있다는
이유로 거래 가능 기간을 늘리지 않는다. 자동 정산 허용 여부만 위 넘바 옵션으로 선택한다.
엔진은 수집기와 같이 종료 시각을 봉 간격으로 내림한 뒤, 바로 앞 완전한 봉의
시가에서 펀딩·시가 위험 판정을 먼저 수행하고 남은 포지션을 닫는다. 수수료·슬리피지와
기존 격리담보 정산 규칙을 적용하고, 대기 주문을 취소하며 그 봉과 이후의 신규 진입을
막는다. 다른 종목은 기존 시계열을 그대로 사용한다.

요청 구간이 그 종료 직전 봉을 포함할 때만 적용하며, 더 이른 평가 종료는 기존 최종
정산으로 처리한다. 필수 거래 시가 또는 마크 시가가 없으면 오류를 내고, 데이터 꼬리의
임의의 더 오래된 가격으로 정산하지 않는다. 종료 시각 미확인 종목에는 이 옵션만으로
관측 종료 정산을 허용하지 않는다. 해당 경우는 기존 `unverified_lifecycle_policy`가 담당한다.

청산 주문 사유는 `delisting_last_open`, 적용 경계는
`futures_metadata.json.data_policy_audit.delisting_settlements`와 summary의
`Data Policy Audit`에 남으며 `Delisting Boundary Markets`는 적용한 종목 수다
(실제 보유·청산 횟수는 주문 기록으로 확인). 후보별 상세 저장을 끈 grid/WF에도 audit가
남는다. 공식 상폐 정산가격이나 과거 시점의 공지 이력을 복원한 것이 아니라, 알려진
계약 종료 시각을 사용하는 연구 가정이다. 캐시·원본·공식 상폐 정산 완료 표시는 바꾸지 않는다.

이 정책들은 넘바 엔진 전용이며 기본은 모두 `error`다. 실행 계약 규칙 부족은 그대로
중단하며, 옵션을 켠 것만으로 전체 종목의 데이터가 완전해지는 것은 아니다. 실거래 경로는 사용하지 않는다.

각 종목 계약에는 `amount_step`, `price_tick`(양수), `min_qty`, `min_notional`,
`liquidation_fee`(비율), `maintenance_brackets`가 필요하다. 유지증거금 구간의
필수 항목은 `notional_cap`, `maintenance_margin_rate`, `maintenance_amount`,
`max_leverage`다. 명목 상한은 증가하고 유지증거금 함수는 구간 경계에서 연속이어야 한다.
`source`, `as_of`, `funding_interval_hours`, `funding_schedule`도 종목별로 기록할 수 있다.
거래소의 실제 조회값을 공급해야 하며 오늘의 계약 조건을 과거 전체 이력으로 간주하지 않는다.
공급한 구간을 벗어난 진입은 거부한다. 보유 명목금액이 최종 구간을 넘으면
시가 위험 판정에서 청산을 확정할 수 있는지 먼저 확인하며, 확정할 수 없으면 중단한다.

```json
{
  "engine": "numba_futures",
  "price_column": "opening_price",
  "timeframe": "5m",
  "init_cash": 10000,
  "fees": 0.0005,
  "slippage": 0,
  "numba_futures": {
    "margin_mode": "isolated",
    "leverage": 2,
    "contract_specs_json": "data/research/contracts/binance_usdt_snapshot.json",
    "liquidation_model": "mark_open",
    "negative_margin_policy": "insurance_cover"
  }
}
```

위 경로는 사용자가 실제 계약 스냅샷으로 준비할 입력의 예시이며 자동 생성되지 않는다.
스냅샷에 필요한 숫자 형식은 `tests/test_numba_futures_v2.py`의 합성 계약 예제로
확인할 수 있지만 그 합성값을 실제 거래소 규칙으로 사용하지 않는다.
기존 그리드 템플릿과 동일하게 `contract_specs_json`에 `{version}` 같은 축 변수나
`{run_name}`을 사용할 수 있다. 그리드 TPE·랜덤 탐색의 재개 검사는 제약을 통과한
모든 후보의 실제 엔진과 치환된 계약 경로를 확인한다. 엔진명은 중앙 실행과 같이
소문자로 정규화하고, Numba 코드·버전 및 실제 계약파일 내용을 해시한다.
아직 평가하지 않은 후보의 계약이 바뀌어도 재개를 거부하며, 사용되는 계약파일이
없으면 탐색 전에 오류로 중단한다. 경로 기준은 실행 시 작업 디렉터리와 같다.

필수 가격 캐시는 `opening_price.parquet`, `mark_price.parquet`이며 정산값은
`funding_rate.parquet`다. 기존 피처 계산에 필요한 OHLC·거래량은 별도로 유지한다.
종목별 상장 전·데이터 종료 뒤의 비거래 구간은 허용하지만, 중간 가격 누락과
필수 펀딩 누락·추가 정산은 오류다. 보유 중 가격이 사라지면 중단하며
미체결 진입 대기는 데이터 종료 시 취소한다. 펀딩 시각은 실행 봉에 있어야 한다.

`mark_open`은 관측된 마크 시가에서만 청산을 검사하므로 봉중 청산을 놓칠 수 있다.
`mark_ohlc`는 **추가** `mark_high_price.parquet`, `mark_low_price.parquet`를 요구하며
시가 주문 후 불리한 극값을 검사한다. 이 모형의 봉중 청산 체결은 계산한 마크
청산가격에 슬리피지를 적용하는 근사다. 거래가격 고저가로 마크 고저가를 대체하지 않는다.
숏의 봉 고가가 마지막 계약 구간을 넘더라도 제공된 구간 안의 청산가격을 먼저
통과하면 해당 가격에서 청산한다. 봉중 청산가격 자체가 미제공 구간에 있어
계산할 수 없으면 오류로 중단한다. 고가에서 담보가 소진됐다는 사실만으로
임의의 봉중 체결가격을 만들지는 않는다.

시가 위험 판정에는 관측된 거래 시가가 있으므로, 보유 명목금액이 표 밖이어도
자기 포지션 자산이0 이하이면 청산한다. 자산이 양수인 숏도 제공된 구간의 상한
가격에서 이미 유지증거금을 위반했다면 현재 시가에 청산한다. 이는 유지증거금이
음수가 아니고 구간에 따라 감소하지 않는 지원 모형의 성질을 사용하며,
미제공 구간의 증거금률을 추정하지 않는다. 그 외 위험 판정에 모르는 규칙이
필요하면 중단한다. 축소 후 시가 위험 재검사에도 같은 규칙을 적용한다.
메타데이터의 `out_of_bracket_open_risk_policy=liquidate_if_proven_else_error`에 기록한다.

청산가격 계산에서 인접한 두 구간의 후보 명목금액이 공통 경계 양쪽으로 각각
4 ULP 이내 엇갈릴 때만 공통 경계가격을 사용한다. 유효한 구간 안의 계산값과
최종 제공 구간 상한은 그대로 유지하며, 상대오차 비교로 계약 범위를 넓히지 않는다.
현재 수집 캐시의 `mark_price`는 마크 시가이며 추가 고저가 파일은 만들지 않는다.
두 모형 모두 거래소의 부분 강제청산·ADL·호가 경로를 재현하지 않는다.

슬리피지 0은 역사적 체결 시가를 보존한다. 양의 슬리피지는 비례 적용 후 불리한
틱으로 정규화하며, 정수 틱 경계의 계산 오차는 2 ULP 이내에서만 정리한다.
틱 개수가 float64의 정확한 정수 범위를 넘거나 반올림한 체결가가 0 이하이면
명시적 오류로 중단한다. 현재 계약 틱과 역사적 가격이 양립하는지 확인해야 한다.

펀딩 수입을 먼저 반영하고 출금은 공통 현금→해당 격리담보 순으로 차감한다.
동시 주문은 모든 종목의 축소 후 잔여 포지션의 유지증거금을 재검사하고,
종목 이름 순서로 증가를 처리한다. 자금 부족 시
목표를 임의로 줄이지 않고 고정 수량을 재시도한다. 모든 목표 수량은 같은 계좌
스냅샷에서 산정한다. 봉중 반환 현금은 그 봉 시가 주문에 소급 사용하지 않는다.
청산 시 대기 요청을 취소하고 같은 봉 재진입을 막는다. 마지막 봉은 신규 주문 없이
거래 시가에서 정산한다. 자산곡선은 시가 주문 전 마크 평가이며 마지막 행만 정산 후다.

감소·종료 주문의 반환액은 감소 물량에 비례 배정된 격리담보에 실현손익을 더하고
종료 수수료·강제청산 수수료를 뺀 금액이다. 부분 종료에서 이 금액이 음수이면
그 부족액을 같은 포지션의 남은 담보에서 차감하고 현금은 반환하지 않는다.
부분 종료만으로 손실을 보전하지 않으며 공통 현금이나 다른 포지션 담보도 쓰지 않는다.
축소 후 현재 마크 기준 유지증거금을 위반하면 증가 주문 전에 잔여 포지션을 전량
청산하고 `phase=post_reduction`으로 기록한다. 봉중 미래 고저가는 사용하지 않는다.

기본 `insurance_cover`는 **전량 종료** 시 남는 음수 반환액을 0으로 정산한다.
원래 실현손익·비용은 그대로 두고 부족액만 `insurance_credit`으로 별도 기록한다.
일반 종료에 강제청산 수수료를 임의 부과하지 않는다. 명시적 `error` 진단에서는
float64 계산 오차 상한 `8 × eps × (배정 담보 절댓값 + 진입 명목금액 + 종료
명목금액 + 종료 수수료 + 강제청산 수수료)`를 넘는 부족액이면 중단한다.
오차 이내 음수 반환액도 별도 보전액으로 남겨 현금을 음수로 만들지 않는다.
메타데이터에 `insurance_cover_scope=bankrupt_full_closes_only`와 부분 종료 정책을 기록한다.

이 즉시 보전은 보험기금·ADL·조건부 음수 잔고 정리를 단순화한 연구 모형이다.
거래소가 모든 종료의 초과 손실을 즉시 보장한다는 뜻이 아니며, 특히 일반 전량
종료까지 같은 정산 규칙을 확장한 가정이다. [Binance 청산 절차](https://www.binance.com/en/support/faq/detail/360033525271),
[보험기금 설명](https://www.binance.com/en/support/faq/detail/360033525371)을 참고한다.

## 교차증거금 (`margin_mode: "cross"`)

```json
"numba_futures": {"margin_mode": "cross", "leverage": 2, "liquidation_model": "mark_open", ...}
```

- 포지션별 담보가 없다. 진입은 지갑에서 수수료만 빼고, 축소·종료는 실현손익에서 종료
  수수료·강제청산 수수료를 뺀 금액을 지갑에 반영한다. 펀딩 수입·지급도 지갑에만 반영한다.
  지갑(`free_cash`)은 포지션이 남아 있는 동안 음수일 수 있고 `isolated_collateral`은 항상 0이다.
  계좌 자산 = 지갑 + 미실현손익이며 매 봉 기존 손익 누적 검산을 그대로 적용한다.
- 강제청산: 펀딩 직후 시가와 축소 주문 직후(`phase=post_reduction`)에
  `지갑 + Σ미실현손익(마크 시가) ≤ Σ유지증거금`이면 모든 교차 포지션을 그 봉 거래 시가로
  전량 청산하고 모든 대기 요청을 취소한다. 그 봉 시가에는 교차 종목의 신규 주문을 받지 않는다.
  유지증거금 구간을 넘는 명목은 마지막 구간의 유지증거금을 하한으로 써서 청산이 증명될 때만
  청산하고, 아니면 오류로 중단한다. 봉중 고저가 판정은 지원하지 않는다(종목별 마크 고저가로는
  여러 포지션의 동시 경로를 알 수 없음). Binance의 부분·단계 청산, IOC 체결, ADL은 재현하지 않는다.
- 진입·증가: 사용 가능 잔고 = `max(0, 지갑 + Σ미실현손익 − Σ(마크 명목 / 레버리지))`.
  미실현이익을 포함한다. 주문의 `체결 명목 / 레버리지 + 진입 수수료`가 이를 넘으면
  `insufficient_margin`으로 거부하고, 체결 후 계좌가 유지증거금 이하가 되면
  `entry_below_maintenance`로 거부한다. 구간·구간 최대 레버리지 검사는 격리와 같다.
  같은 봉의 증가는 기존처럼 종목 이름 순서로 처리하며 앞선 체결의 초기증거금을 다음 판정에 반영한다.
- 부족액: 모든 교차 포지션이 닫힌 뒤 지갑이 음수이면 `insurance_cover`는 지갑을 0으로 맞추고
  부족액을 `insurance_credit`으로 기록한다. 거래별 배분은 직전 점검 이후 전량 종료들의 순손실
  비율(손실이 없으면 명목 비율)이며 열 순서에 의존하지 않는다. `error`는 계산 오차
  `8 × eps × (종료 명목 합 + 부족액)`를 넘으면 중단한다. 보전 후 자산 0은 기존처럼 파산 오류다.
- 거래별 `stake_amount`·`profit_ratio`의 분모는 체결 시점 `|수량| × 진입가 / 레버리지`의 최대값이다.
- 메타데이터에 `margin_mode=cross`, 청산·사용 가능 잔고·보험 배분·펀딩 모형과 한계를 기록한다.
- 근거: [청산 프로토콜](https://www.binance.com/en/support/faq/binance-futures-liquidation-protocols-360033525271)
  (교차 포지션은 Margin Balance를 공유하고 Margin Balance ≤ 유지증거금이면 청산),
  [청산가 계산](https://www.binance.com/en/support/faq/how-to-calculate-liquidation-price-of-usd%E2%93%A2-m-futures-contracts-b3c689c1f50a44cabb3a84e663b81d93)
  (교차 WB=crossWalletBalance, 다른 계약의 유지증거금·미실현손익 포함),
  [잔고 정의](https://www.binance.com/en/blog/futures/what-is-the-available-balance-margin-balance-and-total-balance-on-binance-futures-457299340443288694)
  (Available = Wallet − Initial Margin + Unrealized PNL). 2026-11-08 조회한 현재 문서 기준이다.
- Freqtrade 대조는 단일 종목만 의미가 있다. Freqtrade 2026.9 백테스트는 교차 청산가 계산에서
  다른 교차 거래를 진입가로 평가한다(`binance.py` `dry_run_liquidation_price`).

거래·주문·계좌 결과는 기존 `BacktestResultV2` 저장 경로를 쓴다.
`futures_metadata.json`에 계약 원본·해시·모형 한계를 보존하며
`futures_events.parquet`(CSV 선택 시 `.csv`)에 상세 사건을 저장한다.
같은 디렉터리에 다시 저장하면 현재 결과에 없는 메타데이터·이벤트와 이전 형식의
계좌·이벤트 파일을 제거한다. `save_events=false`이면 이전 CSV·Parquet 이벤트
파일도 남기지 않는다. 정리는 이 저장기가 소유한 정확한 파일명에만 적용하며
사용자 파일이나 다른 디렉터리를 삭제하지 않는다.
그리드·기존 그리드 TPE·PBO·SPA·WF는 동일한 중앙 엔진 호출을 사용한다.
전략 조립 탐색기도 `backtest.engine=numba_futures`를 선택할 수 있다.
엔진·계약·코드가 바뀌면 기존 탐색 DB를 이어 쓰지 않고 새 출력 디렉터리를 사용한다.

Numba 그리드와 기존 그리드 TPE는 한 번의 실행 안에서 동일한 가격·마크·펀딩의
준비 결과를 자동 재사용한다. 별도 config 옵션은 없으며 가장 최근 한 세트만 보관한다.
평가 기간·종목·비용·계약·엔진 설정, 입력 가격 또는 원본 파일 정보가 바뀌면 다시
준비한다. 계약 JSON 파일은 내용 해시로 확인한다. 비중과 계좌·주문 상태는 후보별로
분리한다. 전략 조립 탐색기와 PBO·SPA·WF 호출에는 이 순차 캐시를 연결하지 않는다.

독립 후보 병렬 평가용 Python API는 `iter_numba_futures_backtests_v2`다.
공통 가격·펀딩을 한 번 검증해 읽기 전용으로 공유하고 후보별 계좌는 분리한다.
후보 비중은 생성기에서 받을 때와 작업자에게 제출하기 전에 복사해 고정한다.
같은 DataFrame을 덮어쓰며 생성하는 입력도 후보별로 독립 평가한다.
`workers=1`(1\~32), `memory_budget_mb=1024`이며 예상 작업 공간이 예산보다 크면 거부한다.
추정 이벤트 수는 `max_records`와 봉수·종목수로 계산한 보수적 상한 중 작은 값을
사용하며 초기 기록 배열 공간도 포함한다. 작은 작업에서 발생할 수 없는 백만 개
이벤트 공간을 무조건 예약하지 않는다. `max_records=1000000` 기본 상한 자체는 유지한다.
큰 작업은 여전히 `workers`, `max_records`, 예산을 명시적으로 조정해야 할 수 있다.
예산은 보수적 추정이고 프로세스 RAM의 강제 상한은 아니다.
결과는 입력 순서대로 하나씩 반환하므로 소비자는 무제한 누적하지 않아야 한다.
기존 그리드·TPE CLI의 후보 실행은 순차이며 이 API 때문에 자동 병렬화되지는 않는다.
자세한 회계 순서·검증 결과는 `notes/numba_futures_v2.md`를 따른다.

## Freqtrade 어댑터의 입력·체결 규칙

평가 범위의 연속된 가격·마크·거래량과 시작 직전 bar 한 개가 필요하다.
펀딩은 예상 정산 시각이 빠지면 오류로 중단하며 0으로 채우지 않는다.
평가 bar가 정산 간격보다 길거나, 정산 시각과 bar 시작이 맞지 않는 입력도
중단한다. 현재 정산 간격은 실행 전체·종목 공통 설정이므로 구간마다 간격이
바뀌는 시장은 일정에 맞춘 별도 입력 처리가 필요하다. 현물 OHLC를 선물 OHLC로
대체하지 않는다.

목표비중 timestamp는 **실행할 bar의 시가 시각**이다. 이미 유효한 비중을
Freqtrade로 넘기는 계약이며, 어댑터가 신호를 추가로 한 bar 늦추지 않는다.
종가로 계산한 전략은 유니버스 등의 기존 `signal_lag`를 사용해 미리 지연해야 한다.
NaN 비중은 완료된 주문의 보유 수량을 유지한다. 아직 완료되지 않은 요청이
있으면 당시 확정한 목표 수량의 미체결분만 다음 봉에서 재시도한다. 목표 수량을
현재 자산·가격으로 매번 다시 계산하지 않는다. 새 명시적 비중은 이전 미완료
목표를 교체하고, 명시적 `0`은 미완료 진입을 취소하거나 기존 포지션을 청산한다.
체결 후 강제청산된 포지션은 새 비중 요청 없이 자동 재진입하지 않는다.
여러 종목의 비중 조정은
동일한 조정 전 계좌 자산을 기준으로 계산하고, 감액·청산 후 증액·진입한다.
신규 진입·부분 조정은 거래소 최소 주문액, 정밀도, 가용 증거금 제한을 따른다.
비중에서 계산한 수량을 거래 단위에 맞춰 확정한 뒤, Freqtrade의 증거금→수량
변환에서도 그 수량을 보존한다. 부동소수점 오차로 한 단위 적게 체결하거나
이를 보충하는 추가 주문이 생기지 않도록 체결 전에 검증·적용한다. 최소 금액을
맞추기 위해 목표 수량을 자동으로 늘리거나, 증거금 부족을 숨기며 줄이지 않는다.
요청한 총 절대비중이 거래소 레버리지를 초과하면 실행 전에 오류로 중단한다.

펀딩은 정산 시각 **직전까지 보유한 수량**에 먼저 반영한 뒤 주문한다.
어댑터는 Freqtrade 펀딩 계산 함수의 시작 경계만 마지막 체결 직후로 설정해
진입/조정이 정산 시각과 겹칠 때 중복 부과하지 않는다. 거래소 주문 체결 시각을
bar보다 세밀하게 복원하는 방식은 아니다.

봉 시작 시 거래 시가 또는 마크 시가가 청산가를 넘으면 새 목표 수량을 계산하기 전에
그 시점의 거래 시가로 청산한다. 이 단계에서는 현재 봉의 이후 고가·저가를 읽지 않는다.
봉 내부의 청산 판단·체결은 기존 선물 OHLC와 Freqtrade의 청산 모델을 따른다.
마크 고가·저가나 호가 경로를 복원하지 않으며 청산 수수료·보험기금 정산도 모델링하지 않는다.
가격 갭 때문에 청산 후 잔액이 0 이하가 될 수 있다. 모든 포지션이 닫힌 뒤 평가 장부와
기본 잔액의 일치를 확인한 유한한 0 이하 자산은 `FuturesBankruptcyError`로 구분한다.
NaN/무한대, 장부 불일치, 청산되지 않은 포지션이 남은 음수 자산은 계산·엔진 오류로 중단한다.

검증에 사용하는 자산곡선은 시가 시각의 조정 전 마크 평가액으로, 체결 수수료,
정산된 펀딩과 미실현손익을 포함한다. 마지막 시각에는 새 비중을 적용하지 않고
남은 포지션을 선물 거래 시가로 강제 종료해 수수료까지 반영한다. 모든 거래가
끝난 계좌와 Freqtrade의 최종 잔액이 맞지 않으면 오류로 중단한다.
WF의 각 IS/OOS와 배포 구간은 기존 방식처럼 독립 초기자금으로 시작하고
구간 끝에서 종료한다. 구간 간 포지션·증거금을 계속 들고 가는 시뮬레이션은 아니다.

실행 엔진을 선택해도 기존 그리드·PBO·SPA·WF 명령은 그대로 사용한다.
그리드의 `save_run_artifacts=true`이면 기존 성과 파일에 더해
`futures_trades.json`, `futures_orders.csv`, `futures_account.parquet`를 저장한다.
기본적으로 계좌 기록과 자산곡선은 Zstd 압축 Parquet로 저장하며, `artifact_format="csv"`이면 CSV로 저장한다.
통계 검증은 변환된 자산곡선에서 수익률을 읽는다. 벤치마크는 기존처럼
레버리지가 없는 가격/포트폴리오 기준선이다. 실험별 `out_dir`를 분리해 보관한다.

단일 v2 실행기는 `--engine freqtrade --init-cash 1000 --timeframe 60m
--execution-price-column opening_price --freqtrade-spec-json <설정.json>`을 지원한다.
설정 JSON에는 위 표의 `freqtrade` 객체 내용만 넣는다. 나머지 기존 피처·유니버스·
비중·캐시·출력 인자는 그대로 지정한다.

목표비중 시장가 주문의 체결가는 해당 봉의 원본 선물 거래 시가다. 마지막 강제
종료와 부분 조정도 같다. 과거 시가를 현재 호가 단위로 반올림하면 당시 봉의
고저가 범위를 벗어나 시장가 청산이 미체결로 남을 수 있어, 이 주문에는 현재
호가 단위로 가격을 다시 반올림하지 않는다. 이는 시가 체결 백테스트 모형이며
과거 호가·호가창 복원이나 실제 시장가 체결을 보장하는 모형은 아니다.
엔진의 강제청산(`liquidation`)은 이 시가 보정을 적용하지 않고 기존 가격 판정을 쓴다.

요약의 `Futures Execution Model=market_open_fixed_quantity`는 위 수정이 적용된
결과를 나타낸다. 이전 결과 파일을 자동 갱신하지 않으므로 기존 선물 연구는
재실행해야 수정된 체결 모형으로 비교할 수 있다.
`Rejected Signals`는 기존 엔진 거절과 어댑터의 실패한 주문 시도 횟수를 합한다.
`Native Rejected Signals`는 기존 엔진 값이며, `Rejected Below Minimum`,
`Rejected Below Quantity Precision`, `Rejected Insufficient Margin`,
`Rejected Native Stake Adjustment`, `Rejected Native Entry`,
`Rejected Reduction Below Minimum`은 어댑터 사유별 집계다. 같은 목표의 재시도도
횟수에 포함된다. `Unfilled Target Requests`는 새 목표로 교체되거나 실행 끝까지
남은 미완료 목표의 수다. 최소 수량 미만으로 0이 된 비영 목표도 여기에 집계한다.

현재 비례 슬리피지를 조용히 무시하지 않고 `slippage != 0`이면 중단한다.
강제청산은 Freqtrade의 OHLC 가정 및 거래소 모형을 따르며 실제 청산
수수료는 Freqtrade가 계산하지 않는다. 별도 전략 손절·ROI 청산은 넣지 않고
목표비중 청산과 엔진의 증거금/청산 처리를 사용한다. 이 연결은 연구용
백테스트이며 기존 현물 라이브 실행기·스케줄러를 변경하지 않는다.

마크가격은 자산평가·펀딩에 사용하며, 청산 발동은 Freqtrade의 선물 거래 OHLC
고저가 가정을 따른다. 마크 고저가에 따른 별도 청산 판정은 추가하지 않았다.
계약 정밀도·증거금 구간은 공개 거래소 메타데이터를 사용한다. 거래소의 과거
규칙 변경까지 복원하는 입력은 현재 연결에 포함되지 않는다.

기준 동작: [Freqtrade callbacks](https://www.freqtrade.io/en/stable/strategy-callbacks/),
[Freqtrade leverage와 백테스트 제한](https://www.freqtrade.io/en/stable/leverage/).
