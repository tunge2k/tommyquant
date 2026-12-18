# issue #20 ths_finance 冒烟报告

- 运行时间: 2026-12-18 14:15:56
- Key 状态: sk-fuyao***b48L (脱敏, 明文不落盘)
- 查询交易日: 2026-12-17

## 1. 涨停池 limit_up_pool: 50 条

| symbol | name | limit_up_time | limit_up_reason | board_cnt | board_text | seal_money | max_seal_money | is_st | is_new | last_price | pct | data_ts |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| sh603009 | 北特科技 | 09:31 | 人形机器人丝杠+昆山基地投产+汽车零部件 | 1 | 首板 | 100099080 | 354948311.52 | False | False | 79.86 | 10 | 2026-12-18 14:15:51 |
| sh603728 | 鸣志电器 | 09:32 | 人形机器人+空心杯电机+运动控制 | 2 | 2连板 | 61483107 | 362890500.0 | False | False | 66.5 | 10.0083 | 2026-12-18 14:15:51 |
| sz002881 | 美格智能 | 09:34 | 端侧AI+人形机器人+高算力模组 | 1 | 首板 | 78214273 | 675487347.15 | False | False | 43.05 | 9.9898 | 2026-12-18 14:15:51 |
| sz001317 | 三羊马 | 13:37 | 汽车物流+“羊”字辈+三季报扭亏 | 1 | 首板 | 91581496 | 234074751.0 | False | False | 40.87 | 10.0135 | 2026-12-18 14:15:51 |
| sh603400 | 华之杰 | 14:51 | 人形机器人+机器人关节模组+拟并购+液冷服务器 | 1 | 首板 | 10753314 | 64605470.8 | False | False | 39.26 | 10.0028 | 2026-12-18 14:15:51 |
| sz301210 | 金杨精密 | 13:01 | 人形机器人+六维力传感器+回购 | 1 | 首板 | 109558723 | 319166146.2 | False | False | 34.76 | 19.9862 | 2026-12-18 14:15:51 |
| sh603051 | 鹿山新材 | 10:15 | 电子皮肤+人形机器人+回购 | 1 | 首板 | 52527339 | 197696037.0 | False | False | 32.34 | 10 | 2026-12-18 14:15:51 |
| sz001229 | 魅视科技 | 13:29 | 算力服务+商业航天+AI视觉 | 1 | 首板 | 37637645 | 255718220.8 | False | False | 31.36 | 9.9965 | 2026-12-18 14:15:51 |
| sz003030 | 祖名股份 | 14:47 | 协议转让+人造肉+豆制品 | 1 | 首板 | 8970683 | 20829243.0 | False | False | 26.47 | 10.0166 | 2026-12-18 14:15:51 |
| sz002268 | 电科网安 | 10:08 | 量子科技+抗量子密码+网络安全+央企背景 | 1 | 首板 | 220494440 | 595249132.0 | False | False | 26.02 | 10.0211 | 2026-12-18 14:15:51 |

归一化字段全集: board_cnt, board_text, data_ts, first_limit_time, is_new, is_st, last_limit_time, last_price, limit_up_reason, limit_up_time, max_seal_money, name, open_times, pct, seal_money, source, symbol, thscode, trade_date, turnover, turnover_ratio_pct

## 2. 涨停强度 limit_up_statistics

```json
{
  "source": "ths_finance",
  "trade_date": "2026-12-17",
  "seal_rate": 0.6351351351351351,
  "open_stock_count": 27,
  "limit_up_stock_count": 47,
  "touched_limit_up_stock_count": 74,
  "page_boards": [
    {
      "board_level": "one",
      "stock_count": 40,
      "promotion_rate": null
    },
    {
      "board_level": "two",
      "stock_count": 6,
      "promotion_rate": 0.22
    },
    {
      "board_level": "three",
      "stock_count": 1,
      "promotion_rate": 0.25
    },
    {
      "board_level": "four",
      "stock_count": 1,
      "promotion_rate": 1.0
    },
    {
      "board_level": "five_plus",
      "stock_count": 0,
      "promotion_rate": 0.0
    }
  ],
  "exact_boards": [
    {
      "board_num": 4,
      "stock_count": 1
    },
    {
      "board_num": 3,
      "stock_count": 1
    },
    {
      "board_num": 2,
      "stock_count": 6
    }
  ],
  "data_ts": "2026-12-18 14:16:06"
}
```

## 3. 连板天梯 limit_up_ladder: 拍平 514 行
- {'source': 'ths_finance', 'trade_date': '2026-12-18', 'symbol': 'sh603578', 'thscode': '603578.SH', 'name': '三星新材', 'board_num': 2, 'seal_nextday': None, 'sign_level': 0, 'data_ts': '2026-12-18 14:15:52'}
- {'source': 'ths_finance', 'trade_date': '2026-12-18', 'symbol': 'sz001317', 'thscode': '001317.SZ', 'name': '三羊马', 'board_num': 2, 'seal_nextday': None, 'sign_level': 0, 'data_ts': '2026-12-18 14:15:52'}
- {'source': 'ths_finance', 'trade_date': '2026-12-18', 'symbol': 'sz000881', 'thscode': '000881.SZ', 'name': '中广核技', 'board_num': 2, 'seal_nextday': None, 'sign_level': 0, 'data_ts': '2026-12-18 14:15:52'}
- {'source': 'ths_finance', 'trade_date': '2026-12-18', 'symbol': 'sz002368', 'thscode': '002368.SZ', 'name': '太极股份', 'board_num': 2, 'seal_nextday': None, 'sign_level': 0, 'data_ts': '2026-12-18 14:15:52'}
- {'source': 'ths_finance', 'trade_date': '2026-12-18', 'symbol': 'sz002724', 'thscode': '002724.SZ', 'name': '海洋王', 'board_num': 2, 'seal_nextday': None, 'sign_level': 0, 'data_ts': '2026-12-18 14:15:52'}

## 4. 跌停池 24 条 / 炸板池 27 条
- 2026-12-17 sz002685 华东重机 open_times=None last=7.5
- 2026-12-17 sz002642 荣联科技 open_times=None last=10.08
- 2026-12-17 sh688651 盛邦安全 open_times=2 last=30.84
- 2026-12-17 sh688210 统联精密 open_times=2 last=26.09

## 5. 历史K线 daily_bars (贵州茅台 2024, 前复权)

- 返回行数: 242, 列: ['date', 'open', 'high', 'low', 'close', 'volume', 'amount']
- 首行: {'date': '2024-01-02', 'open': 1554.98777, 'high': 1558.17777, 'low': 1518.0877699999999, 'close': 1524.99777, 'volume': 3215644.0, 'amount': 5440082548.08}
- 末行: {'date': '2024-12-31', 'open': 1420.14577, 'high': 1439.74577, 'low': 1416.75577, 'close': 1418.74577, 'volume': 3935445.0, 'amount': 6033540366.22}

## 6. 非交易日 (2026-12-19 周六) 涨停池: 0 条 (应为 0, 日历已过滤不发请求)
