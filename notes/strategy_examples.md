# 백테스트 사례 및 검증 보고서

<a name="strategy-kr-stock"></a>

## 1. 국내 주식 · 업종 내 순위 모멘텀

### 1.1 전략 명세

| 항목 | 설정 |
| --- | --- |
| 기간 | 2016-01-04 ~ 2026-11-19 |
| 가격 데이터 | KRX 정규장 종가 · KRX 기준가 수정계수 반영 · 현금배당 재투자 총수익 가격 · 상장폐지 종목 포함 |
| 유니버스 | KOSPI 보통주 · 전월 평균 시가총액 상위 100개 |
| 업종 기준 | 전월 말 업종 분류 · 동일 업종 3종목 이상 |
| 신호 계산 | 일별 수익률의 업종 내 백분위 → 월평균 |
| 모멘텀 | 12개월 중 최근 3개월 제외 · 이전 9개월 월평균 점수 합산 |
| 종목 선정 | 신호 상위 5개 · 업종당 최대 2개 |
| 비중·재조정 | 종목별 20% 동일비중 · 월별 |
| 체결 제약 | 거래량 없는 날 주문 연기 · 상장폐지분 마지막 유효 가격 정산 |
| 비용 | 수수료 0.15% · 슬리피지 0.10% |
| 설정 | [16개 후보 그리드](../configs/stocks/grid_kr_stock_kospi_common_avgmcap100_indpct_g3_rank9_18_skip0123_top5_indcap2_kospi200_benchmark_v2.json) |

### 1.2 백테스트 성과

<table width="100%">
  <tr>
    <td width="50%" rowspan="10" valign="top"><a href="assets/kr_stock_case.png"><img src="assets/kr_stock_case.png" alt="국내 주식 전략과 KOSPI200 총수익지수의 성과 지수 및 낙폭" width="100%"></a></td>
    <th width="16%" align="left">지표</th><th width="17%" align="right">전략</th><th width="17%" align="right">KOSPI200 TR</th>
  </tr>
  <tr><td align="left" valign="top">누적수익률</td><td align="right" valign="top">2,369.08%</td><td align="right" valign="top">325.52%</td></tr>
  <tr><td align="left" valign="top">CAGR</td><td align="right" valign="top"><strong>35.37%</strong></td><td align="right" valign="top">14.66%</td></tr>
  <tr><td align="left" valign="top">MDD</td><td align="right" valign="top"><strong>-52.26%</strong></td><td align="right" valign="top">-47.35%</td></tr>
  <tr><td align="left" valign="top">연환산 변동성</td><td align="right" valign="top">30.49%</td><td align="right" valign="top">25.65%</td></tr>
  <tr><td align="left" valign="top">Sharpe</td><td align="right" valign="top">1.08</td><td align="right" valign="top">0.58</td></tr>
  <tr><td align="left" valign="top">Calmar</td><td align="right" valign="top">0.68</td><td align="right" valign="top">0.31</td></tr>
  <tr><td align="left" valign="top">정보비율(IR)</td><td align="right" valign="top">0.80</td><td align="right" valign="top">—</td></tr>
  <tr><td align="left" valign="top">최장 회복기간</td><td align="right" valign="top">651거래일</td><td align="right" valign="top">—</td></tr>
  <tr><td align="left" valign="top">순손익 집중</td><td align="right" valign="top">SK스퀘어·SK하이닉스·효성중공업 합계 64.4%</td><td align="right" valign="top">—</td></tr>
</table>

**지표 산출 기준:** 국내 주식·미국 ETF는 일봉 연 252개, BTC 현물은 1시간봉 연 8,760개 수익률 관측치로 CAGR·변동성·Sharpe·IR을 연환산했다. 전체 기간 성과와 Walk-Forward OOS에도 같은 연환산 계수를 사용한다. 동일 기간 비교표의 고정 설정·벤치마크는 비교 구간 첫 관측값을 기준으로 계산했고, Walk-Forward Rolling·Expanding은 초기자금을 기준으로 첫 봉 진입 비용까지 반영한 OOS 성과다. Sharpe는 무위험수익률을 뺀 초과수익 기준이며, 국내 주식·미국 ETF·BTC 현물은 원화 수익률이므로 원화 CD 91일물(한국은행 ECOS), 알트코인 선물은 USDT 수익률이므로 미국 3개월 국채(FRED DTB3)를 쓴다. IR은 벤치마크 대비 일별 초과수익의 평균을 표준편차로 나눠 연환산한 값이다. 국내 주식 가격은 현금배당을 재투자한 총수익 가격이고, 벤치마크 KOSPI200 TR은 2017-11-21부터 KODEX 200TR의 공식 지수값, 그 전은 시가총액 가중 시장 배당수익률을 KOSPI200에 더해 이은 근사다.

