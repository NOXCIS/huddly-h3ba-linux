# Pre-Rust Python userspace (archived)

These scripts were the original H3BA userspace before the Rust port in
[`rust/huddly-agent`](../../rust/huddly-agent). Kept for reference and
behavioral comparison; install no longer deploys them.

| Script | Rust replacement |
|--------|------------------|
| `h3ba-relay-supervisor.py` | `huddly-agent` / `h3ba-relay` |
| `h3ba-uvc-gadget-feed.py` | `huddly-agent` / `huddly-uvc-feed` |
| `h3ba_session.py` | `session` module |
| `h3ba_frame.py` | `frame` module |
| `h3ba_discover.py` | `h3ba-discover` |
| `h3ba_stream.py` | `h3ba-stream` |
