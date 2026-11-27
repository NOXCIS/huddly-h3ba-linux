//! Feed the virtual Huddly UVC gadget from h3ba-relay's MJPEG endpoint.
//!
//! Userspace half of usb_f_uvcbulk: open g_uvc OUTPUT, STREAMON, answer UVC
//! control events, and refill mmap buffers from http://127.0.0.1:8766/stream.mjpg.

use std::collections::HashMap;
use std::fs::OpenOptions;
use std::io::{Read, Write};
use std::net::TcpStream;
use std::os::fd::{AsRawFd, FromRawFd, IntoRawFd, OwnedFd, RawFd};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use anyhow::{bail, Context, Result};
use clap::Parser;
use libc::{c_int, c_void, mmap, munmap, MAP_SHARED, PROT_READ, PROT_WRITE};
use nix::errno::Errno;
use tracing::info;

const JPEG_MAX: usize = 1 << 20;
const PROBE_SIZE: usize = 34;

const V4L2_BUF_TYPE_VIDEO_OUTPUT: u32 = 2;
const V4L2_MEMORY_MMAP: u32 = 1;
const V4L2_PIX_FMT_MJPEG: u32 = 0x4750_4a4d; // 'MJPG'
const V4L2_FIELD_NONE: u32 = 1;

const V4L2_EVENT_PRIVATE_START: u32 = 0x0800_0000;
const UVC_EVENT_CONNECT: u32 = V4L2_EVENT_PRIVATE_START;
const UVC_EVENT_DISCONNECT: u32 = V4L2_EVENT_PRIVATE_START + 1;
const UVC_EVENT_STREAMON: u32 = V4L2_EVENT_PRIVATE_START + 2;
const UVC_EVENT_STREAMOFF: u32 = V4L2_EVENT_PRIVATE_START + 3;
const UVC_EVENT_SETUP: u32 = V4L2_EVENT_PRIVATE_START + 4;
const UVC_EVENT_DATA: u32 = V4L2_EVENT_PRIVATE_START + 5;

const USB_TYPE_CLASS: u8 = 0x20;
const USB_DIR_IN: u8 = 0x80;
const UVC_GET_CUR: u8 = 0x81;
const UVC_GET_MIN: u8 = 0x82;
const UVC_GET_MAX: u8 = 0x83;
const UVC_GET_RES: u8 = 0x84;
const UVC_GET_LEN: u8 = 0x85;
const UVC_GET_INFO: u8 = 0x86;
const UVC_GET_DEF: u8 = 0x87;
const UVC_VS_PROBE_CONTROL: u8 = 0x01;
const UVC_VS_COMMIT_CONTROL: u8 = 0x02;
const UVC_INTF_STREAMING: u8 = 1;
const UVC_INTF_CONTROL: u8 = 0;
const UVC_UNIT_CT: u8 = 1;
const UVC_UNIT_XU_AUTOZOOM: u8 = 4;
const UVC_UNIT_XU_GENIUS: u8 = 5;

fn ioc(dir: u32, typ: u8, nr: u32, size: u32) -> u64 {
    const NONE: u32 = 0;
    const WRITE: u32 = 1;
    const READ: u32 = 2;
    let _ = (NONE, WRITE, READ);
    ((dir as u64) << 30) | ((typ as u64) << 8) | (nr as u64) | ((size as u64) << 16)
}

fn ior<T>(typ: u8, nr: u32) -> u64 {
    ioc(2, typ, nr, std::mem::size_of::<T>() as u32)
}
fn iow<T>(typ: u8, nr: u32) -> u64 {
    ioc(1, typ, nr, std::mem::size_of::<T>() as u32)
}
fn iowr<T>(typ: u8, nr: u32) -> u64 {
    ioc(3, typ, nr, std::mem::size_of::<T>() as u32)
}

#[repr(C)]
struct V4l2Capability {
    driver: [u8; 16],
    card: [u8; 32],
    bus_info: [u8; 32],
    version: u32,
    capabilities: u32,
    device_caps: u32,
    reserved: [u32; 3],
}

#[repr(C)]
struct V4l2PixFormat {
    width: u32,
    height: u32,
    pixelformat: u32,
    field: u32,
    bytesperline: u32,
    sizeimage: u32,
    colorspace: u32,
    priv_: u32,
    flags: u32,
    ycbcr_enc: u32,
    quantization: u32,
    xfer_func: u32,
}

#[repr(C)]
struct V4l2Format {
    type_: u32,
    // Kernel union is 8-byte aligned; pad to match sizeof/ioctl encoding.
    _pad: u32,
    pix: V4l2PixFormat,
    _tail: [u8; 200 - std::mem::size_of::<V4l2PixFormat>()],
}

#[repr(C)]
struct V4l2Requestbuffers {
    count: u32,
    type_: u32,
    memory: u32,
    capabilities: u32,
    flags: u8,
    reserved: [u8; 3],
}

