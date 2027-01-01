# TB Meter

Supabase + Vercel web app and Raspberry Pi 5 workflow for a width-measuring device.

The web app manages Raspberry Pi devices, measurement programs, device-program assignments, uploaded readings, CSV export, and cloud verification status. The Pi client authenticates with a device token, fetches active assigned programs, prompts the operator through each required reading label, validates a complete session, and uploads the readings to Supabase through trusted Next.js API routes.

## Stack

- Next.js App Router for the Vercel web app
- Supabase Postgres for devices, programs, assignments, and measurements
- Supabase Auth for web users
- Supabase Row Level Security for web access
- Service-role-only device token verification in Next.js API routes
- Python `requests` client for Raspberry Pi 5

## Local Setup

1. Install dependencies:

   ```bash
   npm install
   ```

2. Copy environment variables:

   ```bash
   cp .env.example .env.local
   ```

3. Fill in `.env.local`:

   ```bash
   NEXT_PUBLIC_SUPABASE_URL=https://your-project-ref.supabase.co
   NEXT_PUBLIC_SUPABASE_ANON_KEY=your-supabase-anon-key
   SUPABASE_SERVICE_ROLE_KEY=your-supabase-service-role-key
   DEVICE_TOKEN_PEPPER=replace-with-a-long-random-secret
   NEXT_PUBLIC_SITE_URL=http://localhost:3000
   ```

4. Run the app:

   ```bash
   npm run dev
   ```

5. Open `http://localhost:3000`.

## Supabase Setup

1. Create a Supabase project.
2. In Supabase Auth, keep Email/Password enabled.
3. Apply migrations from `supabase/migrations` in order.

Using Supabase CLI:

```bash
supabase link --project-ref your-project-ref
supabase db push
```

Or paste each migration into the Supabase SQL editor:

- `supabase/migrations/202605030001_initial_schema.sql`
- `supabase/migrations/202605030002_rls_policies.sql`
- `supabase/migrations/202605080001_program_tolerances.sql`
- `supabase/migrations/202605180001_round_measurement_values.sql`
- `supabase/migrations/202605190001_device_settings.sql`
- `supabase/migrations/202612310001_qc_width_tracker.sql`

The schema includes:

- `devices`
- `device_api_tokens`
- `programs`
- `device_program_assignments`
- `measurements`

`device_api_tokens` has RLS enabled with no authenticated-user policies. Tokens are created and checked only by server code using `SUPABASE_SERVICE_ROLE_KEY`.

## Web Workflow

1. Create a web user on `/login`.
2. Create a device on `/devices`.
3. Copy the one-time device token shown after creation.
4. Create a program on `/programs`.
5. Set `required_data_points_per_measurement`.
6. Set nominal width, upper tolerance, and lower tolerance when tolerance checks are needed on the Pi.
7. Enter one reading label per line, for example:

   ```text
   Tape 1 Left
   Tape 1 Right
   Tape 2 Left
   Tape 2 Right
   Tape 3 Left
   Tape 3 Right
   ```

8. Open the device detail page and assign one or more active programs.
9. Edit per-device Pi parameters from the device detail page when edge or app settings need to be changed remotely.
10. View uploaded readings on `/measurements`.
11. Use `/reports` for live width-vs-time graphs, filtered CSV export, and PDF reports.
12. Export CSV from `/measurements` with the Export CSV button.

## Device API

All device API calls use:

```http
Authorization: Bearer <device-token>
```

Fetch active assigned programs:

```http
GET /api/device/programs
```

Upload one complete measurement session:

```http
POST /api/device/measurements
Content-Type: application/json
```

Example body:

```json
{
  "assignment_id": "assignment-uuid",
  "program_id": "program-uuid",
  "measurement_session_id": "session-uuid",
  "operator_name": "Nimal",
  "loom_name": "Loom 14",
  "sent_at": "2026-05-03T15:00:00.000Z",
  "readings": [
    {
      "reading_label": "Tape 1 Left",
      "reading_value": 12.4,
      "unit": "mm"
    }
  ]
}
```

The API validates:

