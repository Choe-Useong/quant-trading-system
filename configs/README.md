# configs

전략 설정(JSON). 옵션 설명은 [설정 레퍼런스](../notes/config_reference_v2.md)

- [국내 대형주](stocks/grid_kr_stock_kospi_common_avgmcap100_indpct_g3_rank9_18_skip0123_top5_indcap2_kospi200_benchmark_v2.json) - 업종 내 순위 모멘텀
- [국내 소형주](stocks/grid_kr_stock_small70_value_earngrowth_sharechange_top20_30_50_kospi200_benchmark_v2.json) - 가치·이익 증가·주식 수 결합
- [미국 ETF](stocks/grid_us_etf_1x_sector17_rank_absmom_topn_spy_benchmark_v2.json) - 순위 모멘텀
- [BTC 현물](grid_btc_ma_10_120_rolling2y_rv_percentile_cut_wide28_60m_openexec_fee5bp_v2.json) - 이동평균·변동성
- [국내 주식 팩터](research/factors_kr_stock_v2.json)

파일 이름은 시장, 대상, 지표, 기간, 선정 개수 순서입니다. `rank9_18_skip0123_top5`는 9\~18개월 순위, 최근 0\~3개월 제외, 상위 5종목입니다.

[← 처음으로](../README.md)
