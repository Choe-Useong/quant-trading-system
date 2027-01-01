# 백테스트 사례 및 검증 보고서

<a name="strategy-kr-stock"></a>

## 1. 국내 대형주 · 업종 내 순위 모멘텀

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
| 설정 선정 | 16개 후보 중 전체 기간 Sharpe 1위 · 후보 CAGR 중간값 18.16% · KOSPI200 TR보다 CAGR이 높은 후보 15개 |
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

고정 설정(12개월·3개월 제외)의 KOSPI 대비 초과수익을 세 가지로 나눠 봤다. 업종 배분과 종목 선택(Brinson–Fachler), 표준 팩터 노출(Carhart 4팩터 회귀), 연도별 분포다. 모든 수익률은 현금배당을 재투자한 총수익 기준이다.

**업종 배분 · 종목 선택**

리밸런싱일 종가부터 다음 리밸런싱일 종가까지의 월별 보유 구간 131개(2016-01-04부터 2026-11-19까지)에서 전략과 KOSPI 보통주 시가총액 가중 지수를 비교했다.

- 비교 지수: 업종별 지수 비중과 수익률이 필요해 같은 종목 수익률로 지수를 직접 재현했다. 그래서 1.2의 KOSPI200 TR과 비교 대상이 다르다. 같은 구간에서 재현 지수와 공식 KOSPI 총수익지수의 연수익률 차이는 0.12%p다.
- 수익률 검증: 업종 분해용으로 다시 계산한 구간 수익률이 백테스트와 같은 포트폴리오인지 확인했다. 비용을 0으로 둔 백테스트와 구간별로 일치한다(상관 1.000, 구간 평균 차이 0.001%p).
- 비용: 비용 전 연 38.5%이고, 재현 지수는 연 11.8%다(252거래일 연환산). 1.2의 35.37%와의 차이 연 3.1%p가 수수료·슬리피지 몫이며, 이 비용은 배분·선택에 나누지 않았다.
- 효과 정의(아래 표): wp·wb는 전략·지수의 업종 비중, rp_s·rb_s는 전략·지수의 업종 수익률, Rb는 지수 전체 수익률이다. 여러 구간의 효과는 Carino 연결로 합산해 누적 초과수익(2,825%p)과 정확히 맞췄다.

| 효과 | 정의 | 누적 초과수익 대비 비중 |
| --- | --- | ---: |
| 배분 | (wp−wb)(rb_s−Rb) | 6.0% |
| 선택 | wb(rp_s−rb_s) | 33.5% |
| 상호작용 | (wp−wb)(rp_s−rb_s) | 60.5% |

| 업종 기여 | 업종 (누적 초과수익 대비) |
| --- | --- |
| 상위 | 기타금융 17.0% · 일반서비스 14.2% · 운송·창고 11.1% · 운송장비·부품 10.2% · 유통 7.9% |
| 하위 | 기타제조 −1.4% · 보험 −0.4% |
| 전기·전자 | 평균 비중 17.3% (지수 34.1%) · 배분 −8.3% · 선택 +11.1% · 합계 2.6% |

| 같은 그리드의 후보 | 비용 전 CAGR | 배분 | 선택 | 상호작용 |
| --- | ---: | ---: | ---: | ---: |
| 9개월·3개월 제외 | 26.6% | 2.5% | 53.3% | 44.2% |
| 12개월·2개월 제외 | 27.4% | −12.9% | 38.4% | 74.5% |
| **12개월·3개월 제외** | **38.5%** | **6.0%** | **33.5%** | **60.5%** |
| 15개월·3개월 제외 | 27.1% | −29.3% | 50.7% | 78.6% |
| 18개월·3개월 제외 | 20.4% | −39.2% | 25.2% | 114.0% |