- Device token is valid and not revoked.
- Program is active.
- Assignment is active for that device.
- Reading count matches the program requirement.
- Reading labels match the program labels in order.
- Reading values are numeric.

Successful response:

```json
{
  "success": true,
  "message": "Measurement successfully stored",
  "measurement_session_id": "session-uuid",
  "cloud_verification_status": "stored",
  "rows_stored": 6
}
```

## Raspberry Pi 5 Client

Install Python dependencies on the Pi:

```bash
cd pi_client
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

For Raspberry Pi OS, install the camera/display packages if they are not already present:

```bash
sudo apt install -y python3-picamera2 python3-opencv
```

Set the device environment:

```bash
export WIDTH_DEVICE_API_BASE=https://your-vercel-app.vercel.app
export WIDTH_DEVICE_TOKEN=wtk_your_device_token
export WIDTH_OPERATOR_NAME="Operator name"
```

Or create `pi_client/device_config.json` for a Pi-local fallback when those environment variables are not set:

```json
{
  "WIDTH_DEVICE_API_BASE": "https://your-vercel-app.vercel.app",
  "WIDTH_DEVICE_TOKEN": "wtk_your_device_token",
  "WIDTH_OPERATOR_NAME": "Operator name",
  "WIDTH_LOCAL_TIMEZONE": "Asia/Colombo"
}
```

`pi_client/device_config.json` is ignored by Git because it contains the device token. Keep `pi_client/device_config.example.json` as the safe template.

Run the cloud-connected camera screen:

```bash
python pi_width_cloud_app.py
```

To start TB Meter automatically when the Raspberry Pi boots, run the installer once on the Pi:

```bash
cd /home/pi/width_tracker/pi_client
bash install_autostart.sh
sudo reboot
```

The installer creates the `tb-meter.service` systemd service, starts `tb-meter-start.sh`, hides the Raspberry Pi boot splash where supported, and launches the TB Meter splash screen before the app loads. It also sets `WIDTH_FONT_THICKNESS_SCALE=0.55` so the Pi UI text is lighter. Increase or decrease that value in the service if the LCD needs a different weight.

This opens the Pi main screen with assigned cloud programs as buttons. Tapping a program shows the expected measurement sequence from Supabase, then the camera screen captures each reading automatically after the detected width is stable and the `Stabilized, getting data, 3,2,1` countdown completes.

At startup, `pi_width_cloud_app.py` checks `/api/device/settings` for saved settings for that Pi device. If settings exist, it merges the cloud edge/app parameters into `pi_client/edge_detect_settings.json` before loading the detector, while preserving calibration values such as `use_mm` and `mm_per_pixel`.

The edge ROI supports all four crop directions: `roi_top`, `roi_bottom`, `roi_left`, and `roi_right`, all as percentages from `0` to `100`.

The Pi first screen also has a `Manual` button. Manual mode is live-only: it continuously shows the current width without taking a measurement sequence or uploading values.

During a program measurement, the `Exit` button cancels the current cycle and clears captured readings without sending values to Supabase.

`pi_width_cloud_app.py` reuses `edge_detect.py` for the existing edge detection and width calculation. The original detector can still be run directly with:

```bash
python edge_detect.py
```

The stability behavior can be tuned with:

```bash
export WIDTH_STABLE_SECONDS=1.0
export WIDTH_COUNTDOWN_SECONDS=3
export WIDTH_STABLE_TOLERANCE_MM=0.15
export WIDTH_REQUIRE_CENTER_ALIGNMENT=true
export WIDTH_REMOVAL_SECONDS=0.6
export WIDTH_LOCAL_TIMEZONE=Asia/Colombo
```

For assigned programs, each captured reading is the average of the latest 3 stable camera readings. After each capture, the Pi waits for the current tape to be removed before prompting `Place next tape` for the next label.

Assigned programs also show a `Cloud Send` toggle before starting measurement. When it is off, the program becomes a live width display with program tolerance coloring and no captured readings or upload. Once measurement starts, the toggle is locked for that cycle.

The older terminal prompt example is still available:

```bash
python width_device_client.py
```

The function `capture_width_for_label()` currently prompts for a numeric value. Replace that function with serial, GPIO, USB, or sensor-specific measurement code when the hardware integration is ready.

## QC Width Tracker for packing boxes

Apply the [QC migration](supabase/migrations/202612310001_qc_width_tracker.sql) to the web app's Supabase project and deploy the web app. In **Devices**, register the new Pi 5 and copy its device token. In **QC Width Tracker**, add the elastic article numbers the station will use. The same page shows saved widths by article, batch, and measurement time and supports filtering by article and date range.

On the new Pi, open a terminal in Raspberry Pi OS Desktop and run the QC app from this checkout.

```bash
sudo apt install -y python3-picamera2 python3-opencv python3-tk python3-requests
cd ~/width_tracker/pi_client
cp qc_device_config.example.json qc_device_config.json
chmod 600 qc_device_config.json
```

The example uses `https://width-tracker.vercel.app` as the shared web app URL. Enter the new Pi's token in `qc_device_config.json`, then run `python3 pi_qc_width_app.py`. A `WIDTH_DEVICE_API_BASE` or `WIDTH_DEVICE_TOKEN` environment variable takes precedence over the file.