#[repr(C)]
struct V4l2Timecode {
    type_: u32,
    flags: u32,
    frames: u8,
    seconds: u8,
    minutes: u8,
    hours: u8,
    userbits: [u8; 4],
}

#[repr(C)]
struct V4l2Buffer {
    index: u32,
    type_: u32,
    bytesused: u32,
    flags: u32,
    field: u32,
    timestamp: [i64; 2],
    timecode: V4l2Timecode,
    sequence: u32,
    memory: u32,
    m: u64,
    length: u32,
    reserved2: u32,
    request_fd: i32,
}

#[repr(C)]
struct V4l2Event {
    type_: u32,
    _u_pad: u32,
    u: [u8; 64],
    pending: u32,
    sequence: u32,
    timestamp: [i64; 2],
    id: u32,
    reserved: [u32; 8],
}

#[repr(C)]
struct V4l2EventSubscription {
    type_: u32,
    id: u32,
    flags: u32,
    reserved: [u32; 5],
}

#[repr(C)]
struct V4l2Fmtdesc {
    index: u32,
    type_: u32,
    flags: u32,
    description: [u8; 32],
    pixelformat: u32,
    mbus_code: u32,
    reserved: [u32; 3],
}

#[repr(C, packed)]
struct UsbCtrlrequest {
    b_request_type: u8,
    b_request: u8,
    w_value: u16,
    w_index: u16,
    w_length: u16,
}

#[repr(C, packed)]
struct UvcRequestData {
    length: i32,
    data: [u8; 60],
}