- 업종 내 순위로 종목을 고르니 종목 선택 효과가 클 것이라고 기대했다. "업종 배분이 아니라 종목 수준"이라는 점에서는 기대가 맞다. 고정 설정에서 업종 배분은 6.0%이고 나머지 94%는 보유 업종 안에서 고른 종목의 성과다. 이웃 후보 4개에서도 배분은 2.5% 이하이거나 음수다.
- 다만 지수 비중 기준의 순수 선택 효과는 34%이고, 가장 큰 몫은 상호작용 61%다. 5종목·업종당 최대 2개라 보유 업종을 지수보다 크게 들고, 그 업종에서 고른 종목이 업종 평균과 크게 달라서 상호작용이 커진다. 선택과 상호작용을 어떻게 나누느냐는 보유 종목에 민감하다. 이웃 후보에서는 선택 25–53%, 상호작용 44–114%로 크게 달라지므로, 둘의 비율보다 둘을 합친 종목 수준 몫을 결론으로 읽는다.
- 기타금융은 2017-07 표준산업분류 개정 이후 지주회사를 포함한다. 이 전략의 기타금융 종목 수준 기여(선택+상호작용) 18.5%는 일반 지주회사 14.8%(SK스퀘어 7.4%, 다른 지주회사 두 곳 10.8%, 나머지 지주회사 다섯 곳 −3.4%), 금융지주·카드사 2.1%, 인프라 펀드 등 두 종목 1.6%로 이뤄진다.
- 전기·전자는 지수의 절반만 들어 배분에서 잃었지만(−8.3%), 보유 종목이 업종 평균보다 올라 선택에서 더 벌었다(+11.1%). 이 업종의 종목 수준 기여 10.9%는 대형 전력기기 종목 하나 12.3%, SK하이닉스 6.2%, 나머지 여덟 종목 −7.6%로 이뤄진다. 나머지에 포함된 효성중공업은 보유 기간(2025-09–2026-05)에 업종 평균보다 덜 올라 −4.2%다.
- 1.2의 순손익 집중은 원화 손익이라 운용 자산이 커진 2025–2026년 보유분의 비중이 크다. 여기서는 구간마다 업종 평균 대비 초과수익으로 재므로 종목 순위가 1.2와 다르다.

**연도별 분해** (연도 안 구간 효과의 단순 합, %p)

| 연도 | 전략 | 재현 지수 | 배분 | 선택 | 상호작용 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2016 | −2.3% | 7.6% | −10.3 | −1.6 | 4.7 |
| 2017 | 57.7% | 24.1% | 8.1 | 7.3 | 9.9 |
| 2018 | −11.1% | −17.9% | −3.3 | −0.4 | 12.2 |
| 2019 | −8.9% | 10.6% | −9.6 | −6.7 | −2.7 |
| 2020 | 40.6% | 38.5% | 0.5 | 3.6 | −1.2 |
| 2021 | 58.5% | 2.9% | 12.0 | 0.9 | 34.9 |
| 2022 | −20.7% | −23.4% | 2.7 | 0.1 | 1.0 |
| 2023 | 51.0% | 21.5% | 0.5 | 10.4 | 19.6 |
| 2024 | 76.1% | −8.2% | 2.0 | 53.1 | 14.5 |
| 2025 | 196.2% | 83.4% | −3.7 | 19.7 | 44.0 |
| 2026 (11-19까지) | 81.6% | 20.8% | 12.2 | 11.1 | 18.7 |

지수보다 뒤진 해는 2016·2019년이고, 두 해 모두 배분에서 약 10%p를 잃었다. 초과수익은 2021년(상호작용 35%p), 2024년(선택 53%p), 2025년(상호작용 44%p)에 몰려 있고, 아래 4팩터 알파도 2024–2025년에 크게 기댄다.

**4팩터 회귀**

KOSPI 보통주로 직접 만든 Carhart 4팩터에 월별 전략 초과수익을 회귀했다.

- 팩터: 시장 MKT, 규모 SMB, 가치 HML(자본총계/시가총액), 모멘텀 UMD(12-2개월). 매월 시가총액 2분위 × 특성 3분위(30/70%)로 나누고 시가총액 가중으로 만들었다. SMB·HML을 만드는 B/M 정렬에서는 금융업과 리츠를 뺀다(아래).
- 금융업 제외: HML·SMB의 B/M 정렬에서 은행·보험·증권·금융지주와 리츠를 제외한다. 처음에는 재무 원천에 금융업 값이 없어 빠졌고, 2016년부터 일관되게 채울 방법이 없어 Fama–French(1992)를 근거로 제외 규칙을 정했다. 금융사의 높은 레버리지는 비금융사와 의미가 다르다는 이유다. 반대로 Barber–Lyon(1997)은 금융사에서도 규모·B/M 관계가 비슷하다고 보고했다. 은행이 많이 포함되는 상업용 가치 지수와는 구성이 다르다. 일반 지주회사는 금융업이 아니므로 포함한다. 제외 종목은 팩터 유니버스 시가총액의 7–16%(2026-10 정렬 기준 81종목, 8.7%)이고, 시장 팩터에는 모두 포함한다.
- 전략 수익률: 비용·배당 포함 엔진 수익률에서 CD 91일물 금리를 뺐다.
- 관측: 2016-05부터 2026-11까지 127개월이다. SMB·HML이 재무자료 때문에 2016-05부터 시작한다.
- 표준오차: Newey-West, 시차 4.

