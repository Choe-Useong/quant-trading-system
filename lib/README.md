# lib

지표 계산부터 백테스트까지의 핵심 코드. 전체 흐름은 [candidate_targets_v2.py](candidate_targets_v2.py)에서 시작

| 단계 | 파일 |
| --- | --- |
| 설정 읽기 | [spec_io.py](spec_io.py), [specs.py](specs.py) |
| 지표 | [features_v2.py](features_v2.py), [feature_graph_v2.py](feature_graph_v2.py) |
| 종목 선정 | [universe_v2.py](universe_v2.py) |
| 비중 | [weights_v2.py](weights_v2.py), [allocation.py](allocation.py) |
| 백테스트 | [backtest_run_v2.py](backtest_run_v2.py), [backtest_engine_v2.py](backtest_engine_v2.py), [vectorbt_adapter.py](vectorbt_adapter.py) |
| 선물 | [numba_futures_v2.py](numba_futures_v2.py), [freqtrade_adapter_v2.py](freqtrade_adapter_v2.py), [funding_schedule_v2.py](funding_schedule_v2.py) |
| 성과 지표 | [performance_v2.py](performance_v2.py) |

[← 처음으로](../README.md)