fn ioctl_mut<T>(fd: RawFd, req: u64, arg: &mut T) -> std::io::Result<()> {
    let rc = unsafe { libc::ioctl(fd, req as _, arg as *mut T as *mut c_void) };
    if rc < 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn ioctl_val(fd: RawFd, req: u64, arg: c_int) -> std::io::Result<()> {
    let mut v = arg;
    ioctl_mut(fd, req, &mut v)
}

fn cstr_field(bytes: &[u8]) -> String {
    let end = bytes.iter().position(|&b| b == 0).unwrap_or(bytes.len());
    String::from_utf8_lossy(&bytes[..end]).into_owned()
}

fn pack_probe(fmt_index: u8, frame_index: u8, interval: u32, max_frame: u32, max_payload: u32) -> [u8; PROBE_SIZE] {
    let mut out = [0u8; PROBE_SIZE];
    // <HBBIHHHHHIIIBBBB
    out[0..2].copy_from_slice(&0u16.to_le_bytes());
    out[2] = fmt_index;
    out[3] = frame_index;
    out[4..8].copy_from_slice(&interval.to_le_bytes());
    // zeros for rates/quality/window/delay
    out[18..22].copy_from_slice(&max_frame.to_le_bytes());
    out[22..26].copy_from_slice(&max_payload.to_le_bytes());
    out
}

struct XuEntry {
    length: usize,
    get_set: bool,
    default: Vec<u8>,
    maximum: Vec<u8>,
}

fn xu_controls() -> HashMap<u8, HashMap<u8, XuEntry>> {
    let mut autozoom = HashMap::new();
    autozoom.insert(0x09, XuEntry { length: 1, get_set: false, default: vec![0x01], maximum: vec![0x01] });
    autozoom.insert(0x0a, XuEntry { length: 1, get_set: true, default: vec![0x00], maximum: vec![0x01] });
    autozoom.insert(0x0b, XuEntry { length: 1, get_set: true, default: vec![0x00], maximum: vec![0x02] });
    autozoom.insert(0x13, XuEntry {
        length: 8,
        get_set: false,
        default: vec![0, 5, 6, 1, 0, 0, 0, 0],
        maximum: vec![0; 8],
    });
    let mut genius = HashMap::new();
    genius.insert(0x02, XuEntry { length: 1, get_set: true, default: vec![0x00], maximum: vec![0x01] });
    genius.insert(0x07, XuEntry { length: 1, get_set: true, default: vec![0x00], maximum: vec![0x02] });
    genius.insert(0x08, XuEntry { length: 1, get_set: false, default: vec![0x00], maximum: vec![0xff] });
    let mut ct = HashMap::new();
    ct.insert(0x01, XuEntry { length: 1, get_set: true, default: vec![0x00], maximum: vec![0x00] });
    ct.insert(0x0b, XuEntry { length: 2, get_set: true, default: vec![0x00, 0x00], maximum: vec![0x64, 0x00] });
    let mut root = HashMap::new();
    root.insert(UVC_UNIT_XU_AUTOZOOM, autozoom);
    root.insert(UVC_UNIT_XU_GENIUS, genius);
    root.insert(UVC_UNIT_CT, ct);
    root
}

struct MjpegSource {
    frame: Mutex<(Vec<u8>, u64)>,
    stop: AtomicBool,
}

impl MjpegSource {
    fn new() -> Arc<Self> {
        Arc::new(Self {
            frame: Mutex::new((Vec::new(), 0)),
            stop: AtomicBool::new(false),
        })
    }

    fn latest(&self) -> (Vec<u8>, u64) {
        self.frame.lock().unwrap().clone()
    }

    fn set_frame(&self, frame: Vec<u8>) {
        let mut g = self.frame.lock().unwrap();
        g.0 = frame;
        g.1 += 1;
    }

    fn run(self: &Arc<Self>, url: String) {
        let mut backoff = 1u64;
        let mut connected = false;
        while !self.stop.load(Ordering::Relaxed) {
            match pull_mjpeg(&url, self) {
                Ok(()) => {
                    if connected {
                        info!("relay source lost; retrying");
                        connected = false;
                    }
                }
                Err(e) => {
                    if connected {
                        info!("relay source lost ({e:#}); retrying");
                        connected = false;
                    }
                }
            }
            if !connected {
                // first successful connect logged inside pull
            }
            thread::sleep(Duration::from_secs(backoff));
            backoff = (backoff * 2).min(15);
            // Mark connected after a successful pull returns cleanly? pull loops until EOF.
            let _ = connected;
            if self.frame.lock().unwrap().1 > 0 {
                connected = true;
                backoff = 1;
            }
        }
    }
}

fn pull_mjpeg(url: &str, src: &MjpegSource) -> Result<()> {
    // Minimal HTTP GET — url is always http://127.0.0.1:8766/stream.mjpg
    let (host, port, path) = parse_http_url(url)?;
    let mut stream = TcpStream::connect((host.as_str(), port)).context("connect relay")?;
    stream.set_read_timeout(Some(Duration::from_secs(10)))?;
    write!(
        stream,
        "GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
    )?;
    let mut buf = Vec::new();
    let mut tmp = [0u8; 65536];
    // Skip HTTP headers
    loop {
        let n = stream.read(&mut tmp)?;
        if n == 0 {
            bail!("relay closed before headers");
        }
        buf.extend_from_slice(&tmp[..n]);
        if let Some(pos) = find_bytes(&buf, b"\r\n\r\n") {
            buf = buf[pos + 4..].to_vec();
            break;
        }
        if buf.len() > 64 * 1024 {
            bail!("HTTP headers too large");
        }
    }
    info!("relay source connected");
    loop {
        if src.stop.load(Ordering::Relaxed) {
            break;
        }
        let n = match stream.read(&mut tmp) {
            Ok(0) => bail!("relay closed stream"),
            Ok(n) => n,
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock
                || e.kind() == std::io::ErrorKind::TimedOut =>
            {
                continue;
            }
            Err(e) => return Err(e.into()),
        };
        buf.extend_from_slice(&tmp[..n]);
        if buf.len() > 4 * JPEG_MAX {
            buf = buf[buf.len() - JPEG_MAX..].to_vec();
        }
        scan_jpegs(&mut buf, src);
        if let Some(idx) = rfind_soi(&buf) {
            if idx > 0 {
                buf = buf[idx..].to_vec();
            }
        }
    }
    Ok(())
}

fn parse_http_url(url: &str) -> Result<(String, u16, String)> {
    let rest = url
        .strip_prefix("http://")
        .context("only http:// relay URLs supported")?;
    let (hostport, path) = rest.split_once('/').unwrap_or((rest, ""));
    let path = format!("/{path}");
    let (host, port) = if let Some((h, p)) = hostport.split_once(':') {
        (h.to_string(), p.parse().unwrap_or(80))
    } else {
        (hostport.to_string(), 80)
    };
    Ok((host, port, path))
}

fn find_bytes(hay: &[u8], needle: &[u8]) -> Option<usize> {
    hay.windows(needle.len()).position(|w| w == needle)
}

fn rfind_soi(buf: &[u8]) -> Option<usize> {
    buf.windows(3)
        .rposition(|w| w == [0xff, 0xd8, 0xff])
}

fn scan_jpegs(buf: &mut Vec<u8>, src: &MjpegSource) {
    let mut start = 0;
    loop {
        let Some(soi) = find_bytes(&buf[start..], &[0xff, 0xd8, 0xff]) else {
            return;
        };
        let soi = start + soi;
        let Some(eoi_rel) = find_bytes(&buf[soi + 3..], &[0xff, 0xd9]) else {
            return;
        };
        let eoi = soi + 3 + eoi_rel;
        let frame = buf[soi..eoi + 2].to_vec();
        start = eoi + 2;
        if frame.len() > JPEG_MAX {
            continue;
        }
        src.set_frame(frame);
    }
}

struct UvcGadget {
    fd: OwnedFd,
    width: u32,
    height: u32,
    buffers: u32,
    frame_interval: u32,
    verbose: bool,
    bufs: Vec<(*mut u8, usize)>,
    queued: usize,
    frames_sent: u64,
    last_frame: Vec<u8>,
    source: Option<Arc<MjpegSource>>,
    xu_cache: HashMap<(u8, u8), Vec<u8>>,
    pending_vc_set: Option<(u8, u8, usize)>,
    fmt_index: u8,
    xu: HashMap<u8, HashMap<u8, XuEntry>>,
    driver: String,
    bus: String,
}

unsafe impl Send for UvcGadget {}

impl UvcGadget {
    fn open(dev: &str, width: u32, height: u32, buffers: u32, frame_interval: u32, verbose: bool) -> Result<Self> {
        let file = OpenOptions::new().read(true).write(true).open(dev)?;
        // Set O_NONBLOCK
        let fd = file.into_raw_fd();
        let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
        unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) };
        let fd = unsafe { OwnedFd::from_raw_fd(fd) };

        let mut cap = unsafe { std::mem::zeroed::<V4l2Capability>() };
        ioctl_mut(fd.as_raw_fd(), ior::<V4l2Capability>(b'V', 0), &mut cap)?;
        let driver = cstr_field(&cap.driver);
        let bus = cstr_field(&cap.bus_info);
        Ok(Self {
            fd,
            width,
            height,
            buffers,
            frame_interval,
            verbose,
            bufs: Vec::new(),
            queued: 0,
            frames_sent: 0,
            last_frame: Vec::new(),
            source: None,
            xu_cache: HashMap::new(),
            pending_vc_set: None,
            fmt_index: 2,
            xu: xu_controls(),
            driver,
            bus,
        })
    }

    fn log(&self, msg: &str) {
        let now = chrono_like_now();
        println!("[{now}] {msg}");
        let _ = std::io::stdout().flush();
    }

    fn setup_stream(&mut self) -> Result<()> {
        let mut fmt = unsafe { std::mem::zeroed::<V4l2Format>() };
        fmt.type_ = V4L2_BUF_TYPE_VIDEO_OUTPUT;
        fmt.pix.width = self.width;
        fmt.pix.height = self.height;
        fmt.pix.pixelformat = V4L2_PIX_FMT_MJPEG;
        fmt.pix.field = V4L2_FIELD_NONE;
        fmt.pix.sizeimage = JPEG_MAX as u32;
        ioctl_mut(self.fd.as_raw_fd(), iowr::<V4l2Format>(b'V', 5), &mut fmt)?;
        if fmt.pix.pixelformat != V4L2_PIX_FMT_MJPEG {
            bail!("gadget refused MJPEG");
        }
        self.log(&format!(
            "format {}x{} MJPG sizeimage={}",
            fmt.pix.width, fmt.pix.height, fmt.pix.sizeimage
        ));

        let mut rb = unsafe { std::mem::zeroed::<V4l2Requestbuffers>() };
        rb.count = self.buffers;
        rb.type_ = V4L2_BUF_TYPE_VIDEO_OUTPUT;
        rb.memory = V4L2_MEMORY_MMAP;
        ioctl_mut(self.fd.as_raw_fd(), iowr::<V4l2Requestbuffers>(b'V', 8), &mut rb)?;

        let deadline = Instant::now() + Duration::from_secs(10);
        while self.last_frame.is_empty() && Instant::now() < deadline {
            if let Some(src) = &self.source {
                let (frame, _) = src.latest();
                if !frame.is_empty() {
                    self.last_frame = frame;
                    self.log(&format!(
                        "first relay frame {}B, priming buffers",
                        self.last_frame.len()
                    ));
                    break;
                }
            }
            thread::sleep(Duration::from_millis(50));
        }
        if self.last_frame.is_empty() {
            self.log("no relay frame yet — queueing empty priming buffers");
        }

        for i in 0..rb.count {
            let mut b = unsafe { std::mem::zeroed::<V4l2Buffer>() };
            b.index = i;
            b.type_ = V4L2_BUF_TYPE_VIDEO_OUTPUT;
            b.memory = V4L2_MEMORY_MMAP;
            ioctl_mut(self.fd.as_raw_fd(), iowr::<V4l2Buffer>(b'V', 9), &mut b)?;
            let addr = unsafe {
                mmap(
                    std::ptr::null_mut(),
                    b.length as usize,
                    PROT_READ | PROT_WRITE,
                    MAP_SHARED,
                    self.fd.as_raw_fd(),
                    b.m as i64,
                )
            };
            if addr.is_null() || addr == libc::MAP_FAILED {
                bail!("mmap of gadget buffer failed");
            }
            let ptr = addr as *mut u8;
            let n = self.last_frame.len().min(b.length as usize);
            if n > 0 {
                unsafe {
                    std::ptr::copy_nonoverlapping(self.last_frame.as_ptr(), ptr, n);
                }
            }
            b.bytesused = n as u32;
            self.bufs.push((ptr, b.length as usize));
            self.qbuf(&mut b)?;
        }
        ioctl_val(
            self.fd.as_raw_fd(),
            iow::<c_int>(b'V', 18),
            V4L2_BUF_TYPE_VIDEO_OUTPUT as c_int,
        )?;
        self.log(&format!("queued {} buffers, streaming", rb.count));
        Ok(())
    }

    fn subscribe_all(&mut self) {
        for ev in UVC_EVENT_CONNECT..=UVC_EVENT_DATA {
            let mut sub = unsafe { std::mem::zeroed::<V4l2EventSubscription>() };
            sub.type_ = ev;
            if let Err(e) = ioctl_mut(
                self.fd.as_raw_fd(),
                iow::<V4l2EventSubscription>(b'V', 90),
                &mut sub,
            ) {
                self.log(&format!("subscribe {ev:#x}: {e}"));
            }
        }
    }

    fn qbuf(&mut self, b: &mut V4l2Buffer) -> Result<()> {
        ioctl_mut(self.fd.as_raw_fd(), iowr::<V4l2Buffer>(b'V', 15), b)?;
        self.queued += 1;
        Ok(())
    }

    fn pump(&mut self) -> &'static str {
        let mut b = unsafe { std::mem::zeroed::<V4l2Buffer>() };
        b.type_ = V4L2_BUF_TYPE_VIDEO_OUTPUT;
        b.memory = V4L2_MEMORY_MMAP;
        match ioctl_mut(self.fd.as_raw_fd(), iowr::<V4l2Buffer>(b'V', 17), &mut b) {
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => return "empty",
            Err(e) => {
                self.log(&format!("DQBUF: {e}"));
                return "reset";
            }
            Ok(()) => {}
        }
        self.queued = self.queued.saturating_sub(1);
        if let Some(src) = &self.source {
            let (frame, _) = src.latest();
            if !frame.is_empty() {
                self.last_frame = frame;
            }
        }
        let (addr, length) = self.bufs[b.index as usize];
        let n = self.last_frame.len().min(length);
        if n > 0 {
            unsafe {
                std::ptr::copy_nonoverlapping(self.last_frame.as_ptr(), addr, n);
            }
        }
        b.bytesused = n as u32;
        b.flags = 0;
        if let Err(e) = self.qbuf(&mut b) {
            self.log(&format!("QBUF buf {}: {e}", b.index));
            return "reset";
        }
        if n > 0 {
            self.frames_sent += 1;
        }
        "ok"
    }

    fn recover_stream(&mut self) -> bool {
        self.log("recovering gadget stream queue");
        if let Err(e) = ioctl_val(
            self.fd.as_raw_fd(),
            iow::<c_int>(b'V', 19),
            V4L2_BUF_TYPE_VIDEO_OUTPUT as c_int,
        ) {
            self.log(&format!("STREAMOFF during recovery: {e}"));
            if e.raw_os_error() == Some(Errno::ENODEV as i32) {
                return false;
            }
        }
        self.queued = 0;
        let mut drained = 0;
        loop {
            let mut b = unsafe { std::mem::zeroed::<V4l2Buffer>() };
            b.type_ = V4L2_BUF_TYPE_VIDEO_OUTPUT;
            b.memory = V4L2_MEMORY_MMAP;
            if ioctl_mut(self.fd.as_raw_fd(), iowr::<V4l2Buffer>(b'V', 17), &mut b).is_err() {
                break;
            }
            drained += 1;
        }
        let nbufs = self.bufs.len();
        for i in 0..nbufs {
            let (addr, length) = self.bufs[i];
            let n = self.last_frame.len().min(length);
            if n > 0 {
                unsafe {
                    std::ptr::copy_nonoverlapping(self.last_frame.as_ptr(), addr, n);
                }
            }
            let mut b = unsafe { std::mem::zeroed::<V4l2Buffer>() };
            b.index = i as u32;
            b.type_ = V4L2_BUF_TYPE_VIDEO_OUTPUT;
            b.memory = V4L2_MEMORY_MMAP;
            b.bytesused = n as u32;
            if let Err(e) = self.qbuf(&mut b) {
                self.log(&format!("requeue {i}: {e}"));
                return false;
            }
        }
        if let Err(e) = ioctl_val(
            self.fd.as_raw_fd(),
            iow::<c_int>(b'V', 18),
            V4L2_BUF_TYPE_VIDEO_OUTPUT as c_int,
        ) {
            self.log(&format!("STREAMON during recovery: {e}"));
            return false;
        }
        self.log(&format!(
            "recovered: drained {drained}, requeued {} buffers",
            self.bufs.len()
        ));
        true
    }

    fn send_response(&mut self, data: &[u8]) {
        let mut req = unsafe { std::mem::zeroed::<UvcRequestData>() };
        let n = data.len().min(60);
        req.length = n as i32;
        req.data[..n].copy_from_slice(&data[..n]);
        for attempt in 0..40 {
            match ioctl_mut(
                self.fd.as_raw_fd(),
                iow::<UvcRequestData>(b'U', 1),
                &mut req,
            ) {
                Ok(()) => break,
                Err(e) if e.raw_os_error() == Some(Errno::EBUSY as i32) && attempt + 1 < 40 => {
                    thread::sleep(Duration::from_millis(5));
                    continue;
                }
                Err(e) => {
                    self.log(&format!("UVCIOC_SEND_RESPONSE failed: {e}"));
                    return;
                }
            }
        }
        if self.verbose {
            self.log(&format!(
                "response len={n} data={}",
                hex::encode(&data[..n])
            ));
        }
    }

    fn drain_events(&mut self) {
        loop {
            let mut ev = unsafe { std::mem::zeroed::<V4l2Event>() };
            match ioctl_mut(self.fd.as_raw_fd(), ior::<V4l2Event>(b'V', 89), &mut ev) {
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => return,
                Err(e) if e.raw_os_error() == Some(Errno::ENOENT as i32) => return,
                Err(e) => {
                    self.log(&format!("DQEVENT: {e}"));
                    return;
                }
                Ok(()) => {}
            }
            if self.verbose {
                self.log(&format!("event type={:#x}", ev.type_));
            }
            if let Err(e) = self.handle_event(&ev) {
                self.log(&format!("event {:#x} handler: {e}", ev.type_));
            }
        }
    }

    fn handle_event(&mut self, ev: &V4l2Event) -> Result<()> {
        match ev.type_ {
            UVC_EVENT_SETUP => {
                let ctrl = unsafe {
                    std::ptr::read_unaligned(ev.u.as_ptr() as *const UsbCtrlrequest)
                };
                self.handle_setup(&ctrl);
            }
            UVC_EVENT_DATA => {
                if let Some((unit, sel, length)) = self.pending_vc_set.take() {
                    let ud = unsafe {
                        std::ptr::read_unaligned(ev.u.as_ptr() as *const UvcRequestData)
                    };
                    let n = (ud.length.max(0) as usize).min(length).min(ud.data.len());
                    self.xu_cache.insert((unit, sel), ud.data[..n].to_vec());
                }
                self.send_response(&[]);
            }
            UVC_EVENT_STREAMON => self.log("host stream on"),
            UVC_EVENT_STREAMOFF => self.log("host stream off (bulk: continuing)"),
            UVC_EVENT_CONNECT => {
                let speed = i32::from_le_bytes(ev.u[0..4].try_into().unwrap());
                self.log(&format!("host connected (usb speed code {speed})"));
            }
            UVC_EVENT_DISCONNECT => self.log("host disconnected"),
            _ => {}
        }
        Ok(())
    }

    fn handle_setup(&mut self, ctrl: &UsbCtrlrequest) {
        let cs = (ctrl.w_value >> 8) as u8;
        let intf = (ctrl.w_index & 0xff) as u8;
        let direction_in = ctrl.b_request_type & USB_DIR_IN != 0;
        let w_value = ctrl.w_value;
        let w_index = ctrl.w_index;
        let w_length = ctrl.w_length;
        let b_request = ctrl.b_request;
        let b_request_type = ctrl.b_request_type;
        if self.verbose {
            self.log(&format!(
                "SETUP type={b_request_type:#04x} req={b_request:#04x} val={w_value:#06x} idx={w_index:#06x} len={w_length}"
            ));
        }
        if b_request_type & 0x60 == USB_TYPE_CLASS && intf == UVC_INTF_CONTROL && cs != 0 {
            self.handle_vc_unit(b_request, cs, (w_index >> 8) as u8, direction_in, w_length);
            return;
        }
        if b_request_type & 0x60 != USB_TYPE_CLASS
            || intf != UVC_INTF_STREAMING
            || (cs != UVC_VS_PROBE_CONTROL && cs != UVC_VS_COMMIT_CONTROL)
        {
            if direction_in {
                if b_request == UVC_GET_INFO && w_length >= 1 {
                    self.send_response(&[0x00]);
                } else {
                    self.send_response(&vec![0u8; w_length as usize]);
                }
            } else {
                self.send_response(&vec![0u8; w_length as usize]);
            }
            return;
        }
        if direction_in {
            match b_request {
                UVC_GET_LEN => self.send_response(&(PROBE_SIZE as u16).to_le_bytes()),
                UVC_GET_INFO => self.send_response(&[0x03]),
                UVC_GET_CUR | UVC_GET_MIN | UVC_GET_MAX | UVC_GET_RES | UVC_GET_DEF => {
                    let probe = pack_probe(
                        self.fmt_index,
                        1,
                        self.frame_interval,
                        JPEG_MAX as u32,
                        262144,
                    );
                    let n = (w_length as usize).min(PROBE_SIZE);
                    self.send_response(&probe[..n]);
                }
                _ => self.send_response(&vec![0u8; w_length as usize]),
            }
        } else {
            self.send_response(&vec![0u8; w_length as usize]);
        }
    }

    fn handle_vc_unit(
        &mut self,
        b_request: u8,
        cs: u8,
        unit: u8,
        direction_in: bool,
        w_length: u16,
    ) {
        let entry = self.xu.get(&unit).and_then(|t| t.get(&cs));
        let Some(entry) = entry else {
            if direction_in {
                if b_request == UVC_GET_INFO && w_length >= 1 {
                    self.send_response(&[0x00]);
                } else {
                    self.send_response(&vec![0u8; w_length as usize]);
                }
            } else {
                self.send_response(&vec![0u8; w_length as usize]);
            }
            return;
        };
        let length = entry.length;
        let get_set = entry.get_set;
        let default = entry.default.clone();
        let maximum = entry.maximum.clone();
        if direction_in {
            match b_request {
                UVC_GET_LEN => self.send_response(&(length as u16).to_le_bytes()),
                UVC_GET_INFO => self.send_response(&[if get_set { 0x03 } else { 0x01 }]),
                UVC_GET_MIN => self.send_response(&vec![0u8; length]),
                UVC_GET_MAX => self.send_response(&maximum[..length.min(maximum.len())]),
                UVC_GET_RES => {
                    let mut v = vec![0u8; length];
                    if !v.is_empty() {
                        v[0] = 0x01;
                    }
                    self.send_response(&v);
                }
                UVC_GET_CUR | UVC_GET_DEF => {
                    let val = self
                        .xu_cache
                        .get(&(unit, cs))
                        .cloned()
                        .unwrap_or(default);
                    let mut out = val;
                    out.resize(length, 0);
                    self.send_response(&out[..length]);
                }
                _ => self.send_response(&vec![0u8; w_length as usize]),
            }
        } else {
            self.pending_vc_set = Some((unit, cs, w_length as usize));
            self.send_response(&vec![0u8; w_length as usize]);
        }
    }

    fn discover_mjpeg_index(&mut self) -> u8 {
        for i in 0..8 {
            let mut d = unsafe { std::mem::zeroed::<V4l2Fmtdesc>() };
            d.index = i;
            d.type_ = V4L2_BUF_TYPE_VIDEO_OUTPUT;
            if ioctl_mut(self.fd.as_raw_fd(), iowr::<V4l2Fmtdesc>(b'V', 2), &mut d).is_err() {
                break;
            }
            if d.pixelformat == V4L2_PIX_FMT_MJPEG {
                return (i + 1) as u8;
            }
        }
        2
    }

    fn close(&mut self) {
        let _ = ioctl_val(
            self.fd.as_raw_fd(),
            iow::<c_int>(b'V', 19),
            V4L2_BUF_TYPE_VIDEO_OUTPUT as c_int,
        );
        for (ptr, len) in self.bufs.drain(..) {
            unsafe {
                munmap(ptr as *mut c_void, len);
            }
        }
    }
}

