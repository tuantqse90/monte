"""Funding wire formats, settlement windows and coverage without network access."""

from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from monte.candles import download_funding

HOUR = 3_600_000
DAY = 24 * HOUR
NS = 1_000_000


def binance(*settlements, symbol="BTCUSDT"):
    return [
        dict(symbol=symbol, fundingTime=t, fundingRate=r, markPrice="100", rateType="Regular") for t, r in settlements
    ]


class FundingImportTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "funding.jsonl"

    def download(self, instrument, end_ms=DAY):
        download_funding(self.path, instrument=instrument, start_ns=0, end_ns=end_ms * NS)
        header, *rows = map(json.loads, self.path.read_text().splitlines())
        self.assertEqual(header, dict(instrument=instrument, start_ns=0, end_ns=end_ms * NS, settlements=len(rows)))
        return rows

    @patch("monte.market_data.candles._request")
    def test_binance_pages_forward_over_the_window_charged_in_range(self, request):
        request.side_effect = [
            binance((8 * HOUR + 3, "0.00010000"), (16 * HOUR, "-0.00002500")),
            binance((DAY + 5, "0.00000000")),
        ]
        with patch.dict("monte.market_data.candles._FUNDING_PAGE_SIZE", BINANCE=2):
            rows = self.download("BINANCE.BTCUSDTP")
        self.assertEqual(
            rows,
            [
                dict(time_ns=(8 * HOUR + 3) * NS, rate=0.0001),
                dict(time_ns=16 * HOUR * NS, rate=-0.000025),
                # Stamped after the range, but charged at its last close.
                dict(time_ns=(DAY + 5) * NS, rate=0.0),
            ],
        )
        first, second = request.call_args_list
        self.assertIn("/fapi/v1/fundingRate", first.args[0])
        # A stamp within 30 s of start_ns belongs to the candle before it.
        self.assertEqual(
            first.kwargs,
            dict(closed_through_ms=DAY + HOUR, symbol="BTCUSDT", startTime=30_000, endTime=DAY + 29_999, limit=2),
        )
        self.assertEqual((second.kwargs["startTime"], second.kwargs["endTime"]), (16 * HOUR + 1, DAY + 29_999))

    @patch("monte.market_data.candles._request")
    def test_bybit_pages_back_from_the_newest(self, request):
        def page(*settlements, category="linear", symbol="BTCUSDT"):
            rows = [dict(symbol=symbol, fundingRate=r, fundingRateTimestamp=str(t)) for t, r in settlements]
            return dict(retCode=0, retMsg="OK", result=dict(category=category, list=rows))

        request.side_effect = [page((DAY, "0.0001"), (16 * HOUR, "0.00005")), page((8 * HOUR, "-0.0003"))]
        with patch.dict("monte.market_data.candles._FUNDING_PAGE_SIZE", BYBIT=2):
            rows = self.download("BYBIT.BTCUSDTP")
        self.assertEqual([row["rate"] for row in rows], [-0.0003, 0.00005, 0.0001])
        first, second = request.call_args_list
        self.assertEqual(
            first.kwargs,
            dict(
                closed_through_ms=DAY + HOUR,
                category="linear",
                symbol="BTCUSDT",
                startTime=30_000,
                endTime=DAY + 29_999,
                limit=2,
            ),
        )
        self.assertEqual(second.kwargs["endTime"], 16 * HOUR - 1)
        for wrong in (page(category="spot"), page((DAY, "0"), symbol="ETHUSDT")):
            request.side_effect = [wrong]
            with self.assertRaisesRegex(ValueError, "wrong Bybit"):
                self.download("BYBIT.BTCUSDTP")

    @patch("monte.market_data.candles._request")
    def test_okx_reads_the_realized_rate_between_exclusive_bounds(self, request):
        def row(t, realized, instrument="BTC-USDT-SWAP"):
            return dict(
                instId=instrument, instType="SWAP", fundingTime=str(t), fundingRate="0.0001", realizedRate=realized
            )

        request.return_value = dict(
            code="0", msg="", data=[row(DAY, "0.0002"), row(16 * HOUR, "0"), row(8 * HOUR, "-0.0001")]
        )
        self.assertEqual([row["rate"] for row in self.download("OKX.BTCUSDTP")], [-0.0001, 0.0, 0.0002])
        self.assertEqual(
            request.call_args.kwargs,
            dict(closed_through_ms=DAY + HOUR, instId="BTC-USDT-SWAP", before=29_999, after=DAY + 30_000, limit=400),
        )
        # Older than the venue keeps: nothing comes back.
        request.return_value = dict(code="0", msg="", data=[])
        with self.assertRaisesRegex(ValueError, "over 12 hours after 0 ms .*three months"):
            self.download("OKX.BTCUSDTP")
        request.return_value = dict(code="0", msg="", data=[row(DAY, "0", "ETH-USDT-SWAP")])
        with self.assertRaisesRegex(ValueError, "wrong OKX"):
            self.download("OKX.BTCUSDTP")

    @patch("monte.market_data.candles._request")
    def test_hyperliquid_uses_the_coin_and_hourly_settlements(self, request):
        request.return_value = [
            dict(coin="BTC", fundingRate="0.0000125", premium="-0.0001", time=h * HOUR + 61) for h in range(1, 25)
        ]
        rows = self.download("HYPERLIQUID.BTCUSDCP")
        self.assertEqual(len(rows), 24)
        self.assertEqual(rows[-1], dict(time_ns=(DAY + 61) * NS, rate=0.0000125))
        self.assertEqual(
            request.call_args.kwargs["body"],
            {"type": "fundingHistory", "coin": "BTC", "startTime": 30_000, "endTime": DAY + 29_999},
        )

    @patch("monte.market_data.candles._request")
    def test_gaps_reject_coverage_and_late_stamps_do_not(self, request):
        # Hyperliquid stamped a settlement 24 minutes late in 2023.
        request.return_value = binance((8 * HOUR, "0"), (16 * HOUR + 1_433_040, "0"), (DAY, "0"))
        self.assertEqual(len(self.download("BINANCE.BTCUSDTP")), 3)
        # Too short to hold a settlement.
        request.return_value = []
        self.assertEqual(self.download("BINANCE.BTCUSDTP", 6 * HOUR), [])
        self.path.write_text("complete")
        for settlements in (
            [(8 * HOUR, "0"), (16 * HOUR, "0"), (DAY, "0"), (40 * HOUR, "0"), (2 * DAY, "0")],
            [(DAY - 6 * HOUR, "0"), (DAY + 2 * HOUR, "0"), (2 * DAY, "0")],
            [(8 * HOUR, "0"), (16 * HOUR, "0"), (DAY, "0"), (32 * HOUR, "0")],
        ):
            with self.subTest(settlements=settlements):
                request.return_value = binance(*settlements)
                with self.assertRaisesRegex(ValueError, "over 12 hours"):
                    self.download("BINANCE.BTCUSDTP", 2 * DAY)
                self.assertEqual(self.path.read_text(), "complete")

    @patch("monte.market_data.candles._request")
    def test_reject_bad_data_and_keep_last_complete_file(self, request):
        self.path.write_text("complete")
        good = (8 * HOUR, "0.0001")
        for rows in (
            binance(good, (8 * HOUR + 10, "0.0001"), (16 * HOUR, "0"), (DAY, "0")),
            # 30 ms apart across the hour: one funding time.
            binance((8 * HOUR - 20, "0.0001"), (8 * HOUR + 10, "0.0001"), (16 * HOUR, "0"), (DAY, "0")),
            binance(good, (16 * HOUR, "0"), (DAY, "0"), symbol="ETHUSDT"),
            binance((0, "0"), good, (16 * HOUR, "0"), (DAY, "0")),
            binance(good, (16 * HOUR, "0"), (DAY + 30_000, "0")),
            binance(good, (16 * HOUR, "NaN"), (DAY, "0")),
            binance(good, (16 * HOUR, "1"), (DAY, "0")),
            binance(good, (16 * HOUR, "-1.5"), (DAY, "0")),
            binance(good, (16 * HOUR, ""), (DAY, "0")),
            binance(good, (16 * HOUR, None), (DAY, "0")),
            binance(good, (16 * HOUR, True), (DAY, "0")),
            binance(good, ("16h", "0"), (DAY, "0")),
            {"code": -1121, "msg": "Invalid symbol."},
        ):
            with self.subTest(rows=rows):
                request.return_value = rows
                with self.assertRaises(ValueError):
                    self.download("BINANCE.BTCUSDTP")
                self.assertEqual(self.path.read_text(), "complete")
                self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    @patch("monte.market_data.candles.urlopen")
    def test_server_time_must_be_an_hour_past_the_range(self, urlopen):
        response = BytesIO(json.dumps(binance((8 * HOUR, "0"), (16 * HOUR, "0"), (DAY, "0"))).encode())
        response.headers = {"Date": "Fri, 02 Jan 1970 00:59:59 GMT"}
        urlopen.return_value = response
        with self.assertRaisesRegex(ValueError, "closed"):
            self.download("BINANCE.BTCUSDTP")
        self.assertFalse(self.path.exists())

    @patch("monte.market_data.candles._request")
    def test_spot_and_invalid_ranges_fail_before_fetch(self, request):
        for instrument in (
            "BINANCE.BTCUSDT",
            "BYBIT.BTCUSDT",
            "OKX.BTCUSDT",
            "HYPERLIQUID.BTCUSDT",
            "BYBIT.BTCUSDP",
            "UNKNOWN.BTCUSDTP",
        ):
            with self.assertRaisesRegex(ValueError, "perpetual"):
                self.download(instrument)
        with patch("time.time_ns", return_value=(DAY + HOUR) * NS - 1):
            with self.assertRaisesRegex(ValueError, "an hour ago"):
                self.download("BINANCE.BTCUSDTP")
        for start_ns, end_ns in ((1, DAY * NS), (0, DAY * NS + 1), (DAY * NS, DAY * NS), (-DAY * NS, 0), (False, DAY)):
            with self.subTest(start_ns=start_ns, end_ns=end_ns):
                with self.assertRaisesRegex(ValueError, "minute-aligned"):
                    download_funding(self.path, instrument="BINANCE.BTCUSDTP", start_ns=start_ns, end_ns=end_ns)
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
