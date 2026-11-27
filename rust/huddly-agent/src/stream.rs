//! Return an RTSP URL for a Huddly IP camera using gRPC GetVideoFormats.
//!
//! Soft dependency: on any failure the caller falls back to the hardcoded
//! `rtsp://{ip}:554/main-video?width=…` template.

use std::io::{Read, Write};
use std::net::TcpStream;
use std::time::Duration;

use anyhow::{bail, Context, Result};
use regex::bytes::Regex;

/// Probe GetVideoFormats over a minimal HTTP/2-less raw gRPC unary framed
/// on an insecure channel. Huddly cameras accept classic gRPC-over-HTTP/2;
/// we speak just enough of the framing via the `grpc` HTTP/2 prior-knowledge
/// path using a tiny hand-rolled client.
pub fn get_stream_url(camera_ip: &str, width: u32, height: u32) -> Result<String> {
    let payload = grpc_get_video_formats(camera_ip).context("gRPC GetVideoFormats")?;
    let re = Regex::new(
        r"rtsp://%s:554/(?:main-video|preview-video)\?width=\d+&height=\d+",
    )
    .unwrap();
    let templates: Vec<String> = re
        .find_iter(&payload)
        .filter_map(|m| String::from_utf8(m.as_bytes().to_vec()).ok())
        .collect();
    if templates.is_empty() {
        bail!("camera did not return any RTSP URLs");
    }
    let wanted = format!("width={width}&height={height}");
    for template in &templates {
        if template.contains(&wanted) {
            return Ok(template.replace("%s", camera_ip));
        }
    }
    Ok(templates[0].replace("%s", camera_ip))
}

pub fn fallback_url(camera_ip: &str, width: u32, height: u32) -> String {
    format!("rtsp://{camera_ip}:554/main-video?width={width}&height={height}")
}

pub fn resolve_url(camera_ip: &str, width: u32, height: u32) -> String {
    get_stream_url(camera_ip, width, height)
        .unwrap_or_else(|_| fallback_url(camera_ip, width, height))
}

/// Minimal prior-knowledge HTTP/2 gRPC unary call.
///
/// Empty protobuf request → raw response bytes (unframed protobuf message).
fn grpc_get_video_formats(camera_ip: &str) -> Result<Vec<u8>> {
    // Prefer the `grpcurl`-style approach via a TCP + h2 prior knowledge is
    // heavy; instead use the same trick as Python's channel_ready + unary:
    // speak HTTP/2 preface + SETTINGS + HEADERS + DATA for empty message.
    //
    // For robustness without pulling in a full h2 stack dependency beyond
    // what we need, try connecting and using a tiny framing helper.
    h2_grpc_unary(
        camera_ip,
        50051,
        "/huddly.HuddlyService/GetVideoFormats",
        &[],
        Duration::from_secs(3),
    )
}

