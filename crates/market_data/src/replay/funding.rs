//! Local funding research files written by monte.market_data.candles.
//! Each row is one settlement a venue reported for a perpetual instrument,
//! with the venue's own stamp. The declared count detects truncated files.

use anyhow::{Context, Result, ensure};
use monte_core::InstrumentId;
use serde::Deserialize;
use std::io::{BufRead, Lines};

const MINUTE_NS: u64 = 60_000_000_000;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FundingSeries {
    pub instrument: InstrumentId,
    /// The file holds every settlement charged at the close of a candle in
    /// `[start_ns, end_ns)`, so the range matches the candle file's.
    pub start_ns: u64,
    pub end_ns: u64,
    pub settlements: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FundingSettlement {
    /// The venue's stamp, which can trail the funding time by milliseconds
    /// or, rarely, minutes.
    pub time_ns: u64,
    /// The rate the venue charged for its interval. Positive: longs pay.
    pub rate: f64,
}

impl FundingSettlement {
    /// The stamp rounded to the nearest minute. The settlement is charged at
    /// the close of the candle with `start_ns < minute <= end_ns`: an 08:00
    /// settlement at the close of the candle ending 08:00, before a fill at
    /// the next open.
    pub fn minute_ns(&self) -> u64 {
        self.time_ns.saturating_add(MINUTE_NS / 2) / MINUTE_NS * MINUTE_NS
    }
}

pub struct FundingReader<R> {
    series: FundingSeries,
    lines: Lines<R>,
    read: u64,
    last_minute_ns: u64,
    pending: Option<FundingSettlement>,
}

impl<R: BufRead> FundingReader<R> {
    pub fn new(input: R) -> Result<Self> {
        let mut lines = input.lines();
        let header = lines.next().context("missing funding header")??;
        let series: FundingSeries =
            serde_json::from_str(&header).context("invalid funding header")?;
        ensure!(
            !series.instrument.as_str().is_empty()
                && series.start_ns < series.end_ns
                && series.start_ns.is_multiple_of(MINUTE_NS)
                && series.end_ns.is_multiple_of(MINUTE_NS),
            "expected a minute-aligned, nonempty funding range"
        );
        let mut reader = Self {
            last_minute_ns: series.start_ns,
            series,
            lines,
            read: 0,
            pending: None,
        };
        reader.pending = reader.next_settlement()?;
        Ok(reader)
    }

    pub fn series(&self) -> &FundingSeries {
        &self.series
    }

    fn next_settlement(&mut self) -> Result<Option<FundingSettlement>> {
        let Some(line) = self.lines.next() else {
            ensure!(
                self.read == self.series.settlements,
                "funding file has {} settlements, expected {}",
                self.read,
                self.series.settlements
            );
            return Ok(None);
        };
        ensure!(
            self.read < self.series.settlements,
            "funding file has more than {} settlements",
            self.series.settlements
        );
        let settlement: FundingSettlement = serde_json::from_str(&line?)
            .with_context(|| format!("invalid funding settlement after row {}", self.read))?;
        let minute = settlement.minute_ns();
        // One settlement per minute: a second one is a duplicate.
        ensure!(
            self.last_minute_ns < minute && minute <= self.series.end_ns,
            "unexpected funding settlement at {}, expected a minute after {} through {}",
            settlement.time_ns,
            self.last_minute_ns,
            self.series.end_ns
        );
        // serde_json rejects non-finite f64s.
        ensure!(
            settlement.rate.abs() < 1.0,
            "invalid funding rate at {}",
            settlement.time_ns
        );
        self.last_minute_ns = minute;
        self.read += 1;
        Ok(Some(settlement))
    }

    /// The sum of the rates filed at or before `end_ns` that earlier calls
    /// did not return, or `None` without a settlement. Reading one row ahead
    /// reaches the end of the file, and its count check, by the last candle.
    pub fn rate_through(&mut self, end_ns: u64) -> Result<Option<f64>> {
        let mut rate = None;
        while let Some(settlement) = self.pending.filter(|s| s.minute_ns() <= end_ns) {
            rate = Some(rate.unwrap_or(0.0) + settlement.rate);
            self.pending = self.next_settlement()?;
        }
        Ok(rate)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    const HOUR_NS: u64 = 60 * MINUTE_NS;

    fn file(header: &str, rows: &[(u64, f64)]) -> String {
        let mut text = format!("{header}\n");
        for (time_ns, rate) in rows {
            text.push_str(&format!("{{\"time_ns\":{time_ns},\"rate\":{rate}}}\n"));
        }
        text
    }

    fn reader(rows: &[(u64, f64)], settlements: usize) -> Result<FundingReader<Cursor<String>>> {
        let header = format!(
            "{{\"instrument\":\"BINANCE.BTCUSDTP\",\"start_ns\":0,\"end_ns\":{},\"settlements\":{settlements}}}",
            8 * HOUR_NS
        );
        FundingReader::new(Cursor::new(file(&header, rows)))
    }

    #[test]
    fn a_stamp_is_filed_under_the_nearest_minute() {
        let at = |time_ns| FundingSettlement { time_ns, rate: 0.0 }.minute_ns();
        let hour = 8 * HOUR_NS;
        assert_eq!(at(hour), hour);
        assert_eq!(at(hour + 47_000_000), hour);
        assert_eq!(at(hour + 29_999_999_999), hour);
        assert_eq!(at(hour + 30_000_000_000), hour + MINUTE_NS);
        assert_eq!(at(hour - 20_000_000), hour);
        // Hyperliquid stamped a settlement at 08:23:53 on 23 May 2023.
        assert_eq!(at(hour + 1_433_040_000_000), hour + 24 * MINUTE_NS);
    }

    #[test]
    fn each_close_collects_the_settlements_filed_through_it() {
        let mut funding = reader(
            &[
                (HOUR_NS + 61_000_000, 0.000_012_5),
                (2 * HOUR_NS + 10_000_000, -0.000_02),
                (3 * HOUR_NS + 31_000_000_000, 0.000_1),
                (8 * HOUR_NS + 29_000_000_000, 0.000_3),
            ],
            4,
        )
        .unwrap();
        assert_eq!(funding.rate_through(HOUR_NS - MINUTE_NS).unwrap(), None);
        assert_eq!(funding.rate_through(HOUR_NS).unwrap(), Some(0.000_012_5));
        assert_eq!(funding.rate_through(2 * HOUR_NS).unwrap(), Some(-0.000_02));
        // A stamp 31 s late belongs to the next minute's candle.
        assert_eq!(funding.rate_through(3 * HOUR_NS).unwrap(), None);
        assert_eq!(funding.rate_through(4 * HOUR_NS).unwrap(), Some(0.000_1));
        assert_eq!(
            funding.rate_through(8 * HOUR_NS).unwrap(),
            Some(0.000_3),
            "the last close collects the settlement stamped after it"
        );
        assert_eq!(funding.rate_through(8 * HOUR_NS).unwrap(), None);

        let mut both = reader(&[(HOUR_NS, 0.25), (2 * HOUR_NS, 0.5)], 2).unwrap();
        assert_eq!(both.rate_through(4 * HOUR_NS).unwrap(), Some(0.75));
    }

    #[test]
    fn rejects_duplicates_out_of_range_rates_and_truncation() {
        assert!(reader(&[], 0).is_ok());
        for (rows, settlements) in [
            // Start of the range: filed under the candle before it.
            (vec![(10_000_000, 0.0)], 1),
            (vec![(8 * HOUR_NS + 30_000_000_000, 0.0)], 1),
            (vec![(u64::MAX, 0.0)], 1),
            (vec![(HOUR_NS, 0.0), (HOUR_NS + 1_000_000, 0.0)], 2),
            (vec![(2 * HOUR_NS, 0.0), (HOUR_NS, 0.0)], 2),
            (vec![(HOUR_NS, 1.0)], 1),
            (vec![(HOUR_NS, -1.5)], 1),
        ] {
            let result = reader(&rows, settlements).and_then(|mut r| r.rate_through(u64::MAX));
            assert!(result.is_err(), "{rows:?}");
        }
        let mut truncated = reader(&[(HOUR_NS, 0.0)], 2).unwrap();
        let error = truncated.rate_through(u64::MAX).unwrap_err().to_string();
        assert!(error.contains("has 1 settlements, expected 2"), "{error}");
        assert!(reader(&[(HOUR_NS, 0.0)], 0).is_err());
        let nan = "{\"time_ns\":3600000000000,\"rate\":NaN}";
        let header =
            "{\"instrument\":\"X.YP\",\"start_ns\":0,\"end_ns\":28800000000000,\"settlements\":1}";
        assert!(FundingReader::new(format!("{header}\n{nan}\n").as_bytes()).is_err());
        for header in [
            "{\"instrument\":\"\",\"start_ns\":0,\"end_ns\":60000000000,\"settlements\":0}",
            "{\"instrument\":\"X.YP\",\"start_ns\":0,\"end_ns\":0,\"settlements\":0}",
            "{\"instrument\":\"X.YP\",\"start_ns\":1,\"end_ns\":60000000000,\"settlements\":0}",
            "{\"instrument\":\"X.YP\",\"start_ns\":0,\"end_ns\":60000000000}",
            "{\"instrument\":\"X.YP\",\"start_ns\":0,\"end_ns\":60000000000,\"settlements\":0,\"x\":1}",
        ] {
            assert!(
                FundingReader::new(format!("{header}\n").as_bytes()).is_err(),
                "{header}"
            );
        }
    }
}
