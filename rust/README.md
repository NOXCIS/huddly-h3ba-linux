# huddly-agent

Rust userspace for the Huddly H3BA stack. Replaces the archived Python tools
under [`archive/pre-rust-python-tools/`](../archive/pre-rust-python-tools/).

```bash
cd rust
cargo build --release
cargo test
```

Binary: `target/release/huddly-agent`. argv0 / subcommands:

| Name | Role |
|------|------|
| `h3ba-relay` | Sole RTSP owner → HTTP MJPEG `:8766` + v4l2loopback mirror |
| `huddly-uvc-feed` | MJPEG → virtual UVC gadget OUTPUT |
| `h3ba-discover` | WS-Discovery camera IP |
| `h3ba-stream` | gRPC `GetVideoFormats` → RTSP URL |

`driver/install-h3ba.sh` builds (if needed) and installs the binary plus
symlinks under `/usr/local/lib/huddly-h3ba/`.
