# OctoPrint-SDBinaryUpload (SD Binary Upload)

OctoPrint plugin for Marlin's binary file transfer (BFT): fast uploads to the
printer's SD card over USB, without the slow `M28`/`M29` text streaming.

Written for an Anycubic i3 Mega S with an MKS Robin Nano V2 board, Marlin
`bugfix-2.1.x` and OctoPrint 2.0.

## How it works

The plugin adds an SD card icon to the top bar. It opens a dialog: pick a file
already uploaded to OctoPrint, the SD folder and the name, then **Send to SD**.
While a transfer runs, the icon shows its progress (e.g., 42%). The plugin:

1. Asks the printer with `M27` whether it is printing from the SD card, and
   refuses the transfer if it is (or is paused), or if there is no answer.
   OctoPrint may not know about a print started from the printer's screen,
   and Marlin aborts the SD print when a file is opened for writing.
2. Disconnects OctoPrint from the printer (only one program can use the port).
3. Opens the serial port, stops temperature reports (`M155 S0`) and creates
   the folder level by level with `M470`.
4. Sends the file in binary mode (`M28 B1`), with progress in the dialog.
5. Reconnects OctoPrint with the same port and baud rate.

Not allowed while printing. OctoPrint must be connected to the printer (for
the `M27` check). A running transfer can be cancelled: the partial file is
removed. Measured on an MKS Robin Nano V2 at 250000 baud, with
`MAX_CMD_SIZE 512` and heatshrink compression: about 15 KB/s of G-code.

### Auto send from the slicer

With **Send uploads into this OctoPrint folder to the SD card automatically**
on (folder `SD` by default), a file uploaded into that folder is sent to the
SD card as soon as it arrives, with the folder removed from the path. In
OrcaSlicer or PrusaSlicer, type the folder in the upload dialog's file name:

| Upload name | Result |
| :-- | :-- |
| `part.gcode` | Stays in OctoPrint only |
| `SD/part.gcode` | Also sent to `/part.gcode` on the SD card |
| `SD/brackets/part.gcode` | Also sent to `/brackets/part.gcode` (folder created with `M470`) |

When an auto send starts, the dialog opens by itself in every open OctoPrint
page, with "Automatic transfer of …", the progress and the Cancel button.

The folder name is matched without regard to case. Only new uploads are sent;
files already in the folder are not. An auto send is refused, with a
notification, while printing (from OctoPrint or from the SD card), during
another transfer, or when the file was uploaded with "Upload and Print". The
file stays in OctoPrint, so it can be sent later from the dialog.

### SD print already running when OctoPrint connects

OctoPrint notices a print started from the printer's screen only while it is
connected when the print starts. If OctoPrint connects during that print (for
example after restarting the OctoPi), it stays "Operational".

With **On connect, show an SD print that is already running** (on by
default), the plugin asks the printer with `M27` and `M27 C` a few seconds
after OctoPrint connects. If a print from the SD card is running, it hands
the answer to OctoPrint as the `File opened: <file> Size: <size>` line the
printer sends when a print starts. OctoPrint's own `M27` polling then finds
the print running and shows "Printing from SD", with the progress and Cancel.
Nothing sent to the printer changes the print.

Don't select the file in OctoPrint's SD list to get the same result: that
sends `M23`, and Marlin aborts the running print when it opens another file.

OctoPrint 2.0's own "Upload to SD" no longer goes through the
`octoprint.printer.sdcardupload` hook, so the plugin has its own dialog instead
of replacing that button.

## Requirements

- **OctoPrint 2.0** or newer, connected through its serial connector. Tested on
  OctoPrint 2.0.2 (OctoPi, Python 3.11) with an MKS Robin Nano V2.
- **Marlin** (`Configuration_adv.h`):

  | Option | | |
  | :-- | :-- | :-- |
  | `BINARY_FILE_TRANSFER` | Required | The binary protocol (`M28 B1`) |
  | `LONG_FILENAME_WRITE_SUPPORT` | Recommended | Names longer than 8.3 (up to 26 characters) |
  | `MAX_CMD_SIZE` | Optional | The packet size. The default 96 gives about 9 KB/s; 512 about 15 KB/s |

  Two features come from a modified Marlin (the author's), not from stock
  Marlin:

  - **`M470` (create a folder)**, option `MEDIA_FOLDER_COMMANDS`. Without it,
    send to a folder that already exists and turn off "Create the SD folder"
    in the settings.
  - **Binary mode timeout**: the printer leaves binary mode by itself 15 s after
    the last valid packet. Stock Marlin stays in binary mode after an
    interrupted transfer (cable pulled, OctoPrint restarted) until it is reset;
    the plugin still cleans up after its own failures and cancels, but in that
    case OctoPrint can't reconnect until the printer is reset.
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

Updates: OctoPrint's Software Update offers the new GitHub releases with a
one-click update. The plugin's settings choose the **update channel**:
**Stable** (the releases of `main`, e.g., `0.4.0`) or **Development** (also
the pre-releases built from `develop`, e.g., `0.4.0rc1`). After changing it,
use "Check for updates" in Settings > Software Update.

Up to 0.2.2 the plugin was called **BFT** (package `OctoPrint-BFT`). Remove it
before installing this one: `/opt/octopi/oprint/bin/pip uninstall -y OctoPrint-BFT`.

## Settings

| Setting | Default | |
| :-- | :-- | :-- |
| Update channel | Stable | Development also gets the pre-releases built from `develop` |
| Default SD folder | `/` | Suggested in the dialog |
| Auto send uploads into this folder | off, `SD` | See [Auto send from the slicer](#auto-send-from-the-slicer) |
| Show an SD print already running | on | See [SD print already running when OctoPrint connects](#sd-print-already-running-when-octoprint-connects) |
| Create the SD folder with M470 | on | Needs `MEDIA_FOLDER_COMMANDS` |
| Compress the transfer | on | heatshrink, when the firmware reports it |
| Plain ASCII names | on | `ç` → `c`, `ã` → `a`, other symbols → `_`. Marlin writes non-ASCII names byte by byte, and OctoPrint can't select or delete them |
| Max file name length | 26 | Marlin long names: 13 characters per VFAT entry, 2 entries with the MKS TFT UI. 0: no check |
| Block size | 512 bytes | Max binary packet payload; the printer may ask for less (`MAX_CMD_SIZE`) |
| Response timeout | 1000 ms | |
| Port when the connection is AUTO | `/dev/ttyUSB0`, 250000 | |
| Wait before reconnecting | 2 s | |
