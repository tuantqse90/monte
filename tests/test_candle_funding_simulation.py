"""Charge funding on 200 synthetic one-minute perpetual candles and check it against a separate ledger."""

import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from monte.candles import CandleSimulation, download_funding, replay_candles
from monte.signals import CandleField, Constant, EMA, TimeClock
from tests.signal_sampling_fixture import assert_matches_fixture

FIXTURES = Path(__file__).parent / "fixtures"
STEM = "binance_perp_btcusdt_candle_funding_2024-01-01_000000_032000"
INSTRUMENT = "BINANCE.BTCUSDTP"
START_NS = 1_704_067_200_000_000_000  # 2024-01-01 00:00 UTC
MINUTE_NS = 60_000_000_000
END_NS = START_NS + 200 * MINUTE_NS
START_MS = START_NS // 1_000_000
# Offsets of venue stamps from a settlement minute, in ms: on time, late
# within the minute, 20 ms early, and 30 s late, which files it a minute later.
OFFSETS = (3, 29_999, -20, 47, 30_000, 0)


def synthetic_series(directory, instrument=INSTRUMENT):
    path = Path(directory) / f"{instrument}.jsonl"
    header = dict(instrument=instrument, interval_ns=MINUTE_NS, start_ns=START_NS, end_ns=END_NS)
    with path.open("w") as output:
        print(json.dumps(header), file=output)
        for i in range(200):
            price = 100 + (i * 7 % 19) / 4
            close = price + (i % 5 - 2) / 4
            candle = dict(
                start_ns=START_NS + i * MINUTE_NS,
                open=price,
                high=price + 1,
                low=price - 1,
                close=close,
                volume=i % 17 + 1,
            )
            print(json.dumps(candle), file=output)
    return path


def venue_settlements():
    """Binance rows: every eighth minute, one 5 min 12 s late, one after the range."""
    rows = []
    for k, minute in enumerate(range(8, 201, 8)):
        stamp = START_MS + minute * 60_000 + (5 * 60_000 + 12_000 if minute == 104 else OFFSETS[k % len(OFFSETS)])
        rows.append(dict(symbol="BTCUSDT", fundingTime=stamp, fundingRate=f"{(k * 5 % 7 - 3) / 10_000:.8f}"))
    return rows


def download(directory):
    rows = venue_settlements()

    def request(url, *, startTime, endTime, **_):
        return [row for row in rows if startTime <= row["fundingTime"] <= endTime]

    with patch("monte.market_data.candles._request", side_effect=request):
        return download_funding(
            Path(directory) / "funding.jsonl", instrument=INSTRUMENT, start_ns=START_NS, end_ns=END_NS
        )


def run(series, output, funding=None, instrument=INSTRUMENT):
    close = CandleField(instrument, "close")
    target = 2 * (close > EMA(close, TimeClock(60), Constant(5))) - 1
    result = replay_candles(
        series,
        output,
        outputs={"close": close},
        simulation=CandleSimulation(target, 2, 5, 0.5, funding=funding),
    )
    return result.read_text()


class CandleFundingSimulationTests(unittest.TestCase):
    def test_funding_ledger(self):
        with TemporaryDirectory() as tmp:
            series = synthetic_series(tmp)
            funding = download(tmp)
            header, *settlements = map(json.loads, funding.read_text().splitlines())
            candles = [json.loads(line) for line in series.read_text().splitlines()[1:]]
            plain = run(series, Path(tmp) / "plain.csv")
            produced = run(series, Path(tmp) / "funded.csv", funding)
        # The settlement stamped 30 s late and the one stamped after the range stay.
        self.assertEqual(header["settlements"], 25)
        self.assertEqual(len(settlements), 25)

        # A separate ledger: file each stamp under its nearest minute and
        # charge it at the close of the candle ending at or after that minute.
        filed = {}
        for settlement in settlements:
            minute = (settlement["time_ns"] + MINUTE_NS // 2) // MINUTE_NS * MINUTE_NS
            filed[minute] = filed.get(minute, 0.0) + settlement["rate"]
        self.assertEqual(sorted(filed)[:5], [START_NS + m * MINUTE_NS for m in (8, 16, 24, 32, 41)])
        self.assertIn(START_NS + 109 * MINUTE_NS, filed)

        plain_rows = list(csv.reader(plain.splitlines()))
        rows = list(csv.DictReader(produced.splitlines()))
        self.assertEqual(
            produced.splitlines()[0],
            "end_ns,close,target_position,fill_quantity,fill_price,fee_quote,slippage_quote,position,quote_pnl,"
            "funding_rate,funding_quote,funding_pnl",
        )
        total = 0.0
        paid = received = 0
        for row, plain_row, candle in zip(rows, plain_rows[1:], candles, strict=True):
            # Funding leaves every fill and the fill PnL as they were.
            self.assertEqual(list(row.values())[:9], plain_row)
            end_ns = int(row["end_ns"])
            self.assertEqual(end_ns, candle["start_ns"] + MINUTE_NS)
            rate = filed.pop(end_ns, None)
            charge = 0.0
            if rate is None:
                self.assertEqual(row["funding_rate"], "")
            else:
                self.assertEqual(float(row["funding_rate"]), rate)
                charge = -(float(row["position"]) * candle["close"] * rate) + 0.0
            total += charge
            self.assertEqual(float(row["funding_quote"]), charge)
            self.assertEqual(float(row["funding_pnl"]), total)
            paid += charge < 0
            received += charge > 0
        self.assertEqual(filed, {})
        self.assertGreater(paid, 2)
        self.assertGreater(received, 2)
        assert_matches_fixture(self, produced, FIXTURES / f"{STEM}.csv", min_rows=200)

    def test_rejects_mismatched_or_truncated_funding_without_publishing(self):
        with TemporaryDirectory() as tmp:
            series = synthetic_series(tmp)
            funding = download(tmp)
            header, *rows = funding.read_text().splitlines()
            out = Path(tmp) / "out.csv"
            out.write_text("previous")
            other = Path(tmp) / "other.jsonl"
            for changed in (
                dict(instrument="BINANCE.ETHUSDTP"),
                dict(start_ns=START_NS - MINUTE_NS),
                dict(end_ns=END_NS + MINUTE_NS),
            ):
                other.write_text("\n".join([json.dumps({**json.loads(header), **changed}), *rows]) + "\n")
                with self.assertRaisesRegex(RuntimeError, "funding file covers"):
                    run(series, out, other)
            other.write_text("\n".join([header, *rows[:-1]]) + "\n")
            with self.assertRaisesRegex(RuntimeError, "24 settlements, expected 25"):
                run(series, out, other)
            with self.assertRaisesRegex(RuntimeError, "funding file covers"):
                run(synthetic_series(tmp, "BINANCE.BTCUSDT"), out, funding, "BINANCE.BTCUSDT")
            with self.assertRaisesRegex(RuntimeError, "cannot open funding file"):
                run(series, out, Path(tmp) / "missing.jsonl")
            with self.assertRaisesRegex(ValueError, "different files"):
                run(series, out, out)
            self.assertEqual(out.read_text(), "previous")


if __name__ == "__main__":
    unittest.main()