### 1.3 검증 · 동일 기간 비교

| 검증 | 설정·결과 |
| --- | --- |
| 후보군 | 모멘텀 9·12·15·18개월 × 최근 제외 0·1·2·3개월 = 16개 |
| SPA | 5,000회 재표집 · **p=0.0278** |
| PBO | 12개월 구간 10개 · 양방향 252개 조합 · **13.89%** |
| WF | IS 24개월 · STEP 12개월 · OOS 12개월, 8개 적용 구간 · Rolling / Expanding |
| WF OOS | 2018-01-04 ~ 2026-01-02 |

**동일 기간 성과 (2018-01-04 ~ 2026-01-02 · 1,962거래일 · 252거래일 연환산)**

| 방식 | CAGR | MDD | Sharpe |
| --- | ---: | ---: | ---: |
| 고정 설정: 12개월·3개월 제외 | 33.56% | -52.26% | 1.08 |
| WF Rolling | 22.03% | -63.50% | 0.75 |
| WF Expanding | 24.01% | -57.64% | 0.80 |
| KOSPI200 TR | 11.19% | -38.20% | 0.52 |

### 1.4 성과 요인 분석

고정 설정(12개월·3개월 제외)의 월별 보유 구간 131개(2016-01-04 ~ 2026-11-19)를 KOSPI 보통주 시가총액 가중 지수와 비교했다. 초과수익을 업종 배분과 종목 선택으로 나누고(Brinson–Fachler, 다기간은 Carino 연결), 수익률 기반 스타일 분석(Sharpe 1992)으로 어떤 스타일처럼 움직였는지 확인했다. 두 분석은 비용·배당 전 구간 수익률을 쓴다. 이 수익률은 연 34.7%이고 엔진 결과와의 구간 수익률 상관은 0.998이며, 비교 지수는 연 9.4%다.

**업종 배분 · 종목 선택 (누적 초과수익 대비 비중)**

| 효과 | 정의 | 비중 |
| --- | --- | ---: |
| 배분 | (wp−wb)(rb_s−Rb) | 4.6% |
| 선택 | wb(rp_s−rb_s) | 35.1% |
| 상호작용 | (wp−wb)(rp_s−rb_s) | 60.4% |

| 업종 기여 | 업종 (누적 초과수익 대비) |
| --- | --- |
| 상위 | 기타금융 17.1% · 일반서비스 14.5% · 운송·창고 11.1% · 운송장비·부품 10.7% · 유통 8.2% |
| 하위 | 기타제조 −1.3% · 보험 −0.2% |
| 전기·전자 | 평균 비중 17.3% (지수 34.1%) · 배분 −8.4% · 선택 +12.2% · 합계 3.4% |

**스타일 분석**

| 항목 | 결과 |
| --- | --- |
| 스타일 후보 | 대형(KOSPI 시가총액 상위 100, 시가총액 가중·동일 가중) · 소형(101위 이하) · KOSDAQ · 모멘텀(상위 100 중 12-1개월 수익률 상위 30, 동일 가중) · 현금 |
| 전체 기간 스타일 비중 | 모멘텀 100% |
| R² | 0.64 · 모멘텀 제외 시 0.50 (대형 시가총액 가중 57% · 대형 동일 가중 43%) |
| 스타일로 설명되지 않는 수익 | 연 24.7% (모멘텀 스타일 연 7.7%) |
| 36개월 이동 구간 | R² 0.36 ~ 0.72 · 2021~2022년에 끝나는 구간은 소형 45~58%, 그 밖은 모멘텀 70~100% |

