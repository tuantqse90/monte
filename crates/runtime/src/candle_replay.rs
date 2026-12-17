//! Stream a local candle series through the shared SignalGraph. The Python
//! wrapper supplies the config on stdin and publishes the CSV on success.
//! A simulation can also read the instrument's funding file for the same range.

use anyhow::{Context, Result, anyhow, ensure};
use monte_config::SignalConfig;
use monte_core::{Candle, SignalId};
use monte_engine::candles::sample_candle;
use monte_market_data::replay::candles::CandleReader;
use monte_market_data::replay::funding::FundingReader;
use monte_signals::{SignalGraph, SignalRegistry, SignalValue};
use monte_simulator::candles::CandleSimulator;
use serde::Deserialize;
use std::collections::BTreeMap;
use std::ffi::OsString;
use std::fs::File;
use std::io::{self, BufReader, BufWriter, Write};
use std::path::PathBuf;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    signals: Vec<SignalConfig>,
    outputs: BTreeMap<String, SignalId>,
    simulation: Option<Simulation>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Simulation {
    target_position: SignalId,
    slippage_bps: f64,
    taker_fee_bps: f64,
    max_participation: f64,
    funding: Option<PathBuf>,
}

const RESULT_COLUMNS: &str =
    "target_position,fill_quantity,fill_price,fee_quote,slippage_quote,position,quote_pnl";
const FUNDING_COLUMNS: &str = "funding_rate,funding_quote,funding_pnl";

struct Simulated {
    target: usize,
    simulator: CandleSimulator,
    funding: Option<FundingReader<BufReader<File>>>,
}

/// Run candle replay with the same registry for validation and evaluation.
pub fn run_cli(args: impl IntoIterator<Item = OsString>, registry: &SignalRegistry) -> Result<()> {
    let mut args = args.into_iter();
    let path = args.next().context("expected a candle file")?;
    if let Some(extra) = args.next() {
        anyhow::bail!("unexpected argument {extra:?}");
    }
    let config: Config = serde_json::from_reader(io::stdin().lock())?;
    let mut reader = CandleReader::new(BufReader::new(File::open(path)?))?;
    let instrument = reader.series().instrument.clone();
    let interval = reader.series().interval_ns;
    let (start_ns, end_ns) = (reader.series().start_ns, reader.series().end_ns);
    registry
        .validation_registry()
        .validate_candle_signals(&config.signals)?;
    let mut graph = SignalGraph::from_configs(&config.signals, registry)?;
    graph.validate_candle_inputs(&instrument, interval)?;
    let index = |id: &SignalId| {
        graph
            .signal_index(id)
            .with_context(|| format!("unknown signal {id}"))
    };
    let mut outputs = Vec::with_capacity(config.outputs.len());
    for (name, id) in &config.outputs {
        ensure!(
            !name.is_empty()
                && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
                && name != "end_ns"
                && !RESULT_COLUMNS
                    .split(',')
                    .chain(FUNDING_COLUMNS.split(','))
                    .any(|column| column == name),
            "invalid or reserved output name {name:?}"
        );
        outputs.push(index(id)?);
    }
    let mut simulation = if let Some(spec) = config.simulation {
        let simulator = CandleSimulator::new(
            spec.slippage_bps,
            spec.taker_fee_bps,
            spec.max_participation,
        )
        .map_err(|e| anyhow!(e))?;
        let funding = match spec.funding {
            Some(path) => {
                let file = File::open(&path)
                    .with_context(|| format!("cannot open funding file {}", path.display()))?;
                let funding = FundingReader::new(BufReader::new(file))?;
                let series = funding.series();
                ensure!(
                    series.instrument == instrument
                        && (series.start_ns, series.end_ns) == (start_ns, end_ns),
                    "funding file covers {} [{}, {}), expected the candle file's {instrument} [{start_ns}, {end_ns})",
                    series.instrument,
                    series.start_ns,
                    series.end_ns
                );
                Some(funding)
            }
            None => None,
        };
        Some(Simulated {
            target: index(&spec.target_position)?,
            simulator,
            funding,
        })
    } else {
        None
    };

    let mut out = BufWriter::new(io::stdout().lock());
    write!(out, "end_ns")?;
    for name in config.outputs.keys() {
        write!(out, ",{name}")?;
    }
    if let Some(simulated) = &simulation {
        write!(out, ",{RESULT_COLUMNS}")?;
        if simulated.funding.is_some() {
            write!(out, ",{FUNDING_COLUMNS}")?;
        }
    }
    writeln!(out)?;

    while let Some(candle) = reader.next_candle()? {
        sample_candle(&mut graph, &instrument, interval, &candle, |graph| {
            write_row(&mut out, graph, &outputs, simulation.as_mut(), &candle)
        })?;
    }
    out.flush()?;
    Ok(())
}

fn write_row(
    out: &mut impl Write,
    graph: &SignalGraph,
    outputs: &[usize],
    simulation: Option<&mut Simulated>,
    candle: &Candle,
) -> Result<()> {
    let end_ns = graph.now_ns();
    write!(out, "{end_ns}")?;
    for &index in outputs {
        write!(out, ",")?;
        let snapshot = graph.signal_snapshot_by_index(index).unwrap();
        if snapshot.is_valid {
            match snapshot.value {
                SignalValue::Integer(value) => write!(out, "{value}")?,
                SignalValue::Number(value) if value.is_finite() => write!(out, "{value}")?,
                _ => anyhow::bail!("expected a finite numeric signal at {end_ns}"),
            }
        }
    }
    if let Some(simulated) = simulation {
        let snapshot = graph.signal_snapshot_by_index(simulated.target).unwrap();
        let target = if snapshot.is_valid {
            Some(
                snapshot
                    .value
                    .as_f64()
                    .context("target_position must be numeric")?,
            )
        } else {
            None
        };
        let funding_rate = match simulated.funding.as_mut() {
            Some(funding) => funding.rate_through(end_ns)?,
            None => None,
        };
        let result = simulated
            .simulator
            .on_candle(candle, target, funding_rate)
            .map_err(|e| anyhow!("{e} at {end_ns}"))?;
        write!(out, ",")?;
        if let Some(target) = target {
            write!(out, "{target}")?;
        }
        write!(out, ",{},", result.fill_quantity)?;
        if let Some(price) = result.fill_price {
            write!(out, "{price}")?;
        }
        write!(
            out,
            ",{},{},{},{}",
            result.fee_quote, result.slippage_quote, result.position, result.quote_pnl
        )?;
        if simulated.funding.is_some() {
            write!(out, ",")?;
            if let Some(rate) = funding_rate {
                write!(out, "{rate}")?;
            }
            write!(out, ",{},{}", result.funding_quote, result.funding_pnl)?;
        }
    }
    writeln!(out)?;
    Ok(())
}