fn chrono_like_now() -> String {
    use std::time::SystemTime;
    let secs = SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    // Local HH:MM:SS via libc localtime
    let mut t = secs as libc::time_t;
    let tm = unsafe { *libc::localtime(&mut t) };
    format!("{:02}:{:02}:{:02}", tm.tm_hour, tm.tm_min, tm.tm_sec)
}

fn find_gadget_node() -> Option<PathBuf> {
    let mut nodes: Vec<_> = std::fs::read_dir("/dev")
        .ok()?
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .filter(|p| {
            p.file_name()
                .and_then(|n| n.to_str())
                .map(|n| n.starts_with("video"))
                .unwrap_or(false)
        })
        .collect();
    nodes.sort();
    for dev in nodes {
        let Ok(file) = OpenOptions::new().read(true).write(true).open(&dev) else {
            continue;
        };
        let fd = file.as_raw_fd();
        let mut cap = unsafe { std::mem::zeroed::<V4l2Capability>() };
        if ioctl_mut(fd, ior::<V4l2Capability>(b'V', 0), &mut cap).is_ok()
            && cstr_field(&cap.driver) == "g_uvc"
        {
            return Some(dev);
        }
    }
    None
}

// Tiny hex encode without extra dep
mod hex {
    pub fn encode(data: &[u8]) -> String {
        const HEX: &[u8] = b"0123456789abcdef";
        let mut s = String::with_capacity(data.len() * 2);
        for &b in data {
            s.push(HEX[(b >> 4) as usize] as char);
            s.push(HEX[(b & 0xf) as usize] as char);
        }
        s
    }
}

