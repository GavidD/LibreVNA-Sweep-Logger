# LibreVNA Sweep Logger: quick start

The logger saves every sweep from the LibreVNA to a CSV file, with the time of every point.
LibreVNA-GUI controls the VNA; the logger only listens to it.

## Once per PC

1. Copy `LibreVNA_Sweep_Logger.exe` anywhere (for example the Desktop). Nothing to install.
2. Open **LibreVNA-GUI**, then **Window > Preferences**:
   - **SCPI Server** tab: **Enable server** ticked, port 19542 (the default).
   - **Streaming Servers** tab: tick **Enabled** next to **VNA calibrated data** (port 19001).
     If you will measure without a calibration, also tick it next to **VNA raw data** (19000).
   - Press **OK**, then **close and reopen LibreVNA-GUI**. Streaming only starts after a restart.

If Windows says "Windows protected your PC", click **More info > Run anyway**.

## Every session

1. In LibreVNA-GUI: connect the VNA (**Device > Connect to >** its serial number), set the
   sweep, load and activate your calibration, and check that the **Single** button is not
   pressed and the trace is updating.
2. Start the logger. Section **1. Connection** should show LibreVNA-GUI, VNA and Calibration in
   green. Section **2. Sweep** shows the VNA's current settings.
3. Click **Test connection**. Stream should turn green ("OK, 501 points, S11 S21 S22").
4. In **3. Output**, choose the folder (**Browse...**) and a file name such as `Salt`. Type
   anything worth remembering in **Notes** (sample, concentration, your name).
5. Press **Start recording**. State changes to *Waiting*, then *Recording* when a new sweep begins.
6. Each time you do something (add salt, stir, change temperature), type a short label such as
   `salt 1 g` and press **Enter** or **Mark event**. Leaving the label empty also works; it is
   saved as `event 1`, `event 2`, ...
7. Press **Stop**. The logger finishes the current sweep, then stops. (Press **Stop now** to stop
   immediately; that last sweep is kept and marked incomplete.)
8. Click **Show file** (bottom right) to open the folder with your file selected.

## Your files

Each run makes two files in the output folder:

- `Salt_20261208_143015.csv`: the data, one row per point. Opening it in Excel is fine; to look
  at it **while recording**, copy it first and open the copy.
- `Salt_20261208_143015_meta.json`: VNA settings, notes, start and end time, and the event list.

Files are never overwritten. If a name exists already, `(1)`, `(2)`, ... is added.
Every completed sweep is saved to disk straight away, so a crash loses at most one sweep.

## If something is wrong

The messages at the bottom of the window say what happened and what to do. Common ones:

| Message | What to do |
|---|---|
| LibreVNA-GUI: *Not found* | Start LibreVNA-GUI. Check the SCPI server is enabled (step 2 above). |
| VNA: *Not connected* | In LibreVNA-GUI use **Device > Connect to**. |
| *No calibration is active* | Load and activate a calibration, or choose the raw stream (19000) in section 1. |
| *port ... is not open* | Enable the streaming server (step 2 above) and **restart LibreVNA-GUI**. |
| *open, but no data* | The VNA is not sweeping: release the **Single** button and check the trace updates. |
| *Sweep settings changed during recording* | An event was added to the file. For clean data, stop and start a new recording after changing settings. |
| *The disk is full* | Free space or choose another folder, then Start again. Data up to the last sweep is saved. |

Still stuck? Click **Log file** (bottom right) and send `librevna_sweep_logger.log` to the
person who maintains the setup.
