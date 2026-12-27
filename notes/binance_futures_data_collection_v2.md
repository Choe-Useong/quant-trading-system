# 바이낸스 선물 데이터 수집

`scripts/binance_futures_collector_v2.py`의 사용법과 저장 형식이다. 받은 자료로 백테스트하는 설정은 [선물 실행 엔진](config_reference_futures_v2.md)에 있다.

```powershell
py scripts/binance_futures_collector_v2.py --start 2019-12-24

# BTC 무기한 선물 5분봉
py scripts/binance_futures_collector_v2.py --interval 5m --start 2020-12-18 --mark-gap-policy 1m-open
```

기본 종목은 `BTCUSDT`, 저장 위치는 `data/futures/binance/BTCUSDT/1h`다.

USDT-M 봉의 `candle_acc_trade_volume`은 기초자산 수량이고,
`candle_acc_trade_price`는 바이낸스 원본 `klines[7]`의 **USDT 거래대금**이다.
REST·월별/일별 ZIP·REST 봉 복구에서 동일하게 보존한다. 마크가격 봉의 거래량은
거래대금으로 사용하지 않으며, 종가×수량으로 실제 거래대금을 대체하지 않는다.
[바이낸스 공식 아카이브 필드 정의](https://github.com/binance/binance-public-data#futures)를 따른다.

기존 아카이브 관측 체크포인트에 이 필드가 없으면 같은 입력으로 `--normalize-only
--cache-incomplete`를 재실행할 때 로컬 거래가격 ZIP과 이미 기록된 일별/REST 복구 원본에서
거래대금만 추가한다. 기존 가격·마크·펀딩 파일을 재생성하지 않는다. 원본 체크섬과
저장된 OHLCV가 일치하는 관측만 연결하며, 원본을 다시 다운로드하거나 결측값을 추정하지 않는다.
`report.json.quote_turnover_backfilled_symbols`와 종목별 `manifest.json.detail.quote_turnover`에
보완 종목·원본 해시·관측 수를 남긴다. 이후 같은 입력은 체크포인트를 재사용한다.
공용 `cache_observed/wide`는 기존 게시 절차로 재조립한다.

거래대금이 없거나 숫자가 아니거나 음수/무한대이면 엄격 수집은 게시하지 않는다.
관측 캐시에서는 해당 거래대금만 `NaN`으로 두고 `missing_or_invalid_quote_volume`을 기록한다.
이는 가격·펀딩만 요구하는 기존 백테스트를 차단하지 않는다. 거래대금을 사용하는 조건은
결측을 제외해야 하며, 0은 실제 관측값으로 보존한다.
월별/복구 원본의 OHLCV는 같고 거래대금만 충돌하는 경우에도 가격 결측 복구는 진행한다.
충돌 거래대금만 결측으로 기록하고 복구 상세의 `quote_volume_conflict_bars`와 시각 목록을 남긴다.

예를 들어 1시간봉의 최근 20일 실제 거래대금 합은 기존 피처 설정으로 작성한다.
이 예시는 설정 문법이며, 기존 연구 config의 기간·선별 기준은 자동으로 변경하지 않는다.

```json
{
  "source": "candle_acc_trade_price",
  "column_name": "turnover_20d",
  "steps": [
    {"kind": "rolling_sum", "params": {"window": 480, "missing_policy": "preserve"}}
  ]
}
```

`rolling_sum.missing_policy`의 기본값 `skip`은 기존처럼 유효 관측 개수를 센다.
`preserve`는 정렬된 고유 타임스탬프의 연속 `window`행을 사용하고, 창 안의 결측이 있으면
결과도 결측으로 둔다. 따라서 일정한 1시간봉 캐시에서 480행은 20일이며,
중간 결측 때문에 합산 구간이 과거로 늘어나지 않는다. 기간은 봉 수 단위이고 5분봉의
20일은 5,760행이다. 피처에 포함된 현재 봉의 거래대금은 그 봉이 끝나야 알 수 있으므로
선별의 `filter_lag`와 이후 체결 시점은 기존의 미래 정보 누출 방지 규칙을 유지한다.

다종목·거래기간 수집은 같은 CLI의 `--symbols`로 선택한다. 아래 종목 목록은
명령 예시이며, 전략의 숏 후보나 과거 전체 유니버스를 고정하는 설정은 아니다.

```powershell
py scripts/binance_futures_collector_v2.py --symbols BTCUSDT,SOLUSDT,LINKUSDT --interval 1h --start 2024-01-01 --end 2024-02-01 --with-metrics --out-dir data/futures/binance/research_universe/1h
```

| 다종목 옵션 | 의미 |
|---|---|
| `--symbols` | 중복 없는 USDT 계약 목록. `--symbol`과 동시에 쓸 수 없다. 현재 거래 중인 계약을 자동으로 과거 유니버스로 삼지 않는다. |
| `--out-dir` | 다종목 모드에서는 필수. 단일 종목 캐시나 다른 종목/주기/metrics 모드의 결과는 덮어쓰지 않는다. |
| `--with-metrics` | 공식 일별 ZIP에서 OI·포지셔닝 자료를 수집한다. 생략 시 기존 가격·마크·펀딩과 거래기간 정보만 저장한다. |
| `--instruments-json` | `exchangeInfo` 형식의 `symbols` 배열에 `source`, `as_of`를 추가한 출처 있는 계약 스냅샷. 생략 시 공개 `exchangeInfo`를 조회한다. |
| `--funding-schedules-json` | 종목별 펀딩 설정 JSON. 각 키는 요청한 대문자 심볼이고 값에는 `funding_interval_hours`, `funding_schedule`을 넣는다. 공통 `--funding-schedule-json`과 동시 사용은 거부한다. |

기존 가격·마크·펀딩 수집·검증 함수를 종목마다 재사용한다. 요청한 공통 시간축에서
각 종목을 별도 열로 저장하고, 거래기간 밖의 가격·거래량·지표는 NaN으로 둔다.
현재 구현의 가격·마크·펀딩 소스는 REST이고, metrics만 공식 아카이브를 사용한다.
REST나 계약 스냅샷에서 사라진 과거 계약을 자동으로 복원하지는 않는다.

`instruments.json`에는 출처·조회 시점, 종목별 상장 시각·알려진 종료 시각·관측 당시
상태·적용한 펀딩 일정이 기록된다. `tradable.parquet`는 이 경계 안의 완전한 봉에
대한 불리언이다. 상장 시각은 봉 경계로 올림, 종료 시각은 내림하며 부분 봉은 제외한다.
다종목 REST·아카이브 수집은 `exchangeInfo.underlyingSubType`도 종목별
`underlying_subtypes` 목록으로 보존한다. 중복 태그는 제거하고 원래 대소문자는 유지한다.
`classification_source`, `classification_as_of`, `classification_basis=snapshot_not_historical`에
출처·조회 시점과 현재 스냅샷 분류임을 기록한다. `classification_status`는 `tagged`,
`empty_tags`(명시적 빈 목록), `field_missing`, `symbol_not_in_snapshot`, `invalid_tags`를
구분하며, 미확인·잘못된 태그를 임의 섹터로 채우거나 계약 생애 오류로 바꾸지 않는다.
하나의 코인에 여러 태그가 있을 수 있고, 현재 태그를 과거 당시 알려진 분류로 간주하면 안 된다.
분류 필드는 거래 가능 여부·피처·주문에 자동 적용되지 않는다. 관측 체크포인트 재사용 시에는
태그·출처 정보만 갱신하며, 분류 변경만으로 가격 체크포인트의 입력 서명을 바꾸지 않는다.
`SETTLING` 종목도 요청 구간에서 거래 중이었다면 포함한다. 현재 상태가 종료인데
종료 시각이 불명확하거나 계약 정보가 없으면, 파일 유무·거래량·마지막 가격으로
추측하지 않고 오류로 중단한다. 가격을0으로 만들거나 마지막 값을 이후로 채우지 않는다.
정상 거래기간 안의 거래량0 봉 자체를 상폐로 간주하지도 않는다.

이 정보는 관측한 계약 스냅샷 기준이며 완전한 재상장·일시 거래중단 이력이 아니다.
종료 시각과 현재 상태를 과거에 미리 알았던 매매 신호로 사용하지 않는다.
정산가격은 확보한 것으로 가정하지 않고 `settlement_price=null`,
`backtest_settlement_implemented=false`로 명시한다. 백테스트가 이 JSON을 자동으로
읽어 상폐 정산하거나 BTC 헤지를 조정하는 기능은 아직 없다. 현재 엔진은 보유 중
가격이 사라지면 오류로 중단하므로, 이 캐시 생성만으로 상폐 정산 재현이 완성되지는 않는다.

metrics 파일의 출력 이름은 `open_interest`, `open_interest_value`,
`long_short_account_ratio`, `top_long_short_account_ratio`,
`top_long_short_position_ratio`, `taker_long_short_volume_ratio`이며 모두 wide Parquet다.
`custom:open_interest` 등 기존 피처 입력으로 읽을 수 있다. 계정 수 비율과 상위
트레이더 포지션 비율은 서로 다른 지표이며 OI 자체가 롱 방향의 수량을 뜻하지 않는다.
5분 원본 스냅샷은 한 원본 주기(5분) 뒤부터만 사용하고, 다음 스냅샷이 누락되면
기존 값을5분 이상 연장하지 않는다. 원래 값이 NaN이면 그대로 유지한다.
동일한 중복 행은 제거·집계하고 같은 시각의 값이 충돌하면 저장 전에 중단한다.
404인 일별 파일은 결측으로 기록하고, 그 밖의 HTTP 오류는 중단한다.
`manifest.json.symbols_detail.<심볼>.metrics`에 누락 날짜, 중복 제거 수, 필드별
유효 봉 수를 기록하므로 파일이 생성됐다는 이유로 지표 전체 기간이 확보됐다고 보지 않는다.

종목별 펀딩 설정 파일의 예시는 다음과 같다. 생략한 종목은 공통 고정 간격을 사용하며
정산 공백에서 간격을 자동 추측하지 않는다. 다른 주기의 정산이 관측되면 명시한 일정과
다르므로 저장하지 않는다.

```json
{
  "BTCUSDT": {"funding_interval_hours": 8},
  "SOLUSDT": {
    "funding_interval_hours": 8,
    "funding_schedule": [
      {"start": "2020-09-15T00:00:00Z", "interval_hours": 8},
      {"start": "2022-11-09T20:00:00Z", "interval_hours": 4}
    ]
  }
}
```

위 예시는 형식 설명이며 실제 요청 기간 전체의 검증된 일정으로 교체해야 한다.
종목별 일정은 `instruments.json.records.<시장>`에 보관한다. Numba 백테스트의
`numba_futures.contracts.<시장>.funding_schedule` 등에 전달하는 연결은 별도다.
원본 REST 응답과 metrics ZIP은 `raw/<심볼>/`에, 계약 응답은 `raw/exchangeInfo.json`에
저장하고 SHA256을 manifest에 기록한다. 요청 목록은 명시한 종목에 한정되므로
자동으로 생존편향이 제거됐다는 의미가 아니다.

모든 종목의 검증·스테이징을 마친 뒤 파일별로 교체하고 manifest를 마지막에 게시한다.
다운로드·검증 실패 시 기존 결과는 유지되지만, 게시 중 전체 폴더가 하나의 트랜잭션은
아니므로 수집과 백테스트를 동시에 실행하지 않는다. 증분 수집·중단 후 재개 기능은 없고,
다시 지정한 구간으로 변환 캐시를 교체한다. 이전 구간의 원본 ZIP이 남을 수 있다.
기존 `--symbol` 단일 모드는 거래기간 조회와 metrics를 추가하지 않고 기존 명령을 유지한다.

공식 아카이브 일괄 수집은 같은 CLI의 `--source archive`로 실행한다. 기존 REST 모드의
기본값은 바뀌지 않는다. 목록·ZIP·체크섬 처리는 공용 `lib/binance_archive_v2.py`를 사용하며
전략별 실행기를 추가하지 않는다.

```powershell
# USDT 심볼 전체, 기본 1시간봉. 먼저 목록과 원본 ZIP 용량만 확인한다.
py scripts/binance_futures_collector_v2.py --source archive --all-symbols --start 2020-01-01 --with-metrics --out-dir data/futures/binance/archive_universe/1h --plan-only

# 같은 옵션에서 --plan-only를 빼면 다운로드와 검증·캐시 정리를 실행한다.
py scripts/binance_futures_collector_v2.py --source archive --all-symbols --start 2020-01-01 --with-metrics --out-dir data/futures/binance/archive_universe/1h
```

| 아카이브 옵션 | 기본값·동작 |
|---|---|
| `--source archive` | 공식 ZIP 일괄 모드. `--out-dir`는 캐시 파일을 직접 담는 폴더가 아니라 수집 전체를 관리하는 폴더다. |
| `--cache-end` | 아카이브 캐시만 조기에 끝낼 배타적 UTC 종료일. 생략 시 다운로드 종료일과 같다. 봉 경계에 맞고 `start < cache-end <= end`여야 한다. 인벤토리·다운로드 기간·원본 ZIP·고정 snapshot은 유지하며 정규화·검증·공통 캐시 시간축만 제한한다. REST에서는 사용할 수 없다. |
| `--exclude-incomplete-prefix` | 기본 비활성. `--source archive --cache-incomplete`에서 종목별 가격·마크의 앞부분 공백과 출처가 있는 연구 시작일 이전을 제외한 연구용 공통 캐시를 게시한다. 원본·종목별 관측 캐시는 보존하고, 시작 후 누락은 계속 검증한다. 정책을 유지하려면 재게시 때도 명시한다. |
| `--normalize-only` | 저장한 인벤토리를 자동 재사용하여 캐시만 재생성한다. 기본은 오프라인이며 복구 옵션을 명시한 경우 해당 보완 요청만 허용한다. 종목 생애·캐시 기간에 필요한 ZIP만 크기와 로컬 공식 `.CHECKSUM`의 SHA256으로 검사한 뒤 정규화한다. 원본·인벤토리·snapshot·`downloads.json`을 보존한다. 계획·다운로드 전용·원격 갱신·metrics 전용과 병용할 수 없다. |
| `--repair-candle-gaps` | 아카이브 정규화에서 공식 일별 ZIP을 먼저 사용하고, 남은 거래가격·마크가격 공백은 동일 봉 주기의 공식 REST 실측 OHLCV로 보충한다. `--normalize-only`와 함께 명시하면 이 보충에 한해서 네트워크를 허용한다. 가격 보간·펀딩 대체·자동 기간 축소는 하지 않는다. 생략하면 보관한 보충 ZIP·REST 응답만 오프라인 검증 후 재사용한다. |
| `--repair-funding-gaps` | 정산 달력에서 빠진 이벤트가 있는 달의 공식 REST 펀딩을 보완한다. 원본 응답과 SHA256을 저장해 중단·오프라인 재변환 때 재사용한다. 기존 관측과의 충돌은 덮어쓰지 않으며 API에도 없는 공백은 남긴다. `--normalize-only`와 병용 가능. 기본 비활성. |
| `--cache-incomplete` | 읽을 수 있는 가격·마크가격·펀딩·선택한 metrics를 `cache_observed`에 종목별로 저장하고 결측·오류를 보고한다. 일부 필드·종목·다운로드가 실패해도 나머지 관측을 저장한다. 재실행은 같은 입력의 종목별 체크포인트를 재사용한다. 기본 엄격 모드 및 기존 `cache_verified`는 유지한다. |
| `--all-symbols` | 월별·일별 `klines` 폴더 목록을 모두 페이지 순회해 USDT 심볼을 합친다. 상폐 심볼·일별 자료만 있는 신규 심볼도 탐색하며 Unicode 심볼을 허용한다. `--symbol`, `--symbols`와 상호 배타적이다. |
| `--asset-filter` | 아카이브 전용, 기본 `all`로 기존 동작 유지. `crypto`는 snapshot의 `quoteAsset=USDT`, `contractType=PERPETUAL`, `underlyingType=COIN`과 명확하게 불일치하는 상품을 다운로드·캐시 변환 전에 제외한다. snapshot에 없는 과거 심볼이나 분류 필드가 빠진 심볼은 미분류로 유지한다. `TRADING` 여부로 거르지 않는다. 비어 있는 snapshot으로는 필터를 실행하지 않으며 필요하면 출처가 있는 `--instruments-json`을 지정한다. |
| `--data-group` | 아카이브 전용. `core`는 가격·마크가격·펀딩만 다운로드하고 metrics 없는 캐시를 생성한다. `metrics`는 metrics ZIP만 받고 캐시는 생성·변경하지 않는다. `all`은 둘 다 검증하고 metrics 포함 캐시를 생성한다. 명시하면 `--with-metrics`보다 우선한다. 생략하면 기존대로 `--with-metrics` 지정 시 전체, 미지정 시 core를 처리한다. |
| `--symbol`, `--symbols` | 전체 대신 특정 종목만 수집할 때 기존 선택 옵션을 재사용한다. |
| `--interval` | 기본 `1h`. 원하는 주기 파일을 직접 받으며 1분봉 전체를 먼저 받을 필요가 없다. 다른 주기는 다른 수집 폴더를 사용한다. |
| `--end` | 생략하면 BTC의 가장 최근 공개 월별 펀딩 파일 다음 달 1일을 종료 경계로 사용한다. 실시간 자료까지 받은 것으로 가정하지 않는다. |
| `--plan-only` | 원본 ZIP을 받지 않고 `inventory.json`, `report.json`에 목록·ZIP 총 바이트를 기록한다. 기존 파일을 포함한 전체 원본 크기이며 풀린 CSV·캐시·임시 공간은 별도다. |
| `--download-only` | 체크섬을 통과한 원본 ZIP까지만 저장하며 백테스트 캐시는 게시하지 않는다. `--plan-only`와 동시에 사용할 수 없다. |
| `--workers` | 목록 조회·다운로드 및 공식 일별 봉 복구의 동시 작업 수. 기본 4, 범위 1\~32. 종목별 데이터 병합·검증·Parquet 저장은 순차 처리한다. |
| `--pause-seconds` | REST 기본 0.15초, 아카이브 기본 0초. 명시한 대기는 유지한다. 아카이브에서도 HTTP 429/5xx 재시도·백오프는 계속 적용한다. |
| `--refresh-archives` | 생략 시 보관한 CHECKSUM·파일 크기·SHA256이 일치하면 네트워크 다운로드를 생략한다. 지정하면 원격 CHECKSUM을 다시 조회해 수정된 아카이브도 확인한다. |
| `--reuse-inventory` | 저장한 종목·봉 주기·기간의 목록을 재사용하고 원격 목록 조회를 생략한다. `--data-group` 생략 시 기존 metrics 모드 일치를 요구한다. 명시하면 저장된 목록에서 해당 그룹만 처리할 수 있다. `metrics`·`all`은 metrics 포함 목록이 필요하다. `--end` 생략 시 저장한 종료일을 고정하므로 새 기간·새 심볼을 자동 추가하지 않는다. |
| `--max-cache-memory-mb` | 공통 wide 캐시 조립의 추정 메모리 상한. 기본 2048 MiB. 시간축 길이 × 검증 가능 종목 수 × 8바이트 × 4로 보수적으로 추정하며 초과 시 원본을 보존하고 캐시를 게시하지 않는다. 실제 최대 메모리를 보장하는 측정값은 아니다. |

원본은 `<out-dir>/archives/data/futures/um/...`에 공식 경로를 유지해 ZIP과 `.CHECKSUM`으로
보존한다. 월별 가격·마크가격 파일이 있으면 같은 달의 일별 파일과 중복 수집하지 않고,
월별 파일이 없는 달은 일별 파일을 사용한다. 펀딩은 월별, metrics는 일별 파일을 받는다.
공식 목록에서 확인된 객체만 요청하며 다운로드 중인 임시 파일을 완료 파일로 취급하지 않는다.
같은 명령을 반복하면 검증된 원본을 재사용하고 변환을 다시 수행한다. 프로세스 강제 종료로
남은 `.download-*.part` 파일은 완료 ZIP으로 인식하지 않는다.
목록 조사까지 반복하지 않고 같은 범위를 재개하려면 원래 명령 뒤에 `--reuse-inventory`를
붙인다. 최초 인벤토리가 없거나 이전 목록 조사가 실패했다면 이 옵션은 사용할 수 없다.
구 버전 인벤토리에 `with_metrics`가 없으면 실제 metrics 객체 포함 여부로 해당 모드를 확인한다.
신규 `inventory.json`(schema v2)은 파일 목록과 `instrument_snapshot`, 정규화 JSON의
`instrument_snapshot_sha256`을 한 번의 원자적 교체로 함께 저장한다. 재개 시 snapshot 해시를
검사하고 목록 안의 계약 정보를 사용한다. 별도 `instruments_snapshot.json`은 목록 저장 후 쓰는
조회용 사본이므로, 이 사본 저장 전에 중단되어도 이전 계약 정보를 새 목록에 섞어 사용하지 않는다.
구 버전 목록은 기존처럼 별도 snapshot 파일을 사용하며, 이미 과거에 혼합된 상태인지는 자동으로
판별할 수 없다. 목록 조회가 실패하면 `report.json`에 실패 종목을 기록하고 이전 목록·계약
정보는 덮어쓰지 않는다. 이전에 성공한 목록이 있으면 이를 재개할 수 있고, 최초 목록 조사부터
실패했다면 `--reuse-inventory` 없이 다시 조사해야 한다.
`--reuse-inventory`는 저장한 계약 정보를 재사용해, 나중에 거래소 목록에서 사라진 종목 때문에
분리 수집 전후의 과거 계약 구간이 달라지지 않게 한다. 저장한 snapshot이
없거나 유효하지 않으면 현재 API 정보로 조용히 교체하지 않는다. 캐시 생성 또는 `crypto`
분류가 필요한 실행은 중단한다. 자산 필터가 `all`인 원본 전용 실행(`--download-only`,
`--data-group metrics`)과 목록 확인(`--plan-only`)은 계약 정보 없이도 재개할 수 있으며,
보고서의 `instrument_snapshot_error`에 사유를 기록한다. 출처가 있는
`--instruments-json`으로 이번 실행의 계약 정보를 명시적으로 보완할 수 있다. 이 override는
저장한 snapshot을 덮어쓰지 않으므로 수동 보완을 계속 사용할 때는 같은 옵션을 유지한다.
새 범위에서 기존 캐시의 종목이 빠지는 경우 목록·계약 정보 저장 및 다운로드 전에
`failed_universe_change`로 거부한다. `core`·`metrics`·`all`, `--plan-only`, `--download-only`에도
같은 사전 검사를 적용해, 거절된 실행이 재개 범위를 좁혀 덮어쓰지 않게 한다. 계약 정보를
확인할 수 있는 경우 캐시 생성 가능 종목을 비교하고, 계약 정보 없는 원본 전용 실행에서는
선택한 종목 범위를 비교한다. 보고서에 `failure_phase=preflight`와 기존 목록·계약 정보·캐시
보존 여부를 기록하며, 기존 명령으로 재개할 수 있다. 캐시 게시 직전에도 실제 변환 결과의
종목 누락을 다시 확인한다. 의도적으로 더 좁은 종목 집합을 만들 때는 별도 수집 폴더를 사용한다.
가격 자료를 먼저 받고 metrics를 미루려면 `--data-group core`를 사용한다. 명시적인 그룹으로
신규 목록을 만들 때는 metrics 파일 목록까지 조사해 `inventory.json`에 보존하지만, 선택하지 않은
그룹의 ZIP은 다운로드하지 않는다. 나중에 같은 명령의 그룹을 `all`로 바꾸고
`--reuse-inventory`를 붙이면 기존 가격 ZIP을 검증·재사용하고 빠진 metrics만 추가 다운로드한 뒤
전체 캐시를 재생성한다. metrics 원본만 따로 받고 싶으면 `--data-group metrics`를 사용한다.
metrics 단독 실행은 정상 완료 시 `downloaded`이며, 기존 캐시·manifest를 그대로 유지한다.
그 후 캐시에 통합할 때 `--data-group all --reuse-inventory`를 실행한다.
`--download-only`는 어떤 그룹에서도 캐시 게시를 생략한다.
예전 명령으로 만든 목록에 metrics 자체가 없다면 metrics 포함 그룹으로 재사용할 수 없다.
같은 시작·종료일로 `--reuse-inventory` 없이 `--data-group all`을 실행해 목록을 다시 조사해야 하며,
이 경우에도 검증된 기존 원본 ZIP은 재사용한다. 종료일은 이전 `inventory.json`의
`end_exclusive`를 `--end`로 지정해 기간이 의도치 않게 늘어나지 않도록 한다.
원본 수집 범위를 유지하면서 최근 누락 구간 이전까지만 캐시를 만들려면
`--reuse-inventory --cache-end 2026-10-28`처럼 지정한다. 이 예시는 UTC 2026-10-27까지 포함한다.
`report.json`과 게시된 캐시의 `manifest.json`에는 `download_start_inclusive`,
`download_end_exclusive`와 `cache_start_inclusive`, `cache_end_exclusive`를 별도로 기록한다.
캐시 종료 이전의 가격·마크가격·펀딩 누락은 여전히 검증 실패이며 자동 보간하거나 제외하지 않는다.
기존 캐시의 종목이 사라지는 종료일은 기존 유니버스 축소 방지 규칙에 따라 거부한다.
`--plan-only`, `--download-only`, `--data-group metrics`는 기존처럼 캐시를 게시하지 않는다.
이미 다운로드를 마쳤다면 다음처럼 다운로드 단계를 생략할 수 있다. `--reuse-inventory`는 자동 적용된다.

```powershell
py scripts/binance_futures_collector_v2.py --source archive --all-symbols --asset-filter crypto --data-group core --interval 1h --start 2020-01-01 --out-dir data/futures/binance/archive_universe/1h --normalize-only --cache-end 2026-10-28
```

저장한 인벤토리와 동일한 원본 종목·시작일·종료일을 사용해야 하며 종료일을 생략하면 저장된 값을 사용한다.
원본 ZIP 및 공식 `.CHECKSUM`이 모두 있어야 한다. 필요한 파일이 없거나 손상되면 해당 종목의
`conversion_failures`에 기록하고 새 캐시를 게시하지 않는다. 복구하려면 `--normalize-only`를 빼고
`--reuse-inventory`를 붙여 일반 다운로드·검증 경로를 실행한다.
metrics를 포함하면 첫 봉에 필요한 직전 5분 관측의 전날 파일도 검사한다.
캐시 밖의 기간·비활성 종목·제외된 데이터 그룹은 검사하지 않는다. 목록 JSON 읽기,
필요한 ZIP의 해시 검사·CSV 변환·가격 및 펀딩 누락 검증·Parquet 저장 시간은 여전히 든다.
보고서의 `download_skipped=true`, `verified_files`로 이 모드와 검사한 ZIP 수를 확인한다.
게시 manifest의 `archive_sha256`에는 이 실행에서 실제 검증·사용한 ZIP만 기록한다.

# 미완성 관측 캐시 저장 및 나중에 복구

전체 종목 검증을 기다리지 않고 읽을 수 있는 데이터를 먼저 저장하려면:

```powershell
py scripts/binance_futures_collector_v2.py --source archive --all-symbols --asset-filter crypto --data-group core --start 2020-01-01 --out-dir data/futures/binance/archive_universe/1h --normalize-only --cache-end 2026-10-28 --cache-incomplete
```

나중에 같은 명령에 `--repair-candle-gaps`를 추가하면 체크포인트의 가격·마크 공백에 대해서만
공식 일별 ZIP을 조회한다. 이미 복구한 봉은 남고 복구하지 못한 봉도 결측으로 저장된다.
기존 보충 ZIP에도 남아 있는 공백을 다시 시도할 때는 원격 목록·CHECKSUM을 갱신하므로
나중에 공식 일별 파일이 수정된 경우에도 잔여 공백을 복구할 수 있다.
펀딩 누락·잘못된 정산 달력·미확인 계약 생애를 가격 보충으로 해결한 것으로 처리하지 않는다.
펀딩 원본이나 계약정보를 수정한 뒤 재실행하면 입력이 바뀐 종목만 원본에서 다시 변환한다.

출력은 다음과 같다.

- `cache_observed/symbols/<심볼>/`: 원자적으로 게시하는 종목별 Parquet·체크포인트 manifest.
  읽은 필드와 오류가 종목마다 남으므로 중간 중단 후에도 완료된 종목을 다시 변환하지 않는다.
  이 폴더는 재개용이며 백테스트 입력으로 직접 지정하지 않는다.
- `cache_observed/wide/`: 기존 v2 형식의 필드별 wide Parquet·`instruments.json`·`manifest.json`.
  `source_cache_dir`에는 이 폴더를 지정한다. 종목별 자료를 모아 만든 별도 사본이므로 디스크 공간은
  체크포인트와 wide 출력에 모두 필요하다. 한 번에 한 필드만 조립한다.
- `wide/manifest.json.quality_intervals`: 시장별 필드·원인·시작(포함)·종료(제외)·누락 수.
  `symbols_detail`에는 ZIP 읽기 오류·검증한 원본 해시·일별 복구 출처도 저장한다.
- `report.json`: `cached_complete` 또는 `cached_incomplete`, 저장 종목·재사용 종목·재변환 종목과
  미해결 품질 구간이 있는 종목을 기록한다. `cached_incomplete`는 캐시 저장 성공 상태이며 종료코드는 0이다.

미완성 관측 모드의 `quality_summary`는 report와 wide manifest에 함께 저장한다.
`stored_symbols`, `complete_symbols`, `data_issue_symbols`, `lifecycle_unverified_symbols`는
저장 전체·경고 없음·생애 확인 후 자료 경고 있음·계약 생애 미확인 종목 수다. 뒤의 세 집단은
서로 겹치지 않는다. `reasons`는 원인별 종목 수·구간 수·관측 수를 집계하며 원인별 종목 수는
서로 겹칠 수 있다. 이 모드의 `conversion_failures`에는 생애가 확인된 자료 경고 종목만 넣고,
계약정보가 확인되지 않은 경우에는 기존 `unresolved_instruments`와 별도로 집계한다.

생애 미확인 종목은 어떤 날짜에 관측이 있어야 하는지 확정할 수 없으므로 요청 전 기간을
`missing_candles`·`missing_funding`·`missing_metrics` 또는 `unexpected_funding`으로 세지 않는다.
관측값·읽기 오류·잘못된 숫자 등의 검증은 보존하고 `tradable=false`와 전 기간의
`unresolved_lifecycle` 표시를 유지한다. 기본값은 계속 차단이며, 위 넘바 전용 연구 옵션으로만
관측 구간 사용을 허용한다. 경고 감소가 공식 거래 가능 판정으로 바뀌는 것은 아니다.
누락 표시가 없어도 첫 관측 봉과 마지막 관측 봉 사이의 공백에는 공식 일별 ZIP 보충을 적용한다.
저장된 `candle_repairs.json` 보충은 체크포인트를 원본에서 다시 읽을 때도 오프라인으로 재사용한다.
REST 보충과 관측 구간 밖 날짜 요청은 하지 않는다. 적용된 보충이 없으면 체크포인트를 다시 쓰지 않는다.
구 버전 체크포인트는 원본 ZIP을 다시 읽지 않고 manifest만 원자적으로 갱신할 수 있으며,
이 경우 기존 Parquet 바이트와 복구값을 그대로 보존한다.

정상 데이터가 없으면 해당 필드는 NaN으로 저장하고 원인을 남긴다. 날짜를 삭제하거나 펀딩을
0으로 채우지 않는다. 계약정보 미확인 종목도 관측값을 저장하지만 `tradable=false` 및
`unresolved_lifecycle`로 표시하고 기본 백테스트 사용을 막는다. 계약 경계상 요청 기간에 비활성인
종목은 기존처럼 제외한다. 중복 타임스탬프는 임의로 하나를 선택하지 않고 해당 봉을 비운 뒤
읽기 오류를 기록한다. 잘못된 숫자·OHLCV 관계도 품질 오류로 남는다.

재개 시 원본 목록의 key·크기, ZIP/CHECKSUM의 로컬 크기·수정시각, 계약정보·펀딩 설정·기간을
지문으로 비교하고 체크포인트 Parquet의 SHA256을 검사한다. 같으면 원본 ZIP의 전체 해시 검사와
CSV 재파싱을 생략한다. 이 경로는 원본 내용이 크기·수정시각을 유지한 채 외부에서 변조되지 않았다는
전제로 재사용하며, 원본은 최초 변환 때 공식 체크섬으로 검증한다. wide 파일은 종목 체크포인트에서
다시 조립하므로 이 I/O 시간은 남는다. 캐시 기간·입력 설정이 바뀌거나 체크포인트가 손상되면 재변환한다.
`--max-cache-memory-mb`를 넘으면 종목별 저장은 보존하고 `cached_symbols_only`로 종료한다.
이때 기존 wide 캐시는 유지되므로 최신 결과로 혼동하지 말고 보고서 상태를 확인해야 한다.

공통 `run_backtest_v2` 실행 경로는 선택한 종목·실행 기간에 필요한 품질 구간만 검사한다.
Numba/Freqtrade 선물은 가격·마크·펀딩, VectorBT는 가격을 검사하며 다른 종목이나 실행 기간
밖의 공백 때문에 전체 실행을 막지 않는다. 재개용 종목 체크포인트를 직접 지정하면 거부한다.
단일 실행·그리드·WF의 벤치마크는 공통 `resolve_benchmark_curve_v2`를 거쳐 실제 벤치마크
캐시·종목·실행 기간·가격 필드의 품질도 검사한다. 가격만 쓰는 벤치마크는 마크·펀딩 오류 때문에
막지 않으며 별도 `benchmark_source_cache_dir` 및 `benchmark_price_column`을 반영한다.
미완성 관측 캐시의 벤치마크 가격에 내부 결측·잘못된 값이 있으면 비교 지표를 계산하지 않는다.
계약 경계에 따른 상장 전·종료 후 구간의 기존 공통기간 정렬 동작은 유지한다.
이 검사는 실행 필드에 대한 것으로, 피처 워밍업 기간이나 추가 metrics의 품질은 보고서를 별도로
확인해야 한다. 엔진 내부 함수를 직접 호출하는 경로는 이 공통 사전 검사를 거치지 않는다.

기존 `cache_verified`는 이 옵션으로 변경하지 않는다. 옵션을 생략한 엄격 실행은 기존처럼 모든
정규화 대상이 검증을 통과해야 `cache_verified`를 게시한다.

월별 ZIP이 존재하더라도 내부 날짜가 누락될 수 있다. 공식 일별 자료와 같은 주기의 REST로 누락 봉을 보충하려면:

```powershell
py scripts/binance_futures_collector_v2.py --source archive --all-symbols --asset-filter crypto --data-group core --interval 1h --start 2020-01-01 --out-dir data/futures/binance/archive_universe/1h --normalize-only --cache-end 2026-10-28 --repair-candle-gaps
```

보충 ZIP은 같은 `archives/data/futures/um/daily/...`에 보관하고, 크기와 공식 CHECKSUM으로
검증한다. 원래 월별 ZIP 및 고정 `inventory.json`·snapshot·`downloads.json`은 바꾸지 않으며,
별도 `candle_repairs.json`에 일별 보충 파일의 크기·해시를 원자적으로 기록한다.
보충 기록은 캐시 게시가 실패하거나 이후 작업이 중단돼도 완료된 다운로드를 재사용하게 한다.
이 기록은 수집 메타데이터이며 새 전략·실행 스크립트가 아니다. 일별 파일과 월별 파일의
중복 봉 값이 다르면 오류이고, 일별 파일에서는 원래 없던 타임스탬프만 추가한다.
일별 파일 보충 후에도 공백이 있으면 같은 봉 주기의 공식 REST 관측을 아래 방식으로 보완한다.
그 후에도 누락·중복·잘못된 값이 있으면 기존처럼 해당 종목이 실패하며
새 공통 캐시를 게시하지 않는다. `symbols_detail.<심볼>.candle_repairs`에는 복구한 봉의
시각·수·원본 key·SHA256이 남고, `archive_sha256`에도 사용한 일별 원본을 포함한다.
이 옵션은 정규화 때만 동작하므로 `--plan-only`·`--download-only`·metrics 전용 단계에서는
일별 보충을 수행하지 않는다. 첫 실행은 원격 요청과 다운로드로 시간이 추가될 수 있다.
`--cache-incomplete`에서는 날짜별로 복구를 격리한다. 어떤 날짜의 기존 봉이 잘못됐거나 일별
자료와 충돌하면 그 날짜의 오류를 `candle_repairs`에 기록하고 다른 날짜는 계속 처리한다.
같은 날의 기존 값을 조용히 덮어쓰지 않으며 복구하지 못한 품질 구간은 그대로 남는다.
옵션을 생략한 엄격 모드의 전체 검증·게시 규칙은 유지한다.

일별 복구의 목록 조회·CHECKSUM 확인·ZIP 다운로드에도 기존 `--workers`를 적용한다.
`--workers 1`은 순차 실행이며 기본은 4, 최대는 32다. 미완성 캐시에서는 현재 종목의 거래가격·
마크가격 복구 요청을 함께 준비하고, 정상 봉 검사를 통과한 날짜만 병렬 요청한다.
실제 동시 수는 해당 종목에 필요한 파일 수에 따라 설정값보다 적을 수 있다. 여러 종목의
월별 원본 파싱·DataFrame 병합·캐시 저장을 동시에 실행하는 방식은 아니다.
워커마다 HTTP 세션을 따로 만들고 재사용하며, 등록된 future는 최대 `workers × 2`개로 제한한다.
같은 key의 중복 요청은 하나로 합치고, 완료된 보충 파일의 메타데이터는 메인 스레드만
`candle_repairs.json`에 원자적으로 기록한다. 종료 시 세션을 닫는다.
중단하면 아직 시작하지 않은 요청은 취소하고, 진행 중인 HTTP 요청을 정리한 뒤 완료된 ZIP의
보충 이력을 저장한다. 네트워크 타임아웃·재시도 중이면 종료에 시간이 걸릴 수 있다.
재개는 기존 명령에 원하는 `--workers 4` 또는 `--workers 8`을 붙여 실행한다.

앞부분의 자료가 없는 기간을 연구에서 제외하려면 기존 정규화 명령에
`--cache-incomplete --exclude-incomplete-prefix`를 지정한다. 새 전용 실행기는 없다.
기존 복구 기록에 원본 간 가격 충돌이 남아 있으면 `conflicting_candles`로 계속 차단한다.
충돌한 시각이 없는 과거 기록은 해당 UTC 날짜의 사용 가능 구간을 보수적으로 차단한다.
종목마다 가격 OHLCV와 마크가격이 함께 관측되는 첫 구간부터 사용하며, 두 종류의 앞부분
공백이 겹치면 둘 다 끝나는 시각을 사용 시작일로 기록한다. 이후에 나타나는 공백을 건너뛰어
가장 좋은 연속 구간을 고르는 방식은 아니다. 잘못된 값은 시작 후에도 오류로 남는다.

재상장·거래 재개 이후부터 연구하려면 기존 `--instruments-json` snapshot의 해당 종목에
`research_start_time_utc`, `research_start_source`를 추가한다. 예:

```json
{"research_start_time_utc": "2022-09-27T02:30:00Z", "research_start_source": "https://www.binance.com/en/support/announcement/detail/adabdfbc53344094808a7bea464f101b"}
```

이 값은 공식 상장일 override인 `trading_start_time_utc`와 별개다. 출처가 필요하고 기록된
거래 시작보다 앞설 수 없다. 봉 주기에 맞춰 올림하므로 위 예시의 1시간봉은 03:00부터 사용한다.
해당 시작일 이전의 구계약과 관측값을 같은 연구 포지션으로 이어붙이지 않는다. 데이터가 있다는
것만으로 거래 재개를 추측하지 않으며, 계약 기간 미확인 종목을 이 옵션으로 정상 판정하지 않는다.

`cache_observed/symbols`의 Parquet·품질 기록은 원래 관측 그대로 보존한다. 공통 `wide` 캐시만
사용 시작일 이전을 `NaN`, `tradable`을 false로 게시하고, 원래 상장 정보와 함께 별도의
`instruments.json.records.<시장>.data_start_inclusive`를 저장한다. 사용 가능한 관측이 없으면
null이고 해당 종목은 편입되지 않는다. `excluded_prefixes`에 제외 범위·봉 수를 남기고,
`observation_quality_summary`는 제외 전 품질, `quality_summary`는 연구용 뷰에서 남은 품질이다.
원래 품질 구간은 종목별 manifest에서 다시 확인할 수 있다. 옵션을 생략하면 원본 관측으로
공통 캐시를 다시 만들 수 있다. 연구 시작 정보만 바뀌어도 월별 ZIP을 다시 파싱하지 않는다.

계약 기간 미확인 종목은 예외적으로 공용 캐시에서도 실제 관측값 전체를 보존한다. 해당 종목을
통째로 `NaN`으로 가리지 않고, 공동 가격 관측 범위를 별도 기록해 메모리상의 사용 구간을
제한한다. 원래 계약 기간 미확인 표시는 남기므로 기본 백테스트의 거부 정책은 유지된다.

v2 피처 계산은 사용 시작 전 입력·중간 조건을 가리고, 보유 상태가 그 이전에 만들어져 이어지지
않게 한다. 유니버스와 비중 생성도 같은 사용 구간을 적용하며, `__cache_eligible__`는 이를 위한
예약 내부 이름이다. Numba 선물 엔진은 기존의 미편입 구간 현금 유지 처리를 재사용한다.
이 정책은 포트폴리오 전체의 평가 시작일을 변경하지 않는다. 수익률 평가 구간은 기존
`trim_start_mode`·`trim_start_timestamp` 설정을 사용한다. Freqtrade의 모든 실행 종목과 직전
워밍업 봉에 완전한 가격이 있어야 하는 기존 제약은 유지하므로, 서로 다른 시작일을 포함한
다종목 전체 기간은 Numba 경로를 사용하거나 Freqtrade의 공통 유효 구간을 선택한다.

남은 거래가격 공백은 `/fapi/v1/klines`, 마크가격 공백은 `/fapi/v1/markPriceKlines`로 조회한다.
요청은 UTC 고정 경계의 최대 499봉 구간으로 묶고, 확인된 거래 기간과 캐시 종료일 안으로 제한한다.
응답이 가득 차도 그 구간의 최대 봉 수를 넘지 않으므로, 공백을 건너뛰는 커서 추측이나
봉마다 한 번씩 호출하는 방식이 필요 없다. `--interval`과 같은 주기의 OHLCV만 사용하고,
종가 시각까지 검사해 미완성·중복·역순·범위 밖·잘못된 가격을 거부한다.
거래가격 거래량은 실측값이며 마크 응답의 volume 필드는 거래가격 거래량으로 사용하지 않는다.
REST 요청은 메인 스레드에서 순차 처리하며 시작 사이를 최소 0.15초(`--pause-seconds`가 더 크면 그 값)로 둔다.
`--workers`를 늘려 REST 요청을 동시에 늘리지는 않는다. 기존 HTTP 재시도·백오프는 재사용한다.

원본 응답은 `candle_rest_repairs/<심볼>/<데이터종류>/response-<SHA256>.json`에 보존하고,
조회 구간별 JSON 영수증에 심볼·봉 주기·endpoint·실제 요청·조회 시각·응답 SHA256을 기록한다.
응답마다 저장하므로 종목 캐시 게시 전에 중단돼도 완료된 응답을 재사용한다. 영수증이 갱신돼도
이전 캐시에서 참조하는 원본 응답 파일은 유지한다. 완전한 응답은 명시적 복구 실행에서도 재사용하고,
미완성·빈 응답 또는 기존 값과 충돌하는 응답은 명시적 복구 때 재조회할 수 있다.
옵션이 없으면 원격 조회를 하지 않으며, 저장된 응답의 식별 정보와 SHA256이 잘못되면 오류다.

기존 봉과 겹치는 실제 OHLCV를 대조하고 값이 다르면 덮어쓰지 않는다. 미완성 캐시에서는
오류 날짜를 남기고 다른 날짜의 보완을 계속하며, 일별 자료에서 충돌한 날짜를 REST로 덮어
경고를 숨기지 않는다. API가 반환하지 않는 시각은 그대로 누락이다. 계약 기간 미확인 종목에는
추측한 거래 기간으로 REST 요청을 보내지 않는다. 이 보충은 `candle_repairs`의 `source_file`,
`request_file`, `sha256`, `dataset`, `interval`, `restored_bars`, `timestamps_utc`로 추적한다.
`report.json.candle_rest_repair_files`는 이번 실행에서 사용한 REST 응답 파일 수다. 일별 ZIP 파일 수는 포함하지 않는다.

펀딩 원본이 부족하면 같은 수집기의 **`--repair-funding-gaps`**로 공식 REST 정산 관측을
보완한다. 아카이브 모드 전용이며 `--normalize-only`와 함께 쓸 수 있다. 기본값은 비활성이다.

```powershell
py scripts/binance_futures_collector_v2.py --source archive --all-symbols --asset-filter crypto --data-group core --start 2020-01-01 --out-dir data/futures/binance/archive_universe/1h --normalize-only --cache-end 2026-10-28 --cache-incomplete --repair-funding-gaps
```

정산 달력상 빠진 이벤트가 있는 달만 `/fapi/v1/fundingRate`로 조회한다. 쿼리는 종목의 유효
구간과 한 UTC 월 안으로 제한하고, 시간 정렬의 기존 60초 미만 허용오차를 위해 양쪽 경계에
60초를 더해 요청한다. 결과는 원래 구간으로 자른다. 한 달의 시간별 정산은 1,000건 미만이므로
응답이 1,000건이면 완전성을 확인할 수 없어 거부한다. 여러 달의 보완은 순차 처리하고,
요청 시작 사이를 최소 0.65초(`--pause-seconds`가 더 크면 그 값)로 둔다. 펀딩 조회의 공식
500회/5분/IP 한도를 고려한 것으로, 다른 프로세스와 공유하는 전체 IP 한도를 예약하는 것은 아니다.
`--workers`는 기존 ZIP 목록·다운로드·캔들 복구용이며 펀딩 REST 요청 수를 늘리지 않는다.

`funding_repairs/<심볼>/`에 쿼리 범위·출처·조회 시각·원본 응답·응답 SHA256을 담은 JSON
영수증과, 응답 SHA256으로 이름 붙인 원본 JSON을 저장한다. 영수증을 원자적으로 게시하므로
중단 후 이미 필요한 이벤트가 있는 응답을 재사용한다. 원본 JSON은 재조회 후에도 보존한다.
월별 ZIP·고정 inventory·snapshot·`downloads.json`은 바꾸지 않는다. 이미 받은 응답은 옵션을
생략한 오프라인 재변환에서도 재사용한다. 미완성/빈 응답이나 기존 관측과 충돌하는 응답을
원격에서 다시 확인하려면 `--repair-funding-gaps`를 명시해 재실행한다.

같은 정산 시각의 기존 값과 REST 값이 다르면 그 달의 보완을 적용하지 않는다. 중복·잘못된
숫자·다른 종목·범위 밖·시간 정렬 불가 응답도 거부한다. 관측된 시각만 추가하고 기존 값을
덮어쓰거나 빈 정산을 0으로 만들지 않는다. API도 반환하지 않는 공백은 경고로 남는다.
`--cache-incomplete`는 다른 달을 계속 보완하고, 엄격 모드는 미해결 정산이 있으면 기존
캐시를 유지한다. 계약 생애나 정산 달력이 미확인인 경우 임의의 과거 일정으로 REST를 요청하지 않는다.
복구한 시각·수·원본 파일·SHA256과 실패 이유는 `symbols_detail.<심볼>.funding_repairs`,
이번 실행에서 사용한 응답 파일 수는 `report.json.funding_repair_files`에 기록한다.

명시한 공통/종목별 정산 달력은 CSV 행의 간격 표기보다 우선한다. 간격 변경 경계의 행에
이전 간격이 적혀 있어도, 실제 정산 시각과 값이 명시한 달력에 맞으면 통과한다. 예상 밖 정산과
실제 누락 검증은 유지한다. 기존 `--funding-schedules-json`의 종목별 `funding_schedule`을
사용할 수 있으며, SOL의 기존 연구 설정 `configs/grid_sol_futures_sma_long_60m_20_v2.json`에는
확인된 2022년 11월 일정이 있다. 다종목 전체에 SOL 일정을 공통 적용하지 않는다.
설정을 생략하면 CSV의 간격 표기를 바탕으로 일정을 생성하되, 아래 공식 규칙으로 확인할 수 있는
1→4시간 전환만 유효 경계를 보정한다. API의 빈 응답만 보고 달력을 추측하지 않는다.

Binance는 [2026-01-02 12:00 UTC부터 적용한 공식 규칙](https://www.binance.com/en/support/announcement/detail/e4445d0389ce4defa6009021fcf6ee46)에서
1시간 정산의 펀딩률 절댓값이 16회 연속 0.025% 이하이면 4시간 정산으로 복귀하도록 정했다.
수집기는 연속된 실제 16회 관측과 직전 기준 초과 관측(또는 관측으로 확인된 1시간 구간의 시작)을
확인하고, 마지막 1시간 정산 다음 시각부터 4시간 달력을 적용한다. 규칙 시행 시각에 충족한
경우도 허용한다. 예를 들어 마지막 시간별 정산이 04:00이면 경계는 05:00이고 다음 정산은
08:00이다. 첫 CSV 행이나 캐시 시작을 임의의 카운터 초기화로 보지 않는다. 새 달력에서 빠진
08:00 등은 계속 실제 누락으로 남기며, 다른 시기의 정책이나 다른 간격 변경에 이 규칙을 확장하지 않는다.

근거가 부족한 간격 증가 경계의 공백은 `unverified_funding_transition`으로 기록한다.
이것은 정산이 없었다는 확인이나 정상 판정이 아니며, 해당 구간의 선물 백테스트는 차단된다.
예상 정산 자체가 불확실하므로 이 경계만을 대상으로 REST 복구 요청을 반복하지 않는다.
확실한 달력 안의 `missing_funding`은 기존 REST 복구 대상이다.
`funding_archive_row_schedule`은 원래 CSV 표기 일정을, `funding_calendar_evidence`는 적용한 규칙·출처·
관측/전환 시각을, `funding_transition_uncertainties`는 미확정 범위를 보존한다.
`funding_calendar_version: 2`로 처리 버전을 남긴다. 이전 관측 캐시는 저장된 일정과 실제 펀딩값으로
재검증하므로 월별 ZIP을 다시 파싱하지 않는다. 일정 메타데이터 갱신은 펀딩 관측값을 변경하지 않는다.
REST로 이전에 빠진 실제 관측을 보완하면 전환 근거도 다시 평가한다. 이미 확인한 전환 근거는
캐시 범위가 짧아져 이전 관측을 읽을 수 없더라도 보존한다. 관측값을 덮어써 근거를 만드는 방식은 사용하지 않는다.

확인된 다종목 수집용 일정은 `configs/binance_futures_funding_schedules_v2.json`에 둔다.
현재는 기존 SOL 연구에서 검증한 8→4→2→8시간 일정만 포함하며, 첫 8시간 구간은 아카이브의
SOL 시작일인 2020-09-14를 포함한다. 다른 종목의 일정을 SOL과 같다고 가정하지 않는다.
변경 근거는 [바이낸스 SOL 정산 빈도 공지](https://www.binance.com/en/support/announcement/detail/e8be17e1e544418490e86723d84759f0),
기존 연구 config와 공식 `/fapi/v1/fundingRate`의 실제 정산 이력이다. 2시간·8시간 전환 시각은
실제 API 이력과 일치하는 기존 명시 일정을 사용하며, 해당 공지가 모든 전환을 명시한 것은 아니다.

현재 수집 폴더의 `instruments_reviewed_v2.json`은 고정 `instruments_snapshot.json`을 복사해
출처가 확인된 `trading_start_time_utc`·`trading_start_source`만 보정한 입력 사본이다.
`review`에 원본 스냅샷 파일·SHA256·검토 시각·적용한 보정을 기록한다. 공식 개장 시각은
[SKL 2020-12-08 07:00 UTC](https://www.binance.com/en/support/announcement/detail/61a763cd2fba47e7b5fc912057fb58f9),
[GTC 2021-06-11 03:30 UTC](https://www.binance.com/en/support/announcement/detail/c1a900363bd04ffd94032322f10de8ab),
[1000PEPE 2023-05-05 16:30 UTC](https://www.binance.com/en/support/announcement/detail/41993e3389654713946bcb6b9b032eaf),
[1000FLOKI 2023-05-06 16:30 UTC](https://www.binance.com/en/support/announcement/detail/cb89820730db4065b1d406350f6c0d9d)다.
기존 규칙대로 개장 후 첫 완전한 봉부터 포함한다. 원본 `onboardDate`·고정 inventory·snapshot을
덮어쓰지 않으며 첫 관측값만 보고 다른 종목의 개장일을 자동으로 바꾸지 않는다.

아래 명령은 저장한 보완 자료를 오프라인으로 재사용해 보정과 분류를 적용한다.

```powershell
$d = 'data/futures/binance/archive_universe/1h'
py scripts/binance_futures_collector_v2.py --source archive --all-symbols --asset-filter crypto --data-group core --start 2020-01-01 --out-dir $d --normalize-only --cache-end 2026-10-28 --cache-incomplete --instruments-json "$d/instruments_reviewed_v2.json" --funding-schedules-json configs/binance_futures_funding_schedules_v2.json
```

이 메타데이터를 계속 사용하려면 재개 시에도 두 입력 옵션을 유지한다. 사용한 명시 메타데이터
입력의 절대 경로·SHA256은 `report.json.metadata_inputs`와 wide manifest에 기록한다.
생애가 확인된 다른 종목의 실제 가격·펀딩 공백은 이 보정으로 숨기지 않는다.

보고서의 `data_group`, `files`, `zip_bytes`는 이번 실행 대상을 표시하며,
`deferred_files`, `deferred_zip_bytes`는 자산 필터를 통과했지만 이번 그룹에서는 미룬 자료다.
이미 수집한 metrics ZIP도 core 실행에서 삭제하지 않는다. core 캐시에는 metrics 필드가 없으므로
그 필드를 사용하는 전략은 metrics를 통합한 뒤 실행해야 한다.
`--asset-filter crypto`와 `--reuse-inventory`를 함께 쓰면 저장된 전체 목록에서 이번 실행의
다운로드·변환 대상만 좁힌다. `inventory.json`은 필터 전 목록을 유지하며, 신규 조사에서도
원격 파일 목록은 전체를 보존한다. 따라서 목록 조회 횟수를 줄이는 옵션은 아니다.
이미 받은 제외 상품의 ZIP도 삭제하지 않는다. 재개할 때도 같은 필터 옵션을 지정해야 한다.
`report.json`에는 필터 적용 후 `files`, `zip_bytes`, `selected_symbols`, 제외 사유가 있는
`excluded_symbols`, `excluded_files`, `excluded_zip_bytes`, 유지한 `unclassified_symbols`를 기록한다.
분류에 쓰는 현재 snapshot은 완전한 과거 상품 변경 이력이 아니므로, 심볼이 다른 유형으로
재사용된 경우 과거 코인 계약까지 제외할 수 있다. 이런 경우에는 해당 기간의 출처 있는
snapshot을 제공하거나 `all`로 원본을 수집해야 한다. 미확인 과거 계약은 원본 수집을 유지해도
계약 생애 정보가 보완되기 전까지 검증 캐시에서는 제외되고 최종 상태가 `partial`일 수 있다.
`--refresh-archives`로 원본을 교체하면 이전 캐시 manifest가 기록한 원본 해시와 달라질 수 있다.
이때 새 변환이 실패하면 이전 변환 캐시는 유지되지만 원본 버전까지 되돌리는 기능은 아니다.

다운로드 워커는 각자 독립 HTTP 세션을 만들고 여러 파일에 걸쳐 연결을 재사용한다.
ZIP 본문 전송 중 연결 끊김·시간 초과·청크/디코딩 오류는 불완전 임시 파일을 제거한 뒤
같은 파일을 처음부터 최대 3회 시도한다. 재시도 대기는 0.5초, 1초이며, 매번 전체 크기·SHA256을
검증한 후에만 완료 파일로 교체한다. 체크섬 불일치·HTTP 404·디스크 오류는 이 본문 재시도에
포함하지 않는다. 기존 HTTP 상태/연결 재시도와는 별도이고, 계속 실패하면 기존처럼 파일별
실패를 기록하며 새 캐시는 게시하지 않는다.
대기 중 작업은 최대 `workers × 2`개만 등록하고, 완료할 때 다음 작업을 공급한다.
체크섬 확인·스트리밍 SHA256·완료 파일 교체 규칙은 유지한다. 진행 개수는 증분 집계하며,
`report.json`의 `downloading` 상태에는 완료 개수·신규/재사용 개수·마지막 갱신 시각을
약 15초마다 저장한다. 콘솔의 `processed/s`는 재사용 파일을 포함한 처리 속도이므로
처음 받은 구간을 건너뛰는 동안 실제 신규 다운로드 속도보다 높게 나타날 수 있다.
보고서·목록·CHECKSUM의 원자적 파일 교체가 일시적인 접근 거부/파일 잠금으로 실패하면
최대 6회 시도하며 총 대기는 최대 2.5초다. 계속 잠겨 있으면 오류를 알리고, 디스크 부족 같은
다른 I/O 오류를 재시도로 숨기지 않는다. 기존 메타데이터는 교체 성공 전까지 보존한다.

저장 경로는 실제 링크를 해석한 뒤 수집 폴더 내부인지 검사한다. Windows에서 병렬로
부모 폴더가 생성되는 순간 `resolve()`가 자식에만 `\\?\` 접두사를 남기는 경우에는,
비교할 때만 일반 드라이브·UNC 경로의 동등한 표기를 맞춘다. 실제 파일 경로는 바꾸지 않고,
다른 드라이브·공유·형제 폴더·외부로 향하는 디렉터리 junction은 계속 거부한다.

현재 `exchangeInfo`만으로 원본 대상을 줄이지 않는다. 같은 심볼이 재상장되거나 다른
기초자산에 재사용된 경우에도 과거 원본 수집 자체가 빠지지 않도록 요청 기간의 아카이브를
유지한다. 다만 캐시 변환에는 현재 스냅샷 또는 출처 있는 `--instruments-json`의 유효 거래기간이
필요하다. 심볼 폴더는 완전한 계약 ID/상장 이력이 아니며, USDT 이름만으로 암호화폐인지
주식·지수 등 다른 기초자산인지 확정하지 않는다. `underlying_type`을 포함한 계약 정보와
시점별 유니버스 검증이 별도로 필요하다.

확인되지 않은 계약은 `report.json.unresolved_instruments`에 사유를 남기고 원본만 보존한다.
실제 개장 시각을 공식 공지 등으로 확인했다면 기존 `--instruments-json`의 해당 심볼 레코드에
`trading_start_time_utc`와 `trading_start_source`를 함께 지정할 수 있다. 예를 들어:

```json
{"trading_start_time_utc": "2023-05-05T16:30:00Z", "trading_start_source": "https://www.binance.com/en/square/post/492070"}
```

위 필드는 기존 exchangeInfo 형식 심볼 레코드에 추가하는 항목이며 독립 snapshot 전체를
대체하는 JSON이 아니다. 실제 개장 시각은 봉 경계로 올림하므로 1시간봉은 위 예시에서
17:00 UTC부터 거래 가능하다. 출력의 `exchange_onboard_time_utc`는 원래 `onboardDate`를,
`onboard_time_utc`·`trading_start_source`는 적용한 개장 시각·출처를 보존한다.
재사용하는 고정 snapshot은 자동 수정하지 않으므로 이후 실행에도 같은 sourced snapshot을
`--instruments-json`으로 지정해야 한다. 출처가 없으면 override를 거부하고, 첫 관측 봉만 보고
거래 시작을 추측해 앞부분을 자동 삭제하지 않는다. 이 경계 처리는 기존 REST 다종목에도 적용된다.
스냅샷 기준 요청 기간과 겹치지 않는 계약은 `inactive_symbols`로 기록하고 정규화에서 제외한다.
이 경우도 이전 계약 이력이 복원됐다는 뜻이 아니다. 유효 거래기간 안의 가격·마크·펀딩 누락,
중복·잘못된 값은 `conversion_failures`로 기록한다. 정규화 대상 중 하나라도 실패하면
이전 공통 캐시를 유지한다. 계약 정보가 미확인인 종목은 검증된 부분집합 캐시에 포함하지 않으며,
부분집합임을 manifest에 명시한다. 자동으로 생존편향이 제거됐다고 간주하지 않는다.

검증된 공통 캐시는 **`<out-dir>/cache_verified`**다. 기존 피처·전략·백테스트의
`source_cache_dir`에는 이 하위 폴더를 지정한다. 필드별 wide Parquet, sparse `funding_rate`,
불리언 `tradable`, `instruments.json`, `manifest.json`을 저장한다. 실제 상폐 자동 정산은
여전히 미구현이다. `--mark-gap-policy 1m-open`은 아카이브 모드에서 거부한다.
명시적인 `--repair-candle-gaps`만 같은 주기의 공식 REST 실측 OHLC를 보충할 수 있고,
1분봉 시가 대체나 보간으로 마크 공백을 숨기지 않는다.

펀딩 일정은 명시한 공통/종목별 설정이 우선한다. 설정이 없으면 공식 펀딩 CSV의
`funding_interval_hours` 필드가 바뀌는 시각을 보존하고, 위 공식 규칙으로 입증되는 전환만
유효 경계를 조정한다. 기존 정산 달력 검증을 통과해야 엄격 캐시에 포함한다. 정산 공백의
길이로 간격을 추측하지 않는다. 입증되지 않은 경계나 정산 누락은 변환 실패로 기록하며,
관측 캐시에서는 구간별 품질 경고와 백테스트 차단을 유지한다. 생성한 종목별 일정은
`instruments.json.records.<시장>.funding_schedule`에 저장한다. 백테스트 contract 설정으로
자동 전달되지는 않으므로 앞서 설명한 엔진별 설정 연결이 필요하다.

`inventory.json`은 계획, `downloads.json`은 다운로드 결과·원본 SHA256,
`report.json`은 게시 결과다. `complete`는 검증 대상 변환 성공, `partial`은 미확인 계약을
제외한 캐시, `downloaded`는 원본 전용 완료다. 계획/다운로드 실패, 정규화 실패로 인한
`no_cache`, 메모리 예산 초과, `partial` 상태에서는 CLI 종료 코드 2를 반환한다. 이전 캐시가 남았다면
그 캐시를 이번 요청의 새 결과로 사용하지 않는다. `--end` 생략 때 실제 적용된 기간은
`inventory.json`에서 확인한다.

수집 폴더의 `.collector.lock`으로 같은 폴더의 중복 실행을 막는다. 강제 종료로 잠금이
남으면 수집 프로세스가 없는지 확인한 뒤 잠금 파일만 제거한다. 새 아카이브 캐시는
폴더 단위로 게시하고 교체 실패 시 이전 폴더를 복원한다. 전원/프로세스가 교체 순간 종료되면
`.cache_verified.previous-*` 복구 폴더가 남을 수 있다. 이것은 동시 읽기를 지원하는
트랜잭션은 아니므로 수집과 백테스트는 동시에 실행하지 않는다. 기존 REST 저장 경로의
파일별 교체 방식은 이 옵션 추가로 바뀌지 않는다.

`--interval`은 `1m`, `3m`, `5m`, `15m`, `30m`, `1h`를 지원하며 기본값은 `1h`다.
`--interval 5m`이면 `data/futures/binance/BTCUSDT/5m`에 별도로 저장한다.
시작·종료 시각은 선택한 봉 주기의 UTC 경계에 맞춰야 한다.
가격과 마크가격은 같은 봉 주기로 수집하지만 펀딩은 실제 정산 시각의 데이터로 유지한다.
수집기는 `mark_price.parquet`에 마크 시가를, `mark_high_price.parquet`와
`mark_low_price.parquet`에 같은 주기의 실제 마크 고가·저가를 저장한다.
Numba의 기존 `numba_futures.liquidation_model: "mark_ohlc"`에서 봉중 청산 판정에 사용한다.
`mark_open`과 기존 엔진의 기본 동작은 바꾸지 않는다. `1m-open`으로 시가만 복구한 봉의
고저가는 `NaN`으로 남으며, 다른 주기의 고저가나 거래가격 고저가로 대체하지 않는다.
아카이브 관측 캐시도 동일한 필드를 내보낸다. 기존 종목별 체크포인트의
`_mark_high`·`_mark_low`(기록된 공식 복구값 포함)를 공용 `wide`에 발행하므로,
같은 입력으로 `--normalize-only --cache-incomplete`를 재실행하면 ZIP 재해석 없이 추가된다.
기존 `--cache-end`, 메타데이터 입력, `--exclude-incomplete-prefix` 등 범위·정책 옵션은
동일하게 유지해야 한다. 결측은 그대로 남고 `mark_ohlc`는 거래 가능한 봉의 필수 고저가가
없으면 중단한다. 출처는 wide manifest의 `mark_extrema` 및 종목 체크포인트의
필드 해시·`candle_repairs`에 기록한다. 봉 안의 정확한 경로·청산 시각은 OHLC만으로 복원하지 못한다.
`--mark-gap-policy` 기본값은 `strict`이며 마크 봉 누락 시 누락 개수와 첫 시각을 표시하고 중단한다.
`1m-open`을 명시하면, 기존 마크 봉의 시가는 유지하고 누락된 각 시각에 대해서만
공식 `/fapi/v1/markPriceKlines?interval=1m`을 조회해 **같은 시각**의 실측 시가를 대체 값으로 사용한다.
해당 1분봉도 누락되거나 잘못된 값이면 저장 전에 중단한다. 직전 값 유지나 보간은 하지 않는다.
이 옵션은 1분보다 긴 봉에서만 사용할 수 있으며 가격 OHLC·거래량·펀딩 누락에는 적용하지 않는다.
전체 5분봉 OHLC를 복원하는 기능은 아니며, 공식 5분봉의 시가와 동일하다고 보장하지 않는다.
원본 마크 응답은 그대로 `raw/markPriceKlines.json`에 보존하고 추가 1분봉 응답은
`raw/markPriceKlines1mFallback.json`에 저장한다. 추가 조회가 없으면 빈 배열을 기록한다.
`manifest.json`의 `mark_gap_policy`, `mark_native_bars`, `mark_original_missing_bars`,
`mark_fallback_bars`, `mark_fallbacks`에 대체 개수·UTC 시각·값·출처를 남긴다.
`mark_bars`와 `mark_missing_bars`는 대체 후 최종 캐시 기준이다. 원본 응답별 SHA-256도 기록한다.
BTC의 2023-11-10 UTC 03:40·03:45·03:50·03:55·04:00은 공식 5분봉이 없지만
같은 시각의 1분봉은 확인됐다. 2020-01-19와 2020-12-17의 일부 누락 시각은
1분봉도 없으므로 위 예시는 마지막 해당 구간 다음 날인 `2020-12-18`부터 요청한다.
이 날짜는 CLI 기본값이 아니며 백테스트 평가 시작일도 자동으로 바꾸지 않는다.
5분봉 백테스트는 해당 캐시와 `timeframe: "5m"`, 연율화 계수 `105120`을 사용하고,
시간 단위 파라미터도 5분봉 개수로 변환해야 한다. 기존 1시간봉 config를 그대로 쓰지 않는다.
`--symbol ETHUSDT`처럼 다른 USDT 무기한 선물도 지정할 수 있다.
`--start`는 포함, `--end`는 제외이며 모두 UTC 시각이다. 종료일을 생략하면
바이낸스 서버 시각의 당일 UTC 자정까지 완료된 봉을 수집한다.
예를 들어 `--start 2019-12-24 --end 2026-10-28`은 10월 27일 마지막 봉까지 받는다.
기본 정산 간격은 8시간이며 시장에 맞게 `--funding-interval-hours`로 지정한다.
기간 중 간격이 바뀌는 시장은 `--funding-schedule-json`으로 명시한 일정을 사용한다.
이 옵션은 일정 배열 JSON 또는 v2 그리드 config의
`backtest_spec_template.freqtrade.funding_schedule`을 읽으므로 같은 config를
수집과 백테스트에 함께 사용할 수 있다. 예:

```json
"funding_schedule": [
  {"start": "2020-09-15T00:00:00Z", "interval_hours": 8},
  {"start": "2022-11-09T20:00:00Z", "interval_hours": 4},
  {"start": "2022-11-10T06:00:00Z", "interval_hours": 2},
  {"start": "2022-11-18T08:00:00Z", "interval_hours": 8}
]
```

각 `start`는 그 일정이 적용되는 경계이며 다음 일정의 `start` 직전까지 유효하다.
첫 일정은 요청·평가 시작을 포함해야 하며, 시각은 중복 없이 오름차순이고
UTC 정시에 맞아야 한다. 경계 자체에 정산이 있을 필요는 없다. 실제 정산은 UTC 자정 기준
해당 간격의 배수 시각에만 발생한다. 예를 들어 1시간→4시간 변경을 05:00부터 적용하면
이전 구간의 04:00 정산은 유지하고 다음은 08:00이다. 배열을 생략하면 기존 고정 간격을 유지한다.
수집기는 일정을 `manifest.json`의 `funding_schedule`에 정규화해 기록하고,
백테스트는 config의 같은 일정을 사용한다. 여러 종목을 한 실행에 넣으면 이 일정이
공통 적용되므로 정산 일정이 다른 종목을 하나의 일정으로 혼합하지 않는다.

일정은 관측 공백에서 자동 추측하지 않는다. 수집기와 어댑터는 공통 검증 모듈
`lib/funding_schedule_v2.py`로 예상 정산 시각을 생성하며, 누락·예상 밖 정산을
오류로 처리한다. 결측을 0으로 채우거나 실제 정산을 고정 간격에 맞춰 버리지 않는다.
모든 정산은 실행 봉 시각에 있어야 하므로 2시간 정산을 건너뛰는 4시간봉 등은 거부한다.
요약의 `Funding Schedule Mode`는 `fixed` 또는 `segments`, `Funding Settlement Events`는
평가 구간에 포함된 예상 정산 시각 수다. 실제 포지션이 비용을 낸 횟수와는 다르다.

공개 API를 사용하며 키가 필요 없다. 가격·마크·펀딩을 전부 다운로드하고
누락·중복·가격 범위를 검증한 뒤, 요청한 전체 구간으로 캐시를 교체한다.
증분 병합 방식이 아니므로 짧은 구간을 지정하면 기존 긴 캐시도 그 구간으로 교체된다.
파일별 저장은 임시 파일에서 교체하며 manifest를 마지막에 기록한다.
전체 파일 묶음이 하나의 트랜잭션은 아니므로 수집기의 저장 단계와 백테스트를
동시에 실행하지 않는다. 수집기는 평가 시작일을 정하지 않으며, 평가 구간은
백테스트 config의 `trim_start_timestamp`로 지정한다.
