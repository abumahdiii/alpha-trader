Fixture data and fakes for engine tests (no live MT5 terminal is ever needed):

- `synthetic_ohlcv.py` -- deterministic (seeded) synthetic OHLCV for XAUUSD.x / BRNUSD.x, H1 and H4, in UTC
  and as MT5-style raw server-time arrays, with planted weekends, holidays, daily session breaks, missing
  bars, a high-spread period and a price gap; `meta` lists every anomaly and the expected gap counts.
- `fake_mt5.py` -- a fake `MetaTrader5` module (read-only functions only) serving those raw arrays.
- `seed_cache.py` -- writes the synthetic data as a real-layout cache (`source=seed`); used by the local
  `tgc_testdata` skill wrapper.
- `price_blocks_oi_sample.csv` -- small hand-made CME gold options OI table (format of the PROVISIONAL price-blocks
  generator, `alpha_engine/systems/price_blocks/generator.py`): trade date 2026-12-08 with GCG7 @3804, GCJ7 @3835
  and GCM7 @3866 (third, excluded by default), plus one older 2026-12-05 row that must be ignored. With spot_close
  3778 / basis 26 it yields 7 blocks (3643, 3674, 3724, 3774 blue [GCG7 3800 + GCJ7 3831 deduplicated], 3824,
  3843, 3874); expected values are spelled out in `tests/test_systems_block_generator.py`.