fn h2_grpc_unary(
    host: &str,
    port: u16,
    path: &str,
    request_proto: &[u8],
    timeout: Duration,
) -> Result<Vec<u8>> {
    let mut stream = TcpStream::connect((host, port)).context("connect gRPC")?;
    stream
        .set_read_timeout(Some(timeout))
        .context("set read timeout")?;
    stream
        .set_write_timeout(Some(timeout))
        .context("set write timeout")?;

    // HTTP/2 connection preface + empty SETTINGS
    stream.write_all(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n")?;
    stream.write_all(&h2_frame(0, 0x4, 0, 0, &[]))?; // SETTINGS
    // ACK will come from server; we also send our SETTINGS ACK later.

    // Build HEADERS (HPACK: literal never-indexed for required fields)
    let mut headers = Vec::new();
    hpack_lit(&mut headers, b":method", b"POST");
    hpack_lit(&mut headers, b":scheme", b"http");
    hpack_lit(&mut headers, b":path", path.as_bytes());
    hpack_lit(&mut headers, b":authority", format!("{host}:{port}").as_bytes());
    hpack_lit(&mut headers, b"content-type", b"application/grpc");
    hpack_lit(&mut headers, b"te", b"trailers");
    hpack_lit(&mut headers, b"user-agent", b"huddly-agent/0.1");
    // HEADERS frame, END_HEADERS, stream 1
    stream.write_all(&h2_frame(1, 0x1, 0x4, 1, &headers))?;

    // DATA: gRPC message = 1 byte compressed flag + 4 byte BE length + protobuf
    let mut grpc_msg = Vec::with_capacity(5 + request_proto.len());
    grpc_msg.push(0); // not compressed
    grpc_msg.extend_from_slice(&(request_proto.len() as u32).to_be_bytes());
    grpc_msg.extend_from_slice(request_proto);
    // DATA frame, END_STREAM
    stream.write_all(&h2_frame(1, 0x0, 0x1, 1, &grpc_msg))?;

    // Read frames until we get a DATA response (or fail)
    let mut buf = vec![0u8; 65536];
    let mut filled = 0usize;
    let deadline = std::time::Instant::now() + timeout;
    let mut response_data = Vec::new();
    let mut saw_end = false;

    while !saw_end && std::time::Instant::now() < deadline {
        match stream.read(&mut buf[filled..]) {
            Ok(0) => break,
            Ok(n) => filled += n,
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => continue,
            Err(e) if e.kind() == std::io::ErrorKind::TimedOut => break,
            Err(e) => return Err(e).context("read gRPC"),
        }
        let mut offset = 0;
        while filled - offset >= 9 {
            let len = u32::from_be_bytes([
                0,
                buf[offset],
                buf[offset + 1],
                buf[offset + 2],
            ]) as usize;
            let ftype = buf[offset + 3];
            let flags = buf[offset + 4];
            let stream_id = u32::from_be_bytes([
                buf[offset + 5] & 0x7f,
                buf[offset + 6],
                buf[offset + 7],
                buf[offset + 8],
            ]);
            if filled - offset < 9 + len {
                break;
            }
            let payload = &buf[offset + 9..offset + 9 + len];
            match ftype {
                0x4 => {
                    // SETTINGS — ACK if not already an ACK
                    if flags & 0x1 == 0 {
                        let _ = stream.write_all(&h2_frame(0, 0x4, 0x1, 0, &[]));
                    }
                }
                0x0 if stream_id == 1 => {
                    response_data.extend_from_slice(payload);
                    if flags & 0x1 != 0 {
                        saw_end = true;
                    }
                }
                0x1 if stream_id == 1 => {
                    // HEADERS — check for END_STREAM
                    if flags & 0x1 != 0 {
                        saw_end = true;
                    }
                }
                _ => {}
            }
            offset += 9 + len;
        }
        if offset > 0 {
            buf.copy_within(offset..filled, 0);
            filled -= offset;
        }
    }

    if response_data.len() < 5 {
        bail!("empty or short gRPC response ({} bytes)", response_data.len());
    }
    let msg_len = u32::from_be_bytes([
        response_data[1],
        response_data[2],
        response_data[3],
        response_data[4],
    ]) as usize;
    if response_data.len() < 5 + msg_len {
        bail!("truncated gRPC message");
    }
    Ok(response_data[5..5 + msg_len].to_vec())
}

fn h2_frame(stream_id: u32, ftype: u8, flags: u8, _sid_unused: u32, payload: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(9 + payload.len());
    let len = payload.len() as u32;
    out.push(((len >> 16) & 0xff) as u8);
    out.push(((len >> 8) & 0xff) as u8);
    out.push((len & 0xff) as u8);
    out.push(ftype);
    out.push(flags);
    // Use the stream_id argument (first param) — keep signature clear.
    let sid = stream_id;
    out.push(((sid >> 24) & 0x7f) as u8);
    out.push(((sid >> 16) & 0xff) as u8);
    out.push(((sid >> 8) & 0xff) as u8);
    out.push((sid & 0xff) as u8);
    out.extend_from_slice(payload);
    let _ = _sid_unused;
    out
}

fn hpack_lit(out: &mut Vec<u8>, name: &[u8], value: &[u8]) {
    // Literal Header Field Never Indexed — New Name (0b0001_0000)
    out.push(0x10);
    encode_hpack_string(out, name);
    encode_hpack_string(out, value);
}

fn encode_hpack_string(out: &mut Vec<u8>, s: &[u8]) {
    // HPACK string: 0xxxxxxx length (7-bit) for short strings
    assert!(s.len() < 127);
    out.push(s.len() as u8);
    out.extend_from_slice(s);
}

pub fn run_cli(camera_ip: &str, width: u32, height: u32) -> Result<()> {
    match get_stream_url(camera_ip, width, height) {
        Ok(url) => {
            println!("{url}");
            Ok(())
        }
        Err(exc) => {
            eprintln!("failed to query camera: {exc:#}");
            std::process::exit(1);
        }
    }
}
