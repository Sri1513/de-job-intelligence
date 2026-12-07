# Dashboard Photo Gallery (`src/dashboard/static/backgrounds/`)

Drop custom background images (`.jpg`, `.jpeg`, `.png`, or `.webp`) into this folder to add them to the **`🎨 Glass & Wallpaper`** gallery on the Multi-Track Job Scout dashboard.

## Automatic Horizontal / Vertical Orientation Pairing

The dashboard automatically switches wallpapers when viewed on a **horizontal (landscape)** vs. **vertical (portrait)** screen if you name an orientation pair with the same prefix:

- `my-theme-landscape.jpg` (or `.png` / `.webp`) — used when `width >= height`
- `my-theme-portrait.jpg` (or `.png` / `.webp`) — used when `height > width`

Single standalone images (for example `mountains.webp`) are also automatically discovered and adapt cleanly between **Auto-Fill Screen (Cover)** and **Fit Full Photo (Contain + Ambient Glass Backdrop)** modes across all screen resolutions.

## Uploading From the Live Dashboard

When logged in (`🔒 Log in` with your dashboard token), open **`🎨 Glass & Wallpaper`** in the dashboard header to upload images directly to this folder via `POST /api/backgrounds/upload` or preview local images instantly in your browser.