- 업종 내 순위로 종목을 고르므로 종목 선택 효과가 클 것이라는 기대는 방향이 맞다. 업종 배분은 4.6%이고 나머지 95%는 보유 업종 안에서 고른 종목의 성과에서 나왔다. 다만 지수 비중 기준의 순수 선택 효과는 35%이고 가장 큰 몫은 상호작용 60%다. 5종목·업종당 최대 2개라 보유 업종을 지수보다 크게 들고, 그 업종에서 고른 종목이 업종 평균과 크게 달라서 상호작용이 커진다.
- 전기·전자를 지수의 절반만 보유해 배분에서 잃었고, 보유한 종목이 업종 평균보다 올라 선택에서 더 크게 벌었다.
- 수익률 움직임은 일반 모멘텀 스타일과 가장 비슷하지만(상관 0.80), 스타일로 설명되지 않는 수익이 연 24.7%다. 16개 후보에서 고른 설정의 표본 내 수치다.

업종은 KRX 대분류(KOSPI 27개)이며, 131개 구간 모두 이 분류에서도 업종당 보유 종목이 2개 이하다. 비용은 배분·선택에 나누지 않았고, 스타일 지수는 직접 만든 근사로 가치·성장 스타일은 포함하지 않았다.

---

<a name="strategy-us-etf"></a>

## 2. 미국 ETF · 1배 ETF 순위 모멘텀

### 2.1 전략 명세

| 항목 | 설정 |
| --- | --- |
| 기간 | 2012-05-01 ~ 2026-05-29 |
| 유니버스 | 미국 1배 ETF 17개(고정 목록): 섹터 12개(IYW·IYE·IYF·IYR·IYH·IYM·IYC·IYK·IDU·IYJ·IBB·IYZ), 국가·규모 3개(EEM·EWJ·IWM), 금·장기채(GLD·TLT) |
| 순위 신호 | 일별 ETF 간 수익률 순위 → 월평균 → 12개월 중 최근 1개월 제외한 11개월 합산 |
| 절대 모멘텀 | 126거래일 수익률 > 0% |
| 상승월 조건 | 최근 20개월 중 상승월 11개월 이상 |
| 추세 지속성 | 252거래일 상승일 비율의 전월 평균 · ETF 간 하위 10% 제외 |
| 변동성 필터 | 10일 실현변동성의 252일 자기 백분위 ≤ 97.5% |
| 종목·비중 | 조건 통과 상위 최대 2개 · 2개면 각 50%, 1개면 100% |
| 재조정·비용 | 선정 종목 변경 시 · 수수료 0.05% · 슬리피지 0% |
| 설정 | [1배 ETF 36개 후보 그리드](../configs/stocks/grid_us_etf_1x_sector17_rank_absmom_topn_spy_benchmark_v2.json) |

### 2.2 백테스트 성과

<table width="100%">
  <tr>
    <td width="50%" rowspan="9" valign="top"><a href="assets/us_etf_case.png"><img src="assets/us_etf_case.png" alt="미국 ETF 전략과 원화 환산 SPY의 성과 지수 및 낙폭" width="100%"></a></td>
    <th width="16%" align="left">지표</th><th width="17%" align="right">전략</th><th width="17%" align="right">원화 환산 SPY</th>
  </tr>
  <tr><td align="left" valign="top">누적수익률</td><td align="right" valign="top">1,442.80%</td><td align="right" valign="top">815.76%</td></tr>
  <tr><td align="left" valign="top">CAGR</td><td align="right" valign="top"><strong>21.50%</strong></td><td align="right" valign="top">17.08%</td></tr>
  <tr><td align="left" valign="top">MDD</td><td align="right" valign="top"><strong>-21.82%</strong></td><td align="right" valign="top">-29.62%</td></tr>
  <tr><td align="left" valign="top">연환산 변동성</td><td align="right" valign="top">17.72%</td><td align="right" valign="top">17.34%</td></tr>
  <tr><td align="left" valign="top">Sharpe</td><td align="right" valign="top">1.07</td><td align="right" valign="top">0.87</td></tr>
  <tr><td align="left" valign="top">Calmar</td><td align="right" valign="top">0.99</td><td align="right" valign="top">0.58</td></tr>
  <tr><td align="left" valign="top">정보비율(IR)</td><td align="right" valign="top">0.27</td><td align="right" valign="top">—</td></tr>
  <tr><td align="left" valign="top">최장 회복기간</td><td align="right" valign="top">301거래일</td><td align="right" valign="top">—</td></tr>
