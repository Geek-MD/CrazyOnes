mod bot;
mod db;
mod monitor;
mod resources;
#[cfg(test)]
mod test_support;

use anyhow::{bail, Context, Result};
use clap::{Parser, Subcommand};
use serde::Deserialize;
use std::path::{Path, PathBuf};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc,
};
use std::time::{Duration, Instant};

#[derive(Parser)]
#[command(version, about)]
struct Cli {
    #[arg(long, global = true, default_value = "config.json")]
    config: PathBuf,
    #[arg(long, global = true)]
    database: Option<PathBuf>,
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Run the Apple monitor and write updates to SQLite.
    Monitor {
        #[arg(long)]
        once: bool,
        #[arg(long)]
        url: Option<String>,
        #[arg(long)]
        interval: Option<u64>,
    },
    /// Run the Telegram bot and deliver queued notifications.
    Bot,
}

#[derive(Default, Deserialize)]
struct FileConfig {
    telegram_bot_token: Option<String>,
    apple_updates_url: Option<String>,
    admin_user_id: Option<serde_json::Value>,
}

#[derive(Clone)]
struct Config {
    database: PathBuf,
    token: Option<String>,
    admin: Option<i64>,
    url: String,
    seconds: u64,
    spread: u64,
}

fn env_value(name: &str) -> Option<String> {
    std::env::var(name)
        .ok()
        .filter(|value| !value.trim().is_empty())
}

fn number(name: &str, default: u64) -> Result<u64> {
    env_value(name).map_or(Ok(default), |s| {
        s.parse().with_context(|| format!("invalid {name}"))
    })
}

impl Config {
    fn load(path: &Path, database: Option<PathBuf>) -> Result<Self> {
        let file: FileConfig = match std::fs::read(path) {
            Ok(bytes) => serde_json::from_slice(&bytes).context("reading configuration JSON")?,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => FileConfig::default(),
            Err(error) => return Err(error.into()),
        };
        let admin = env_value("ADMIN_USER_ID")
            .or_else(|| {
                file.admin_user_id.map(|value| {
                    value
                        .as_str()
                        .map(str::to_owned)
                        .unwrap_or_else(|| value.to_string())
                })
            })
            .filter(|value| !value.trim().is_empty())
            .map(|value| value.trim().parse::<i64>().context("invalid ADMIN_USER_ID"))
            .transpose()?;
        if admin.is_some_and(|id| id <= 0) {
            bail!("ADMIN_USER_ID must be a positive Telegram user ID");
        }
        let spread = number("CRAZYONES_SCAN_SPREAD_SECONDS", 0)?;
        if spread > 600 {
            bail!("CRAZYONES_SCAN_SPREAD_SECONDS must be between 0 and 600");
        }
        Ok(Self {
            database: database
                .or_else(|| env_value("CRAZYONES_DATABASE").map(PathBuf::from))
                .unwrap_or_else(|| PathBuf::from("data/crazyones.db")),
            token: env_value("TELEGRAM_BOT_TOKEN").or(file.telegram_bot_token),
            admin,
            url: env_value("APPLE_UPDATES_URL")
                .or(file.apple_updates_url)
                .unwrap_or_else(|| "https://support.apple.com/en-us/100100".to_owned()),
            seconds: number("CRAZYONES_INTERVAL", 21600)?,
            spread,
        })
    }
}

fn wait(stop: &AtomicBool, duration: Duration) {
    let until = Instant::now() + duration;
    while !stop.load(Ordering::Relaxed) {
        let remaining = until.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            break;
        }
        std::thread::sleep(remaining.min(Duration::from_secs(1)));
    }
}

fn main() -> Result<()> {
    env_logger::Builder::from_env(env_logger::Env::default().default_filter_or("info")).init();
    let cli = Cli::parse();
    let mut config = Config::load(&cli.config, cli.database)?;
    let stop = Arc::new(AtomicBool::new(false));
    let signal = Arc::clone(&stop);
    ctrlc::set_handler(move || signal.store(true, Ordering::Relaxed))?;
    db::initialize(&config.database)?;
    match cli.command {
        Command::Monitor {
            once,
            url,
            interval,
        } => {
            if let Some(url) = url {
                config.url = url;
            }
            if let Some(interval) = interval {
                config.seconds = interval;
            }
            if config.seconds == 0 {
                bail!("monitor interval must be positive");
            }
            let sampler = resources::Sampler::start("monitor", &config.database);
            while !stop.load(Ordering::Relaxed) {
                let scan = {
                    let _phase = sampler.phase("scraping");
                    monitor::scan(&config, monitor::Selection::All, false)
                };
                if once {
                    let (_, failed) = scan?;
                    if failed > 0 {
                        bail!("{failed} locale checks failed");
                    }
                    break;
                }
                if let Err(error) = scan {
                    log::error!("monitor cycle failed: {error:#}");
                }
                wait(&stop, Duration::from_secs(config.seconds));
            }
        }
        Command::Bot => {
            let token = config.token.as_deref().context("set TELEGRAM_BOT_TOKEN")?;
            if token.starts_with("123456789:ABCdef")
                || token.starts_with("YOUR_")
                || token.trim().is_empty()
            {
                bail!("set a real Telegram bot token");
            }
            bot::run(&config, token, &stop)?;
        }
    }
    Ok(())
}
