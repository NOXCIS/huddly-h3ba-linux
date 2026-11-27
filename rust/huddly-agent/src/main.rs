//! Unified Huddly H3BA userspace runtime.
//!
//! systemd resolves helper names to this binary through symlinks:
//! `h3ba-relay`, `huddly-uvc-feed`, `h3ba-discover`, `h3ba-stream`.
//! `argv[0]` selects the implementation; `huddly-agent <name>` is the
//! explicit form.

mod discover;
mod frame;
mod relay;
mod session;
mod stream;
mod util;
mod uvc_feed;

use std::path::Path;

use anyhow::Result;

#[tokio::main]
async fn main() -> Result<()> {
    let argv0 = std::env::args().next().unwrap_or_default();
    let program = Path::new(&argv0)
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or("huddly-agent")
        .to_string();
    let args: Vec<String> = std::env::args().skip(1).collect();
    init_logging();

    match program.as_str() {
        "h3ba-relay" => relay::run().await,
        "huddly-uvc-feed" => uvc_feed::run(&args),
        "h3ba-discover" => discover_cli(&args),
        "h3ba-stream" => stream_cli(&args),
        _ => run_agent(&args).await,
    }
}

async fn run_agent(args: &[String]) -> Result<()> {
    let Some(command) = args.first() else {
        print_help();
        return Ok(());
    };
    match command.as_str() {
        "relay" | "h3ba-relay" => relay::run().await,
        "uvc-feed" | "huddly-uvc-feed" => uvc_feed::run(&args[1..]),
        "discover" | "h3ba-discover" => discover_cli(&args[1..]),
        "stream" | "h3ba-stream" => stream_cli(&args[1..]),
        "version" | "--version" | "-V" => {
            println!("huddly-agent {}", env!("CARGO_PKG_VERSION"));
            Ok(())
        }
        "help" | "--help" | "-h" => {
            print_help();
            Ok(())
        }
        other => {
            eprintln!("unknown command: {other}");
            print_help();
            std::process::exit(2);
        }
    }
}

fn discover_cli(args: &[String]) -> Result<()> {
    let mut iface = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--iface" => {
                i += 1;
                iface = args.get(i).cloned();
            }
            "-h" | "--help" => {
                eprintln!("usage: h3ba-discover [--iface IFACE]");
                return Ok(());
            }
            other => {
                eprintln!("unknown argument: {other}");
                std::process::exit(2);
            }
        }
        i += 1;
    }
    discover::run_cli(iface)
}

fn stream_cli(args: &[String]) -> Result<()> {
    let mut width = 1280u32;
    let mut height = 720u32;
    let mut camera_ip = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--width" => {
                i += 1;
                width = args
                    .get(i)
                    .and_then(|s| s.parse().ok())
                    .unwrap_or(width);
            }
            "--height" => {
                i += 1;
                height = args
                    .get(i)
                    .and_then(|s| s.parse().ok())
                    .unwrap_or(height);
            }
            "-h" | "--help" => {
                eprintln!("usage: h3ba-stream CAMERA_IP [--width N] [--height N]");
                return Ok(());
            }
            other if !other.starts_with('-') && camera_ip.is_none() => {
                camera_ip = Some(other.to_string());
            }
            other => {
                eprintln!("unknown argument: {other}");
                std::process::exit(2);
            }
        }
        i += 1;
    }
    let Some(ip) = camera_ip else {
        eprintln!("usage: h3ba-stream CAMERA_IP [--width N] [--height N]");
        std::process::exit(2);
    };
    stream::run_cli(&ip, width, height)
}

fn init_logging() {
    let filter = tracing_subscriber::EnvFilter::try_from_default_env()
        .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info"));
    tracing_subscriber::fmt()
        .with_env_filter(filter)
        .with_target(false)
        .with_writer(std::io::stdout)
        .init();
}

fn print_help() {
    println!(
        "huddly-agent {} — Huddly H3BA userspace\n\n\
         Commands (also via argv0 symlink):\n\
           relay | h3ba-relay          RTSP→MJPEG relay + v4l2loopback mirror\n\
           uvc-feed | huddly-uvc-feed  Virtual UVC gadget feeder\n\
           discover | h3ba-discover    WS-Discovery camera IP\n\
           stream | h3ba-stream        gRPC GetVideoFormats → RTSP URL\n\
           version                     Print version\n",
        env!("CARGO_PKG_VERSION")
    );
}