</table>

**비교 기준:** SPY 수정주가를 기존 환율로 원화 환산(VOO와 같은 S&P 500 추종) · SPY 보유 수익률에는 별도 거래 수수료 미반영.

### 2.3 검증 · 동일 기간 비교

| 검증 | 설정·결과 |
| --- | --- |
| 후보군 | 모멘텀 9·12·15개월 × 절대 모멘텀 63·126·252일 × 종목 수 1·2·3·5개 = 36개 (상승월·추세 조건 고정) |
| SPA | SPY 대비 초과수익 · 5,000회 재표집 · **p=0.2302** |
| PBO | SPY 대비 AIR · 24개월 구간·2개 앵커 · 양방향 40개 조합 · **7.50%** |
| WF | SPY 대비 AIR로 후보 선택 · IS 24개월(Rolling은 이동, Expanding은 시작 고정) · STEP/OOS 각 24개월 · 6개 적용 구간 |
| WF OOS | 2014-05-01 ~ 2026-04-30 |

SPA p값은 0.05를 넘어 SPY 대비 초과성과의 통계적 유의성은 확인되지 않았고, 36개 후보 중 정보비율이 양수인 후보는 18개다.

**동일 기간 성과 (2014-05-01 ~ 2026-04-30 · 3,018거래일 · 252거래일 연환산)**

| 방식 | CAGR | MDD | Sharpe |
| --- | ---: | ---: | ---: |
| 고정 설정: 12개월·절대 모멘텀 126일·2종목 | 22.46% | -21.82% | 1.10 |
| WF Rolling | 23.84% | -23.55% | 1.06 |
| WF Expanding | 19.10% | -24.82% | 0.88 |
| 원화 환산 SPY | 17.21% | -29.62% | 0.86 |

---

<a name="strategy-btc-spot"></a>

## 3. BTC 현물 · 이동평균·변동성 필터

### 3.1 전략 명세

| 항목 | 설정 |
| --- | --- |
| 기간 | 2019-09-25 03:00 ~ 2026-10-27 05:00 UTC |
| 유니버스·주기 | KRW-BTC · 1시간봉 |
| 추세 조건 | SMA 10시간 > SMA 120시간 |
| 변동성 측정 | 최근 240시간 로그수익률 표준편차 |
| 변동성 필터 | 최근 17,520시간(약 2년) 자기 분포의 95백분위 이하 |
| 비중 | 추세·변동성 조건 충족 시 BTC 100% · 미충족 시 현금 100% |
| 신호·체결 | 매시간 종가 기준 계산 · 다음 시간봉 시가 반영 |
| 비용 | 수수료 0.05% · 슬리피지 0% |
| 설정 | [SMA·변동성 27개 후보 그리드](../configs/grid_btc_sma_rv240_27_v2.json) |

### 3.2 백테스트 성과

<table width="100%">
  <tr>
    <td width="50%" rowspan="9" valign="top"><a href="assets/btc_spot_case.png"><img src="assets/btc_spot_case.png" alt="BTC 현물 전략과 BTC 보유의 성과 지수 및 낙폭" width="100%"></a></td>
    <th width="16%" align="left">지표</th><th width="17%" align="right">전략</th><th width="17%" align="right">BTC 보유</th>
  </tr>
  <tr><td align="left" valign="top">누적수익률</td><td align="right" valign="top">6,333.00%</td><td align="right" valign="top">924.93%</td></tr>
  <tr><td align="left" valign="top">CAGR</td><td align="right" valign="top"><strong>80.03%</strong></td><td align="right" valign="top">38.90%</td></tr>
  <tr><td align="left" valign="top">MDD</td><td align="right" valign="top"><strong>-35.78%</strong></td><td align="right" valign="top">-74.85%</td></tr>
  <tr><td align="left" valign="top">연환산 변동성</td><td align="right" valign="top">33.77%</td><td align="right" valign="top">53.38%</td></tr>
  <tr><td align="left" valign="top">Sharpe</td><td align="right" valign="top">1.84</td><td align="right" valign="top">0.84</td></tr>
  <tr><td align="left" valign="top">Calmar</td><td align="right" valign="top">2.24</td><td align="right" valign="top">0.52</td></tr>
  <tr><td align="left" valign="top">정보비율(IR)</td><td align="right" valign="top">0.42</td><td align="right" valign="top">—</td></tr>
  <tr><td align="left" valign="top">최장 회복기간</td><td align="right" valign="top">12,224시간</td><td align="right" valign="top">—</td></tr>
