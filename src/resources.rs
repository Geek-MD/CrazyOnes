use crate::db;
use anyhow::Result;
use rusqlite::Connection;
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::collections::BTreeMap;
use std::path::Path;
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, Sender};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

const PERIOD: Duration = Duration::from_secs(60);

enum Event {
    Phase(&'static str),
    Stop,
}

pub struct Sampler {
    sender: Sender<Event>,
    worker: Option<JoinHandle<()>>,
}

pub struct PhaseGuard<'a>(&'a Sampler);
impl Drop for PhaseGuard<'_> {
    fn drop(&mut self) {
        let _ = self.0.sender.send(Event::Phase("idle"));
    }
}

impl Sampler {
    pub fn start(service: &'static str, path: &Path) -> Self {
        let (sender, receiver) = mpsc::channel();
        let path = path.to_owned();
        let worker = std::thread::spawn(move || {
            if let Err(error) = collect(service, &path, receiver) {
                log::error!("resource sampler: {error:#}");
            }
        });
        Self {
            sender,
            worker: Some(worker),
        }
    }
    pub fn phase(&self, phase: &'static str) -> PhaseGuard<'_> {
        let _ = self.sender.send(Event::Phase(phase));
        PhaseGuard(self)
    }
}
impl Drop for Sampler {
    fn drop(&mut self) {
        let _ = self.sender.send(Event::Stop);
        if let Some(worker) = self.worker.take() {
            let _ = worker.join();
        }
    }
}

#[derive(Clone, Default, Serialize, Deserialize)]
struct Phase {
    seconds: f64,
    cpu_pct: Option<f64>,
    peak_mib: Option<f64>,
}
#[derive(Clone, Default, Serialize, Deserialize)]
struct Interval {
    sampled_at: i64,
    process_cpu_pct: Option<f64>,
    host_cpu_pct: Option<f64>,
    host_cpu_cores: Option<u32>,
    host_memory_available_pct: Option<f64>,
}
#[derive(Serialize, Deserialize)]
struct Snapshot {
    sampled_at: i64,
    running: bool,
    phase: String,
    rss_mib: Option<f64>,
    peak_mib: Option<f64>,
    phases: BTreeMap<String, Phase>,
    interval: Interval,
}

fn clock() -> i64 {
    chrono::Utc::now().timestamp()
}

fn process() -> (f64, Option<f64>, Option<f64>) {
    // SAFETY: getrusage initializes the output for a valid process selector.
    let usage = unsafe {
        let mut output = std::mem::MaybeUninit::<libc::rusage>::uninit();
        (libc::getrusage(libc::RUSAGE_SELF, output.as_mut_ptr()) == 0).then(|| output.assume_init())
    };
    let seconds = |time: libc::timeval| time.tv_sec as f64 + time.tv_usec as f64 / 1_000_000.0;
    let cpu = usage
        .as_ref()
        .map_or(0.0, |u| seconds(u.ru_utime) + seconds(u.ru_stime));
    let rss = field("/proc/self/status", "VmRSS").map(|v| v as f64 / 1024.0);
    let divisor = if cfg!(target_os = "macos") {
        1024.0 * 1024.0
    } else {
        1024.0
    };
    let peak = usage.as_ref().map(|u| u.ru_maxrss as f64 / divisor);
    (cpu, rss, peak)
}

fn field(path: &str, key: &str) -> Option<u64> {
    let content = std::fs::read_to_string(path).ok()?;
    content
        .lines()
        .filter_map(|line| line.split_once(':'))
        .find(|(name, _)| *name == key)?
        .1
        .split_whitespace()
        .next()?
        .parse()
        .ok()
}

fn host_ticks() -> Option<(u64, u64, u32)> {
    let text = std::fs::read_to_string("/proc/stat").ok()?;
    let mut lines = text.lines();
    let values = lines
        .next()?
        .split_whitespace()
        .skip(1)
        .take(8)
        .map(str::parse::<u64>)
        .collect::<std::result::Result<Vec<_>, _>>()
        .ok()?;
    let idle = values.get(3)? + values.get(4)?;
    let cores = lines
        .filter(|line| {
            line.strip_prefix("cpu")
                .is_some_and(|rest| rest.as_bytes().first().is_some_and(u8::is_ascii_digit))
        })
        .count() as u32;
    (cores > 0).then(|| (values.iter().sum(), idle, cores))
}

fn collect(service: &str, path: &Path, receiver: Receiver<Event>) -> Result<()> {
    let conn = db::open(path)?;
    let mut label = "idle";
    let mut phases = BTreeMap::new();
    let mut active = Phase::default();
    let mut began = Instant::now();
    let (mut initial_cpu, _, _) = process();
    let mut interval = Interval::default();
    let mut previous = None::<(Instant, f64, Option<(u64, u64, u32)>)>;
    let mut due = Instant::now();
    let mut running = true;
    loop {
        let t = Instant::now();
        let (cpu, rss, peak) = process();
        active.seconds = t.duration_since(began).as_secs_f64();
        active.cpu_pct =
            (active.seconds > 0.0).then(|| 100.0 * (cpu - initial_cpu) / active.seconds);
        if let Some(rss) = rss {
            active.peak_mib = Some(active.peak_mib.unwrap_or(0.0).max(rss));
        }
        phases.insert(label.to_owned(), active.clone());
        if t >= due {
            let ticks = host_ticks();
            interval = Interval {
                sampled_at: clock(),
                host_cpu_cores: ticks.map(|v| v.2),
                host_memory_available_pct: match (
                    field("/proc/meminfo", "MemAvailable"),
                    field("/proc/meminfo", "MemTotal"),
                ) {
                    (Some(available), Some(total)) if total > 0 => {
                        Some(100.0 * available as f64 / total as f64)
                    }
                    _ => None,
                },
                ..Interval::default()
            };
            if let Some((prior, prior_cpu, prior_ticks)) = previous {
                let elapsed = t.duration_since(prior).as_secs_f64();
                interval.process_cpu_pct =
                    (elapsed > 0.0).then(|| 100.0 * (cpu - prior_cpu) / elapsed);
                if let (Some((total, idle, cores)), Some((p_total, p_idle, p_cores))) =
                    (ticks, prior_ticks)
                {
                    if cores == p_cores && total > p_total {
                        interval.host_cpu_pct = Some(
                            100.0
                                * (1.0
                                    - idle.saturating_sub(p_idle) as f64
                                        / (total - p_total) as f64)
                                    .clamp(0.0, 1.0),
                        );
                    }
                }
            }
            previous = Some((t, cpu, ticks));
            due = t + PERIOD;
        }
        let snapshot = Snapshot {
            sampled_at: clock(),
            running,
            phase: label.into(),
            rss_mib: rss,
            peak_mib: peak,
            phases: phases.clone(),
            interval: interval.clone(),
        };
        if let Err(error) =
            db::save_resource_state(&conn, service, &serde_json::to_value(snapshot)?)
        {
            log::warn!("could not store {service} resource sample: {error}");
        }
        log::info!("service={service} phase={label} cpu_phase_pct={:?} rss_mib={rss:?} phase_peak_mib={:?} process_peak_mib={peak:?}",
            active.cpu_pct,active.peak_mib);
        if !running {
            return Ok(());
        }
        match receiver.recv_timeout(due.saturating_duration_since(Instant::now())) {
            Ok(Event::Phase(new)) if new != label => {
                let (boundary_cpu, boundary_rss, _) = process();
                let boundary = Instant::now();
                active.seconds = boundary.duration_since(began).as_secs_f64();
                active.cpu_pct = (active.seconds > 0.0)
                    .then(|| 100.0 * (boundary_cpu - initial_cpu) / active.seconds);
                if let Some(rss) = boundary_rss {
                    active.peak_mib = Some(active.peak_mib.unwrap_or(0.0).max(rss));
                }
                phases.insert(label.to_owned(), active);
                label = new;
                active = Phase {
                    peak_mib: boundary_rss,
                    ..Phase::default()
                };
                began = boundary;
                initial_cpu = boundary_cpu;
            }
            Ok(Event::Stop) | Err(RecvTimeoutError::Disconnected) => running = false,
            _ => {}
        }
    }
}

fn fresh(snapshot: &Snapshot) -> bool {
    snapshot.running && (0..=150).contains(&(clock() - snapshot.sampled_at))
}
fn snapshot(conn: &Connection, service: &str) -> Result<Option<Snapshot>> {
    // A stopped previous build may have stored fractional Unix timestamps.
    Ok(db::resource_state(conn, service)?.and_then(|data| serde_json::from_value(data).ok()))
}
fn amount(value: Option<f64>, unit: &str) -> String {
    value.map_or_else(|| "—".into(), |v| format!("{v:.1}{unit}"))
}

pub fn report(conn: &Connection, spanish: bool) -> Result<String> {
    let bot = snapshot(conn, "bot")?;
    let monitor = snapshot(conn, "monitor")?;
    let mut lines = vec![if spanish {
        "CrazyOnes · Uso de recursos"
    } else {
        "CrazyOnes · Resource usage"
    }
    .to_owned()];
    if let Some(bot) = bot.as_ref().filter(|s| fresh(s)) {
        let (host, app, ram) = pressure_values(bot, monitor.as_ref());
        let label = if spanish {
            "CPU del equipo / CrazyOnes / RAM disponible"
        } else {
            "Host CPU / CrazyOnes / available RAM"
        };
        lines.push(format!(
            "{label}: {} / {} / {}",
            amount(host, "%"),
            amount(app, "%"),
            amount(ram, "%")
        ));
    }
    for (name, state) in [("Monitor", monitor), ("Bot", bot)] {
        lines.push(format!("\n{name}"));
        if let Some(s) = state {
            let stamp = chrono::DateTime::from_timestamp(s.sampled_at, 0)
                .map(|d| d.to_rfc3339())
                .unwrap_or_default();
            let state_label = if fresh(&s) {
                ""
            } else if spanish {
                " · histórica"
            } else {
                " · historical"
            };
            lines.push(format!("{stamp}{state_label}"));
            let memory = if spanish {
                "RSS actual / pico del proceso"
            } else {
                "RSS / process peak"
            };
            lines.push(format!(
                "{memory}: {} / {}",
                amount(s.rss_mib, " MiB"),
                amount(s.peak_mib, " MiB")
            ));
            let phase_label = if spanish {
                "CPU media / pico RSS por fase"
            } else {
                "Average CPU / sampled phase RSS peak"
            };
            for (phase, data) in &s.phases {
                let preferred = match (phase.as_str(), spanish) {
                    ("idle", true) => "en espera",
                    ("scraping", true) => "escaneo",
                    ("sending", true) => "envío",
                    (other, _) => other,
                };
                let active = if s.phase == *phase && fresh(&s) {
                    "*"
                } else {
                    ""
                };
                lines.push(format!(
                    "{preferred}{active} · {phase_label}: {} / {}",
                    amount(data.cpu_pct, "%"),
                    amount(data.peak_mib, " MiB")
                ));
            }
        } else {
            lines.push(
                if spanish {
                    "Todavía no hay muestras."
                } else {
                    "No samples yet."
                }
                .into(),
            );
        }
    }
    Ok(lines.join("\n"))
}

fn pressure_values(
    bot: &Snapshot,
    monitor: Option<&Snapshot>,
) -> (Option<f64>, Option<f64>, Option<f64>) {
    let window = &bot.interval;
    let other =
        monitor.filter(|s| fresh(s) && (s.interval.sampled_at - window.sampled_at).abs() < 60);
    let combined = window.process_cpu_pct.map(|ours| {
        ours + other
            .and_then(|s| s.interval.process_cpu_pct)
            .unwrap_or_default()
    });
    let share = combined
        .zip(window.host_cpu_cores)
        .filter(|(_, cores)| *cores > 0)
        .map(|(v, cores)| v / f64::from(cores));
    (window.host_cpu_pct, share, window.host_memory_available_pct)
}

pub fn check_alerts(conn: &Connection, mut send: impl FnMut(&str) -> Result<()>) -> Result<()> {
    let Some(bot) = snapshot(conn, "bot")?.filter(fresh) else {
        return Ok(());
    };
    let stamp = bot.interval.sampled_at;
    if !(0..=150).contains(&(clock() - stamp)) {
        return Ok(());
    }
    let monitor = snapshot(conn, "monitor")?;
    let (host, app, memory) = pressure_values(&bot, monitor.as_ref());
    let conditions = [
        (
            "cpu",
            host.zip(app)
                .is_some_and(|(total, own)| total >= 85.0 && own >= 25.0),
        ),
        ("memory", memory.is_some_and(|pct| pct <= 15.0)),
    ];
    let mut state = db::resource_state(conn, "rust-alerts")?.unwrap_or_else(|| json!({}));
    let prior = state["sampled_at"].as_i64().unwrap_or(0);
    let mut alerts = Vec::new();
    for (kind, high) in conditions {
        let mut count = state[kind]["count"].as_u64().unwrap_or(0);
        let last = state[kind]["last_sent"].as_i64().unwrap_or(0);
        let mut sent = state[kind]["sent"].as_bool().unwrap_or(false);
        if !high {
            count = 0;
            sent = false;
        } else if stamp != prior {
            count = if (1..=90).contains(&(stamp - prior)) {
                count + 1
            } else {
                1
            };
        }
        if count >= 3 && !sent && stamp - last >= 1800 {
            alerts.push(kind);
        }
        state[kind] = json!({"count":count,"last_sent":last,"sent":sent});
    }
    state["sampled_at"] = json!(stamp);
    db::save_resource_state(conn, "rust-alerts", &state)?;
    if !alerts.is_empty() {
        send(&format!(
            "⚠️ CrazyOnes · {}\nHost CPU: {} · CrazyOnes: {} · Available RAM: {}",
            alerts.join(", "),
            amount(host, "%"),
            amount(app, "%"),
            amount(memory, "%")
        ))?;
        for kind in alerts {
            state[kind]["sent"] = json!(true);
            state[kind]["last_sent"] = json!(stamp);
        }
        db::save_resource_state(conn, "rust-alerts", &state)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn requires_three_distinct_pressure_samples_and_retries_failed_alerts() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("runtime.db");
        db::initialize(&path).unwrap();
        let conn = db::open(&path).unwrap();
        let latest = clock();
        let save = |stamp| {
            db::save_resource_state(
                &conn,
                "bot",
                &json!({
                    "sampled_at":stamp, "running":true, "phase":"idle",
                    "rss_mib":20.0, "peak_mib":25.0, "phases":{},
                    "interval":{"sampled_at":stamp,"process_cpu_pct":105.0,"host_cpu_pct":90.0,
                        "host_cpu_cores":4,"host_memory_available_pct":12.0}
                }),
            )
            .unwrap();
        };
        for stamp in [latest - 120, latest - 120, latest - 60] {
            save(stamp);
            check_alerts(&conn, |_| panic!("alerted too early")).unwrap();
        }
        save(latest);
        assert!(check_alerts(&conn, |_| anyhow::bail!("simulated Telegram outage")).is_err());
        let mut sent = 0;
        check_alerts(&conn, |message| {
            assert!(message.contains("cpu, memory"));
            sent += 1;
            Ok(())
        })
        .unwrap();
        check_alerts(&conn, |_| panic!("repeated the alert in the same episode")).unwrap();
        assert_eq!(sent, 1);
    }
}
