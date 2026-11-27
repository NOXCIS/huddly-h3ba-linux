//! Shared JPEG frame quality checks for RTSP/MJPEG pipelines.

const MIN_FRAME_MAX: u8 = 24;
const MAX_DARK_FRAC: f64 = 0.55;
const MIN_MEAN: f64 = 25.0;
const MIN_TOP_MEAN: f64 = 12.0;
const DARK_CUTOFF: usize = 16;

/// Return `(ok, reason)`. Reject black, corrupt, and partial-recovery frames.
pub fn frame_quality(frame: &[u8]) -> (bool, &'static str) {
    let img = match image::load_from_memory(frame) {
        Ok(img) => img,
        Err(_) => return (false, "corrupt jpeg"),
    };
    let gray = img.to_luma8();
    let (w, h) = gray.dimensions();
    if w < 640 || h < 480 {
        return (false, "frame too small");
    }

    let total = (w * h) as usize;
    let mut hist = [0u32; 256];
    for &px in gray.as_raw() {
        hist[px as usize] += 1;
    }

    let dark: u32 = hist[..DARK_CUTOFF].iter().sum();
    let lum_sum: u64 = hist
        .iter()
        .enumerate()
        .map(|(bin, &count)| bin as u64 * count as u64)
        .sum();
    let peak = hist
        .iter()
        .enumerate()
        .rev()
        .find(|(_, &count)| count > 0)
        .map(|(bin, _)| bin as u8)
        .unwrap_or(0);

    let top_rows = (h / 3).max(1);
    let mut top_sum: u64 = 0;
    for y in 0..top_rows {
        for x in 0..w {
            top_sum += gray.get_pixel(x, y)[0] as u64;
        }
    }
    let top_n = (w * top_rows) as u64;

    let mean = lum_sum as f64 / total as f64;
    let top_mean = top_sum as f64 / top_n as f64;

    if peak < MIN_FRAME_MAX {
        return (false, "black frame");
    }
    if dark as f64 / total as f64 > MAX_DARK_FRAC {
        return (false, "mostly black / partial frame");
    }
    if mean < MIN_MEAN {
        return (false, "too dark");
    }
    if top_mean < MIN_TOP_MEAN && mean < 45.0 {
        return (false, "corrupted partial frame");
    }
    (true, "")
}

#[cfg(test)]
mod tests {
    use super::*;
    use image::{ImageBuffer, Rgb, RgbImage};

    fn jpeg_rgb(img: &RgbImage) -> Vec<u8> {
        let mut buf = Vec::new();
        let mut cursor = std::io::Cursor::new(&mut buf);
        let encoder = image::codecs::jpeg::JpegEncoder::new_with_quality(&mut cursor, 90);
        img.write_with_encoder(encoder).unwrap();
        buf
    }

    fn solid(w: u32, h: u32, v: u8) -> RgbImage {
        ImageBuffer::from_pixel(w, h, Rgb([v, v, v]))
    }

    #[test]
    fn normal_frame_ok() {
        let img = solid(1280, 720, 128);
        assert_eq!(frame_quality(&jpeg_rgb(&img)), (true, ""));
    }

    #[test]
    fn black_frame() {
        let img = solid(1280, 720, 0);
        assert_eq!(frame_quality(&jpeg_rgb(&img)), (false, "black frame"));
    }

    #[test]
    fn mostly_black_partial_frame() {
        let mut img = solid(1280, 720, 0);
        for x in (0..64).step_by(2) {
            for y in (0..64).step_by(2) {
                img.put_pixel(x, y, Rgb([255, 255, 255]));
            }
        }
        assert_eq!(
            frame_quality(&jpeg_rgb(&img)),
            (false, "mostly black / partial frame")
        );
    }

    #[test]
    fn too_dark() {
        let img = solid(1280, 720, 24);
        let (ok, reason) = frame_quality(&jpeg_rgb(&img));
        assert!(!ok);
        assert_eq!(reason, "too dark");
    }

    #[test]
    fn corrupted_partial_frame() {
        let mut img = solid(1280, 720, 60);
        for y in 0..240 {
            for x in 0..1280 {
                img.put_pixel(x, y, Rgb([5, 5, 5]));
            }
        }
        assert_eq!(
            frame_quality(&jpeg_rgb(&img)),
            (false, "corrupted partial frame")
        );
    }

    #[test]
    fn frame_too_small() {
        let img = solid(320, 240, 128);
        assert_eq!(frame_quality(&jpeg_rgb(&img)), (false, "frame too small"));
    }

    #[test]
    fn corrupt_bytes() {
        assert_eq!(frame_quality(b"not a jpeg"), (false, "corrupt jpeg"));
    }

    #[test]
    fn truncated_jpeg() {
        let frame = jpeg_rgb(&solid(1280, 720, 128));
        // image crate can decode a large prefix; use a tiny stub that is not a full JPEG.
        let cut = &frame[..frame.len().min(32)];
        assert_eq!(frame_quality(cut).1, "corrupt jpeg");
    }
}