</table>

### 3.3 검증 · 동일 기간 비교

| 검증 | 설정·결과 |
| --- | --- |
| 후보군 | 단기 SMA 5·10·20시간 × 장기 SMA 60·120·240시간 × 변동성 기준 90·95·97.5백분위 = 27개 |
| SPA | Stationary bootstrap 3,000회 · **p=0.2627** |
| PBO | 6개월 구간·2개 앵커 · 양방향 4,356개 조합 · **32.99%** |
| WF | IS 24개월(Rolling은 이동, Expanding은 시작 고정) · STEP/OOS 각 12개월 · 5개 적용 구간 |
| WF OOS | 2021-09-25 03:00 ~ 2026-09-25 02:00 UTC |

**동일 기간 성과 (2021-09-25 ~ 2026-09-25 · 43,753시간봉)**

| 방식 | CAGR | MDD | Sharpe |
| --- | ---: | ---: | ---: |
| 고정 설정: SMA 10·120시간·95백분위 | 47.01% | -35.78% | 1.37 |
| WF Rolling | 35.53% | -36.28% | 1.10 |
| WF Expanding | 40.72% | -36.28% | 1.21 |
| BTC 보유 | 17.47% | -74.85% | 0.52 |

---

<a name="strategy-alt-futures"></a>

## 4. 알트코인 선물 · 거래대금×주간 수익률 롱·숏

### 4.1 전략 명세

| 항목 | 설정 |
| --- | --- |
| 기간·주기 | 2020-01-01 ~ 2026-10-27 UTC · 1시간봉 |
| 유니버스 | BTC 제외 바이낸스 USDT 무기한 선물 · 해당 시점의 가격·거래대금 데이터를 이용할 수 있는 종목 |
| 거래대금 신호 | 직전 완료된 UTC 일봉 7개의 USDT 거래대금 합계 |
| 수익률 신호 | 직전 완료된 UTC 일봉 종가 기준 7일 누적수익률 |
| 그룹 구성 | 두 지표를 각각 종목 간 3분위로 분할 → 교차 9개 그룹 |
| 조합 | 롱 9개 그룹 × 서로 다른 숏 8개 그룹 = 72개 |
| 목표 비중 | 롱 50% · 숏 50% · 방향별 종목 동일비중 · 빈 그룹 몫 현금 |
| 재조정 | 매주 월요일 00:00 UTC · 다음 재조정까지 체결 수량 유지 |
| 포지션 | 목표 총 명목노출 100% · 격리증거금 · 거래소 증거금 레버리지 2배 |
| 비용·위험 | 수수료 0.05% · 슬리피지 0.02% · 펀딩·마크가격 OHLC 강제청산 |

### 4.2 백테스트 성과