| 항목 | 계수 | t값 |
| --- | ---: | ---: |
| 알파 (연, 산술) | 20.6% | 2.41 |
| MKT | 0.91 | 9.70 |
| SMB | 0.01 | 0.09 |
| HML | 0.05 | 0.21 |
| UMD | 0.30 | 1.32 |
| R² | 0.49 | — |
| 시장 타이밍 포함 알파 (Henriksson–Merton) | 22.2% | 1.72 |
| 타이밍 계수 γ (상승장 β 0.89 · 하락장 β 0.94) | −0.06 | −0.21 |

- 시장 노출(0.91)만 뚜렷하다. 모멘텀 계수는 0.30이지만 t값이 1.32로 유의하지 않고, 규모·가치 계수는 0에 가깝다. 네 팩터로 설명되지 않는 알파는 연 20.6%(t 2.41)다.
- 시장 타이밍 항을 넣으면 알파는 22.2%로 비슷하지만 t값이 1.72로 낮아진다. 상승장과 하락장의 시장 노출이 비슷해서 시장 타이밍으로 번 수익은 아니다.
- 알파는 최근 몇 해에 기댄다. 2025년을 빼면 연 16.7%(t 1.98), 2024–2025년을 빼면 11.0%(t 1.36)이고, 2023년까지만 보면 5.8%(t 0.72)다.
- 알파는 소수 종목에도 기댄다. 1.2의 순손익 상위 세 종목을 유니버스에서 빼고 다시 돌리면(빈자리는 다음 순위 종목) CAGR 25.6%, 알파 14.6%(t 1.73)다.
- 이 알파는 16개 후보 중 고른 설정의 값이다. 후보 선택에 따른 위험은 1.3의 SPA·PBO 결과를 함께 봐야 한다.

자체 스타일 지수로 한 수익률 기반 스타일 분석(Sharpe 1992)에서도 전략은 모멘텀 지수와 가장 비슷하게 움직였다(비중 100%, R² 0.63). 다만 그 모멘텀 지수는 같은 시가총액 상위 100 종목에서 만든 것이라 이 결과는 거의 당연하다. 남은 수익(연 25.1%)도 검정하지 않은 표본 내 값이라, 결론은 위 회귀를 기준으로 한다.

업종은 월말 시점의 KRX 대분류 배정(KOSPI 27개)을 쓴다. 131개 구간 모두 이 분류에서도 업종당 보유 종목이 2개 이하다. 상장폐지 종목은 배당 이력이 일부만 있어 배당이 덜 반영됐을 수 있다.

---

<a name="strategy-kr-small"></a>

## 2. 국내 소형주 · 가치·이익 증가·주식 수 결합

### 2.1 전략 명세

| 항목 | 설정 |
| --- | --- |
| 기간 | 2018-01-02 ~ 2026-12-28 |
| 가격 데이터 | KRX 정규장 종가 · 현금배당 재투자 총수익 가격 · 상장폐지 종목 포함 |
| 유니버스 | 20일 평균 거래대금 1억원 이상인 KOSPI·KOSDAQ 보통주 중 시가총액 하위 70% · 금융업 제외 · 세 지표가 모두 있는 종목(월평균 약 1,026개) |
| 재무 시점 | 공시 접수일 다음 거래일부터 사용 |
| 점수 | 가치·이익 증가의 종목 간 백분위와 주식 수 변화 3단계(1% 넘게 감소·유지·1% 넘게 증가)를 같은 가중치로 합산 |
| 종목·비중 | 점수 상위 30개 · 동일비중 · 월별 재조정 |
| 신호·체결 | 전월 마지막 거래일까지의 정보 · 매월 첫 거래일 종가 체결 |
| 체결 제약 | 거래량 없는 날 주문 연기 · 상장폐지분 마지막 유효 가격 정산 |
| 비용 | 편도 0.50% (수수료 0.15% · 슬리피지 0.35%) |
| 설정 | [12개 후보 그리드](../configs/stocks/grid_kr_stock_small70_value_earngrowth_sharechange_top20_30_50_kospi200_benchmark_v2.json) |

### 2.2 지표 선별 · 크기별 정렬

20일 평균 거래대금 1억원 이상인 KOSPI·KOSDAQ 보통주(스팩 제외)를 매월 말 시가총액으로 나눈 뒤(상위 10% 대형, 다음 20% 중형, 하위 70% 소형), 같은 크기 안에서 지표별 5개 묶음으로 다시 나눠 동일비중 수익률을 비교했다. 주식 수 변화만 감소·유지·증가 3개 묶음이고, 가치와 이익 증가에서는 금융업을 뺐다. 1등급은 좋을 것으로 미리 정한 쪽이다.