1. Select **Calibrate** and enter the initial password `1111`. The first attempt creates `qc_calibration_password.json`. Change its `password` string on the Pi to use a different password. The dialog includes a touchscreen number pad.
2. In **Calibrate**, use the **Resolution** dropdown to choose a camera mode while watching the live feed. On a Camera Module 3, use **Set Focus** to autofocus or adjust with the slider and **−/+**, then select **Save Focus**.
3. For lens distortion, open **Checkerboard Calibration** and show a flat printed checkerboard with a white margin. The defaults are 9 × 6 inner corners, which is a board with 10 × 7 squares. Set the row and column counts to match your print. Capture at least 10 detected views across the frame at different tilts, then select **Calibrate & Save**.
4. Place the known-width reference in the fixture. Tap **Reference** to enter its width in millimetres to two decimal places, then select **Start Calibration**. The default is 100.00 mm. The app stores the camera resolution, focus, lens correction and width scale in `qc_edge_detect_settings.json`. Changing resolution or focus requires a new checkerboard calibration if you use lens correction. Run width calibration after those changes or after saving a new lens correction.
5. With Wi-Fi connected, load the article list at least once so the station can offer the same list offline. Select an article and enter the batch number with the on-screen keyboard. Batch numbers use letters and digits.
6. Select **Start batch**, then place and align a tape. After the station captures its width, remove the tape until the screen prompts you to place the next one. Repeat for as many readings as the batch needs.
7. Select **SAVE** to write the readings to the Pi's `qc_width_tracker.sqlite3` file and start upload. If Wi-Fi is down, the saved batch stays queued across restarts and retries automatically.

**Manual** shows the live width for a spot check. Use **Start batch** to record readings for the web app.

In **Reports**, select the QC device to filter and export its measurements by elastic article number and date range.

## Vercel Deployment

1. Push this project to a Git repository.
2. Import the repository in Vercel.
3. Set these Vercel environment variables:

   ```bash
   NEXT_PUBLIC_SUPABASE_URL
   NEXT_PUBLIC_SUPABASE_ANON_KEY
   SUPABASE_SERVICE_ROLE_KEY
   DEVICE_TOKEN_PEPPER
   NEXT_PUBLIC_SITE_URL=https://your-vercel-app.vercel.app
   ```

4. Deploy.
5. Add the Vercel URL to Supabase Auth redirect URLs:

   ```text
   https://your-vercel-app.vercel.app/auth/callback
   ```

## Production Notes

- Keep `SUPABASE_SERVICE_ROLE_KEY` only in server environments.
- Keep `DEVICE_TOKEN_PEPPER` stable; changing it invalidates existing device tokens.
- Rotate a device token from the device detail page if a Pi token is exposed.
- The dashboard treats a device as effectively offline when it has not checked in for 5 minutes.
- For multi-site or multi-company use, add an organization table and scope every RLS policy by organization membership.
