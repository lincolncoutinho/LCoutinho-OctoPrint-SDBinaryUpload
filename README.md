# OctoPrint-SDBinaryUpload (SD Binary Upload)

OctoPrint plugin for Marlin's binary file transfer (BFT): fast uploads to the
printer's SD card over USB, without the slow `M28`/`M29` text streaming.

Written for an Anycubic i3 Mega S with an MKS Robin Nano V2 board, Marlin
`bugfix-2.1.x` and OctoPrint 2.0.

## How it works

The plugin adds an SD card icon to the top bar. It opens a dialog: pick a file
already uploaded to OctoPrint, the SD folder and the name, then **Send to SD**.
While a transfer runs, the icon shows its progress (e.g., 42%). The plugin:

1. Disconnects OctoPrint from the printer (only one program can use the port).
2. Opens the serial port, stops temperature reports (`M155 S0`) and creates
   the folder level by level with `M470`.
3. Sends the file in binary mode (`M28 B1`), with progress in the dialog.
4. Reconnects OctoPrint with the same port and baud rate.

Not allowed while printing. A running transfer can be cancelled: the partial
file is removed. Measured on an MKS Robin Nano V2 at 250000 baud, with
`MAX_CMD_SIZE 512` and heatshrink compression: about 15 KB/s of G-code.

OctoPrint 2.0's own "Upload to SD" no longer goes through the
`octoprint.printer.sdcardupload` hook, so the plugin has its own dialog instead
of replacing that button.

## Requirements

- **Marlin** (`Configuration_adv.h`): `BINARY_FILE_TRANSFER`, and
  `LONG_FILENAME_WRITE_SUPPORT` for names longer than 8.3. To create folders:
  `M470`, which stock Marlin doesn't have (it comes from a custom firmware
  option, `MEDIA_FOLDER_COMMANDS`). Without it, send to an existing folder and
  turn off "Create the SD folder" in the settings. Bigger `MAX_CMD_SIZE`
  (e.g., 512) means bigger packets and faster transfers.
- **Python package** `marlin-binary-protocol` (module `binproto2`) in
  OctoPrint's environment. On Python 3.11 its `heatshrink` dependency doesn't
  build, so install it without dependencies:

  ```bash
  /opt/octopi/oprint/bin/pip install --no-deps marlin-binary-protocol
  /opt/octopi/oprint/bin/pip install heatshrink2
  ```

## Install

In OctoPrint: **Settings > Plugin Manager > Get More... > ...from URL**, with

```
https://github.com/lincolncoutinho/LCoutinho-OctoPrint-SDBinaryUpload/archive/main.zip
```

Or over SSH on the OctoPrint host (OctoPi paths):

```bash
/opt/octopi/oprint/bin/pip install https://github.com/lincolncoutinho/LCoutinho-OctoPrint-SDBinaryUpload/archive/main.zip
sudo service octoprint restart
```

To try the work in progress, use `archive/develop.zip` instead.

Updates: OctoPrint's Software Update checks this repository's GitHub releases
and offers new versions with one click.

Up to 0.2.2 the plugin was called **BFT** (package `OctoPrint-BFT`). Remove it
before installing this one: `/opt/octopi/oprint/bin/pip uninstall -y OctoPrint-BFT`.

## Settings

| Setting | Default | |
| :-- | :-- | :-- |
| Default SD folder | `/` | Suggested in the dialog |
| Create the SD folder with M470 | on | Needs `MEDIA_FOLDER_COMMANDS` |
| Compress the transfer | on | heatshrink, when the firmware reports it |
| Plain ASCII names | on | `ç` → `c`, `ã` → `a`, other symbols → `_`. Marlin writes non-ASCII names byte by byte, and OctoPrint can't select or delete them |
| Max file name length | 26 | Marlin long names: 13 characters per VFAT entry, 2 entries with the MKS TFT UI. 0: no check |
| Block size | 512 bytes | Max binary packet payload; the printer may ask for less (`MAX_CMD_SIZE`) |
| Response timeout | 1000 ms | |
| Port when the connection is AUTO | `/dev/ttyUSB0`, 250000 | |
| Wait before reconnecting | 2 s | |