합격 기준은 계산 전에 정했고, 크기 3개 × 지표 5개 = 15칸에서 네 가지를 모두 넘어야 한다.

- 1등급과 마지막 등급의 차이가 t 2.6 이상 (Newey-West 시차 3)
- 이 차이가 2018~2022년과 2023년 이후 모두 양수
- 등급 순서와 수익률의 순위상관이 -0.7 이하
- 1등급이 같은 크기 전체 평균보다 높음

소형주 결과 (2018-01 ~ 2026-12 · 비용 전 · 월평균 수익률×12)

| 지표 | 정의 | 1등급 | 마지막 등급 | 차이 | t값 | 판정 |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| 이익 증가 | (분기 영업이익 − 1년 전 같은 분기) / 시가총액 | 16.2% | 2.9% | 13.3%p | 6.24 | 사용 |
| 가치 | 최근 4개 분기 영업이익 / 시가총액 | 14.9% | -3.2% | 18.1%p | 5.21 | 사용 |
| 주식 수 변화 | 유통주식수의 전년 대비 변화 (감소가 좋음) | 14.0% | 2.3% | 11.8%p | 4.65 | 사용 |
| 모멘텀 | 12개월 중 최근 1개월 제외 수익률 | 3.3% | 1.6% | 1.7%p | 0.46 | 제외 |
| 단기 반전 | 최근 21거래일 수익률 (하락이 좋음) | 1.7% | 1.4% | 0.3%p | 0.06 | 제외 |

소형주 전체 평균은 7.3%다. 제외한 두 지표는 양 끝보다 가운데 묶음의 수익률이 높았다(10.0~12.6%). 대형·중형에서는 다섯 지표 모두 기준을 넘지 못했다(t값 최대 1.60). 정렬은 별도 연구 코드로, 2.3의 백테스트는 2.1의 설정 파일로 계산했다.

### 2.3 백테스트 성과

<a href="assets/kr_small_case.png"><img src="assets/kr_small_case.png" alt="소형주 전략, 소형주 전체, KOSPI200 총수익지수의 성과 지수 및 낙폭" width="100%"></a>

| 지표 | 전략 | 소형주 전체 동일비중 | KOSPI200 TR |
| --- | ---: | ---: | ---: |
| 누적수익률 | 306.40% | 47.03% | 191.69% |
| CAGR | **17.38%** | 4.50% | 13.02% |
| MDD | **-43.87%** | -48.60% | -50.56% |
| 연환산 변동성 | 23.65% | 23.42% | 28.34% |
| Sharpe | 0.70 | 0.21 | 0.49 |
| Calmar | 0.40 | 0.09 | 0.26 |
| 정보비율(IR, KOSPI200 TR 대비) | 0.11 | -0.40 | — |
| 최장 회복기간 | 300거래일 | 549거래일 | — |
| 2018~2022년 CAGR | 22.6% | 9.2% | 0.1% |
| 2023~2026년 CAGR | 11.1% | -1.1% | 31.8% |

- 소형주 전체는 같은 유니버스를 모두 사서 같은 비용을 낸 결과다. 전략은 2018년을 뺀 모든 해에 이보다 높았다.
- 2023년 이후 네 해 중 세 해에 KOSPI200 TR보다 낮았고, 2025년(27.2% 대 94.8%)과 2026년(-2.3% 대 32.2%)의 차이가 컸다.
- 순이익은 여러 종목에 나뉜다. 거래한 475종목 중 상위 1종목이 7.8%, 상위 5종목이 32.0%다.

**비용과 규모**

| 편도 비용 | 0% | 0.5% (기준) | 1% |
| --- | ---: | ---: | ---: |
| CAGR | 22.04% | 17.38% | 12.93% |

- 매달 평균 29%의 종목이 바뀐다. 편도 비용이 1%면 KOSPI200 TR(13.02%)과 같은 수준이 된다.
- 고른 종목의 시가총액 중간값은 1,230억원, 20일 평균 거래대금 중간값은 5.5억원이고 하위 25%는 2.6억원 이하다(주문 크기에 따른 가격 충격 미반영).

### 2.4 검증 · 동일 기간 비교