<table width="100%">
  <tr>
    <td width="50%" rowspan="8" valign="top"><a href="assets/alt_ls9_72_top5_index.png"><img src="assets/alt_ls9_72_top5_index.png" alt="상위 5개 롱숏 조합과 BTC 보유 성과·낙폭" width="100%"></a></td>
    <th width="18%" align="left">순위 · 롱 그룹</th><th width="8%" align="right">CAGR</th><th width="8%" align="right">MDD</th><th width="8%" align="right">변동성</th><th width="8%" align="right">Sharpe</th><th width="8%" align="right">IR(현금)</th><th width="8%" align="right">BTC 베타</th>
  </tr>
  <tr><td align="left" valign="top">1 · 하위 / 하위</td><td align="right" valign="top"><strong>40.88%</strong></td><td align="right" valign="top">-35.05%</td><td align="right" valign="top">29.23%</td><td align="right" valign="top">1.22</td><td align="right" valign="top">1.22</td><td align="right" valign="top">-0.04</td></tr>
  <tr><td align="left" valign="top">2 · 하위 / 중간</td><td align="right" valign="top">28.14%</td><td align="right" valign="top">-29.19%</td><td align="right" valign="top">25.13%</td><td align="right" valign="top">1.00</td><td align="right" valign="top">1.00</td><td align="right" valign="top">-0.04</td></tr>
  <tr><td align="left" valign="top">3 · 상위 / 상위</td><td align="right" valign="top">27.44%</td><td align="right" valign="top">-41.91%</td><td align="right" valign="top">28.39%</td><td align="right" valign="top">0.90</td><td align="right" valign="top">0.90</td><td align="right" valign="top">-0.02</td></tr>
  <tr><td align="left" valign="top">4 · 중간 / 상위</td><td align="right" valign="top">25.00%</td><td align="right" valign="top">-42.57%</td><td align="right" valign="top">28.94%</td><td align="right" valign="top">0.82</td><td align="right" valign="top">0.82</td><td align="right" valign="top">-0.04</td></tr>
  <tr><td align="left" valign="top">5 · 중간 / 하위</td><td align="right" valign="top">20.74%</td><td align="right" valign="top">-44.99%</td><td align="right" valign="top">27.05%</td><td align="right" valign="top">0.73</td><td align="right" valign="top">0.73</td><td align="right" valign="top">-0.02</td></tr>
  <tr><td align="left" valign="top">비교 · BTC 보유</td><td align="right" valign="top">42.55%</td><td align="right" valign="top">-77.24%</td><td align="right" valign="top">60.71%</td><td align="right" valign="top">0.84</td><td align="right" valign="top">—</td><td align="right" valign="top">—</td></tr>
  <tr><td colspan="7" align="left"><strong>1~5위 숏 그룹: 거래대금 상위 / 수익률 하위</strong></td></tr>
</table>

**벤치마크:** 롱·숏이 시장 방향을 상쇄하는 구조라 기준은 현금(미국 3개월 국채, FRED DTB3)이다. 현금 대비 IR은 무위험수익률을 뺀 Sharpe와 같은 정의이므로 두 열의 값이 같다. BTC 보유는 같은 기간 시장 비교용이며, BTC 베타는 1시간 수익률 기준 전략 수익률의 BTC 수익률에 대한 회귀계수다.

### 4.3 조합 평가 · 주요 특성

<table width="100%">
  <tr>
    <td width="50%" rowspan="8" valign="top"><a href="assets/alt_ls9_72_cagr_heatmap.png"><img src="assets/alt_ls9_72_cagr_heatmap.png" alt="72개 롱숏 조합의 CAGR" width="100%"></a></td>
    <th width="15%" align="left" valign="top">선정 방식</th>
    <td width="35%" valign="top">전체 기간 누적수익률 1위 조합(사후 선정) · 누적수익률 <strong>938.12%</strong></td>
  </tr>
  <tr><th align="left" valign="top">조합 분포</th><td valign="top">72개 중 누적수익률 양수 22개</td></tr>
  <tr><th align="left" valign="top">공통 숏 그룹</th><td valign="top">거래대금 상위·수익률 하위 숏을 쓴 8개 조합 모두 양수 · CAGR 8.18~40.88%</td></tr>
  <tr><th align="left" valign="top">연도별 특성</th><td valign="top">1위 조합 2021년 +219.25% · 2022년 +9.29% · 2025년 +6.89%</td></tr>
  <tr><th align="left" valign="top">유니버스 변화</th><td valign="top">실제 평균 보유 종목 수: 2020년 7.1개 → 2026년 115.1개</td></tr>
  <tr><th align="left" valign="top">수익 구성</th><td valign="top">초기자금 10,000 USDT · 롱 55,320.01 / 숏 38,491.71 USDT 순이익 기여</td></tr>
  <tr><th align="left" valign="top">종목 집중</th><td valign="top">DOGE·OMG가 전체 순이익의 13.57% · 상위 5종목 27.49%</td></tr>
  <tr><th align="left" valign="top">검증 범위</th><td valign="top">72개 전체 기간 비교 · 연도별 성과·종목 집중도 평가</td></tr>
</table>

**데이터·체결 기준:** 시점별 확보된 가격·거래 데이터를 사용하며, 결측·거래 종료·청산은 사전에 정의한 연구용 처리 규칙을 적용했다. 계약 조건에는 거래소 규칙 스냅샷을 사용했다.

---

**검증 지표:** [SPA·PBO·Walk-Forward 계산 규칙](config_reference_v2.md#vectorbt-spec)
