# Invalid upload fixtures

These inert synthetic files are for testing upload rejection only. Generate or
refresh them with `python scripts/generate_invalid_images.py`.

| File | Expected rejection |
| --- | --- |
| `png_disguised_as_jpg.jpg` | Extension and declared MIME do not match PNG signature |
| `truncated.png` | Incomplete PNG data |
| `over_25_megapixels.png` | 25,005,000 pixels, above the 25 MP limit |
| `gif_with_11_frames.gif` | More than 10 frames |
| `oversized.png` | Larger than the current 10 MiB upload limit |
| `invalid_base64.txt` | Invalid base64 text for the Web JSON payload |