| 검증 | 설정·결과 |
| --- | --- |
| 후보군 | 지표 조합 4가지(셋 다, 둘씩 3가지) × 20·30·50종목 = 12개 |
| 설정 선정 | 세 지표·30종목의 첫 시험(CAGR 17.7%)을 본 뒤 대표로 고정하고 이웃 11개와 비교 · 12개 중 CAGR 3위 · 후보 CAGR 13.72~20.96%, 중간값 16.35% · 12개 모두 KOSPI200 TR보다 CAGR이 높음 |
| SPA | KOSPI200 TR 대비 · 5,000회 재표집 · **p=0.4026** |
| PBO | KOSPI200 TR 대비 AIR · 12개월 구간 8개 · 양방향 70개 조합 · **54.29%** |
| WF | IS 24개월 · STEP/OOS 각 12개월 · 6개 적용 구간 · Rolling / Expanding |
| WF OOS | 2020-01-02 ~ 2025-12-30 |

SPA p값은 0.05를 넘어 KOSPI200 TR 대비 초과성과의 통계적 유의성은 확인되지 않았고, PBO는 과거 1위 후보가 이후 중간 아래로 간 비율이 절반을 넘는다는 뜻이다. 지표 선별과 백테스트는 같은 기간을 썼으며, 독립된 표본은 2026-12-29 이후 쌓일 자료다.

**동일 기간 성과 (2020-01-02 ~ 2025-12-30 · 1,473거래일 · 252거래일 연환산)**

| 방식 | CAGR | MDD | Sharpe |
| --- | ---: | ---: | ---: |
| 고정 설정: 세 지표·30종목 | 21.49% | -43.87% | 0.86 |
| WF Rolling | 16.78% | -44.28% | 0.67 |
| WF Expanding | 20.75% | -44.28% | 0.80 |
| 소형주 전체 동일비중 | 7.79% | -43.96% | 0.34 |
| KOSPI200 TR | 15.86% | -34.90% | 0.69 |

### 2.5 성과 요인 · 4팩터 회귀

KOSPI 보통주로 만든 Carhart 4팩터(1.4와 같은 팩터, KOSDAQ 종목 미포함)에 월별 초과수익을 회귀했다. 2018-01-03 ~ 2026-11-19, 107개월, Newey-West 시차 4.

| 항목 | 전략 | t값 | 소형주 전체 | t값 |
| --- | ---: | ---: | ---: | ---: |
| 알파 (연, 산술) | **9.3%** | **2.91** | 0.7% | 0.33 |
| MKT | 0.96 | 26.11 | 1.01 | 35.81 |
| SMB | 0.92 | 11.54 | 1.12 | 15.83 |
| HML | 0.43 | 5.23 | 0.15 | 2.56 |
| UMD | -0.20 | -2.41 | -0.24 | -5.02 |
| R² | 0.82 | — | 0.92 | — |

규모와 가치 노출이 뚜렷하지만, 이를 뺀 뒤에도 연 9.3%가 남는다. 소형주 전체의 알파는 0.7%(t 0.33)로 0에 가까워, 전략의 알파는 소형주 노출만으로 설명되지 않는다. 이 알파도 지표를 고른 기간의 값이다.

---

<a name="strategy-us-etf"></a>

## 3. 미국 ETF · 1배 ETF 순위 모멘텀

### 3.1 전략 명세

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

### 3.2 백테스트 성과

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

### 3.3 검증 · 동일 기간 비교

| 검증 | 설정·결과 |
| --- | --- |
| 후보군 | 모멘텀 9·12·15개월 × 절대 모멘텀 63·126·252일 × 종목 수 1·2·3·5개 = 36개 (상승월·추세 조건 고정) |
| 설정 선정 | 36개 후보 중 전체 기간 Sharpe 1위 · 후보 CAGR 중간값 17.25% · SPY보다 CAGR이 높은 후보 18개 |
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

## 4. BTC 현물 · 이동평균·변동성 필터

### 4.1 전략 명세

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

### 4.2 백테스트 성과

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

### 4.3 검증 · 동일 기간 비교

| 검증 | 설정·결과 |
| --- | --- |
| 후보군 | 단기 SMA 5·10·20시간 × 장기 SMA 60·120·240시간 × 변동성 기준 90·95·97.5백분위 = 27개 |
| 설정 선정 | 27개 후보 중 전체 기간 Sharpe 1위 · 후보 CAGR 중간값 62.86% · BTC 보유보다 CAGR이 높은 후보 27개 |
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

## 5. 알트코인 선물 · 거래대금×주간 수익률 롱·숏

### 5.1 전략 명세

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

### 5.2 백테스트 성과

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

### 5.3 조합 평가 · 주요 특성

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

**검증 지표:** [SPA·PBO·Walk-Forward 계산 규칙](config_reference_research_v2.md#평가-기간과-통계-검증)
