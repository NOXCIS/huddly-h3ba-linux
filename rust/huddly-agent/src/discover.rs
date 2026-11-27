//! Discover a Huddly IP camera on the H3BA lan78xx interface.

use std::net::{Ipv4Addr, SocketAddr, UdpSocket};
use std::path::Path;
use std::process::Command;
use std::time::Duration;

use anyhow::{bail, Result};
use regex::Regex;

const WSDISCOVERY_PROBE: &[u8] = br#"<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope" xmlns:wsa="http://schemas.xmlsoap.org/ws/2004/08/addressing" xmlns:tns="http://schemas.xmlsoap.org/ws/2005/04/discovery">
<soap:Header><wsa:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</wsa:Action>
<wsa:MessageID>uuid:huddly-probe</wsa:MessageID><wsa:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</wsa:To></soap:Header>
<soap:Body><tns:Probe><tns:Types>dn:NetworkVideoTransmitter</tns:Types></tns:Probe></soap:Body></soap:Envelope>"#;

const SO_BINDTODEVICE: libc::c_int = 25;

pub fn find_h3ba_iface() -> Option<String> {
    let net = Path::new("/sys/class/net");
    let mut names: Vec<_> = std::fs::read_dir(net)
        .ok()?
        .filter_map(|e| e.ok())
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .filter(|n| n != "lo")
        .collect();
    names.sort();
    for iface in names {
        let vendor = net.join(&iface).join("device/../idVendor");
        let product = net.join(&iface).join("device/../idProduct");
        let vid = std::fs::read_to_string(&vendor).ok()?.trim().to_string();
        let pid = std::fs::read_to_string(&product).ok()?.trim().to_string();
        if vid == "2bd9" && pid == "ba5e" {
            return Some(iface);
        }
    }
    None
}

pub fn iface_host_ip(iface: &str) -> String {
    let out = Command::new("ip")
        .args(["-4", "-o", "addr", "show", "dev", iface])
        .output()
        .ok();
    let Some(out) = out else {
        return "169.254.1.1".into();
    };
    let text = String::from_utf8_lossy(&out.stdout);
    let re = Regex::new(r"inet (\S+)").unwrap();
    for line in text.lines() {
        if let Some(caps) = re.captures(line) {
            let addr = caps[1].split('/').next().unwrap_or("169.254.1.1");
            return addr.to_string();
        }
    }
    "169.254.1.1".into()
}

pub fn discover_camera_ip(iface: &str, host_ip: &str, timeout: Duration) -> Option<String> {
    let sock = UdpSocket::bind((host_ip, 0)).ok()?;
    sock.set_reuse_address(true).ok()?;
    // SO_BINDTODEVICE
    let iface_c = std::ffi::CString::new(iface).ok()?;
    unsafe {
        let rc = libc::setsockopt(
            sock.as_raw_fd_compat(),
            libc::SOL_SOCKET,
            SO_BINDTODEVICE,
            iface_c.as_ptr() as *const _,
            iface_c.as_bytes_with_nul().len() as libc::socklen_t,
        );
        if rc != 0 {
            return None;
        }
    }
    sock.send_to(WSDISCOVERY_PROBE, ("239.255.255.250", 3702))
        .ok()?;
    sock.set_read_timeout(Some(timeout)).ok()?;
    let mut buf = [0u8; 65535];
    loop {
        match sock.recv_from(&mut buf) {
            Ok((_, addr)) => {
                let ip = addr.ip().to_string();
                if ip.starts_with("169.254.") {
                    return Some(ip);
                }
            }
            Err(_) => return None,
        }
    }
}

trait AsRawFdCompat {
    fn as_raw_fd_compat(&self) -> libc::c_int;
}

impl AsRawFdCompat for UdpSocket {
    fn as_raw_fd_compat(&self) -> libc::c_int {
        use std::os::fd::AsRawFd;
        self.as_raw_fd()
    }
}

trait SetReuseAddress {
    fn set_reuse_address(&self, reuse: bool) -> std::io::Result<()>;
}

impl SetReuseAddress for UdpSocket {
    fn set_reuse_address(&self, reuse: bool) -> std::io::Result<()> {
        use std::os::fd::AsRawFd;
        let val: libc::c_int = if reuse { 1 } else { 0 };
        let rc = unsafe {
            libc::setsockopt(
                self.as_raw_fd(),
                libc::SOL_SOCKET,
                libc::SO_REUSEADDR,
                &val as *const _ as *const _,
                std::mem::size_of_val(&val) as libc::socklen_t,
            )
        };
        if rc == 0 {
            Ok(())
        } else {
            Err(std::io::Error::last_os_error())
        }
    }
}

pub fn run_cli(iface: Option<String>) -> Result<()> {
    let iface = match iface.or_else(find_h3ba_iface) {
        Some(i) => i,
        None => {
            bail!("H3BA network interface not found. Is the adapter plugged in?");
        }
    };
    let host_ip = iface_host_ip(&iface);
    match discover_camera_ip(&iface, &host_ip, Duration::from_secs(2)) {
        Some(ip) => {
            println!("{ip}");
            Ok(())
        }
        None => {
            eprintln!("No camera found on {iface} ({host_ip}).");
            std::process::exit(2);
        }
    }
}

#[allow(dead_code)]
pub fn multicast_addr() -> SocketAddr {
    SocketAddr::from((Ipv4Addr::new(239, 255, 255, 250), 3702))
}

pub fn has_ipv4(iface: &str) -> bool {
    Command::new("ip")
        .args(["-4", "addr", "show", "dev", iface])
        .output()
        .map(|o| String::from_utf8_lossy(&o.stdout).contains("inet "))
        .unwrap_or(false)
}

pub fn ensure_addr(iface: &str, host_addr: &str) {
    if has_ipv4(iface) {
        return;
    }
    let _ = Command::new("ip")
        .args(["addr", "add", host_addr, "dev", iface])
        .output();
}