#[derive(Parser, Debug)]
#[command(about = "Feed virtual Huddly UVC gadget from h3ba-relay MJPEG")]
struct Args {
    #[arg(long)]
    device: Option<String>,
    #[arg(long, default_value = "http://127.0.0.1:8766/stream.mjpg")]
    source: String,
    #[arg(long, default_value_t = 1280)]
    width: u32,
    #[arg(long, default_value_t = 720)]
    height: u32,
    #[arg(long, default_value_t = 30)]
    fps: u32,
    #[arg(long, default_value_t = 4)]
    buffers: u32,
    #[arg(long)]
    verbose: bool,
}

pub fn run(args: &[String]) -> Result<()> {
    let args = Args::parse_from(
        std::iter::once("huddly-uvc-feed".to_string()).chain(args.iter().cloned()),
    );
    let frame_interval = (10_000_000f64 / args.fps.max(1) as f64).round() as u32;

    let stopping = Arc::new(AtomicBool::new(false));
    {
        let stopping = stopping.clone();
        ctrlc_handler(stopping);
    }

    let dev = match args.device.clone().or_else(|| find_gadget_node().map(|p| p.display().to_string())) {
        Some(d) => d,
        None => {
            eprintln!(
                "[{}] no g_uvc node found — run huddly-uvc-gadget.sh first (usb_f_uvcbulk + configfs)",
                chrono_like_now()
            );
            std::process::exit(1);
        }
    };

    let mut g = UvcGadget::open(
        &dev,
        args.width,
        args.height,
        args.buffers,
        frame_interval,
        args.verbose,
    )?;
    g.log(&format!("opened {dev} ({} on {})", g.driver, g.bus));

    let src = MjpegSource::new();
    {
        let src2 = src.clone();
        let url = args.source.clone();
        thread::spawn(move || src2.run(url));
    }
    g.source = Some(src.clone());

    if let Err(exc) = g.setup_stream() {
        g.log(&format!("setup failed: {exc:#}"));
        std::process::exit(1);
    }
    g.fmt_index = g.discover_mjpeg_index();
    g.subscribe_all();
    g.log("subscribed to UVC events — gadget should enumerate now (lsusb 2bd9:ba60)");

    let g = Arc::new(Mutex::new(g));
    {
        let g2 = g.clone();
        let stopping = stopping.clone();
        let fps = args.fps.max(1);
        thread::spawn(move || {
            let interval = 1.0 / fps as f64;
            let mut next_slot = Instant::now();
            let mut last_progress = Instant::now();
            while !stopping.load(Ordering::Relaxed) {
                let now = Instant::now();
                if now < next_slot {
                    let wait = (next_slot - now).min(Duration::from_millis(5));
                    thread::sleep(wait);
                    continue;
                }
                next_slot = (next_slot + Duration::from_secs_f64(interval)).max(now);
                let res = {
                    let mut gg = g2.lock().unwrap();
                    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| gg.pump())) {
                        Ok(r) => r,
                        Err(_) => "reset",
                    }
                };
                match res {
                    "ok" => last_progress = now,
                    "reset" => {
                        let mut gg = g2.lock().unwrap();
                        gg.recover_stream();
                        last_progress = Instant::now();
                        thread::sleep(Duration::from_millis(50));
                    }
                    _ => {
                        let mut gg = g2.lock().unwrap();
                        if gg.queued < gg.bufs.len()
                            && now.duration_since(last_progress) > Duration::from_secs(10)
                        {
                            gg.recover_stream();
                            last_progress = now;
                        } else {
                            drop(gg);
                            thread::sleep(Duration::from_millis(2));
                        }
                    }
                }
            }
        });
    }

    let mut last_status = Instant::now();
    while !stopping.load(Ordering::Relaxed) {
        // poll for events
        {
            let mut pfd = libc::pollfd {
                fd: g.lock().unwrap().fd.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            };
            unsafe {
                libc::poll(&mut pfd, 1, 250);
            }
        }
        g.lock().unwrap().drain_events();
        if last_status.elapsed() > Duration::from_secs(10) {
            last_status = Instant::now();
            let (frame, seq) = src.latest();
            let gg = g.lock().unwrap();
            gg.log(&format!(
                "sent={} src_seq={seq} latest={}B inflight={}",
                gg.frames_sent,
                frame.len(),
                gg.queued
            ));
        }
    }
    g.lock().unwrap().close();
    src.stop.store(true, Ordering::Relaxed);
    println!("[{}] exit", chrono_like_now());
    Ok(())
}

fn ctrlc_handler(stopping: Arc<AtomicBool>) {
    STOP_FLAG.store(
        Arc::into_raw(stopping) as usize,
        Ordering::SeqCst,
    );
    unsafe {
        libc::signal(libc::SIGINT, handle_signal as *const () as usize);
        libc::signal(libc::SIGTERM, handle_signal as *const () as usize);
    }
}

static STOP_FLAG: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);

extern "C" fn handle_signal(_: c_int) {
    let ptr = STOP_FLAG.load(Ordering::SeqCst);
    if ptr != 0 {
        unsafe {
            (*(ptr as *const AtomicBool)).store(true, Ordering::Relaxed);
        }
    }
}