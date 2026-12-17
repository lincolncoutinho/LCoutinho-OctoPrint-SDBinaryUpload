"""
OctoPrint-SDBinaryUpload (SD Binary Upload): fast uploads to the printer's SD card with Marlin's binary
file transfer (BINARY_FILE_TRANSFER, "M28 B1").

The file is picked from OctoPrint's own storage (upload it there first, which
is fast over the network). The plugin then:

  1. Disconnects OctoPrint from the printer (only one program can use the port).
  2. Opens the serial port with binproto2, stops temperature reports (M155 S0)
     and creates the destination folder level by level (M470, if the firmware
     has MEDIA_FOLDER_COMMANDS; without it, the folder must already exist).
  3. Sends the file in binary mode (heatshrink compressed when the firmware
     supports it), reporting the progress to the UI.
  4. Leaves binary mode and reconnects OctoPrint with the same port and baud
     rate. After a failure the partial file is removed and the printer is put
     back in G-code mode first, so the next transfer or connection works.

Requires the 'marlin-binary-protocol' Python package (module binproto2), the
same one the Firmware Updater plugin uses.

The OctoPrint 2.0 "Upload to SD" button no longer goes through the
octoprint.printer.sdcardupload hook (only the deprecated add_sd_file does),
so this plugin has its own tab instead of replacing that button.
"""

import math
import os
import posixpath
import re
import threading
import time

import octoprint.plugin
from octoprint.events import Events

try:
  import binproto2 as mbp
  HAS_BINPROTO2 = True
except ImportError:
  mbp = None
  HAS_BINPROTO2 = False

try:
  import heatshrink2 as heatshrink
except ImportError:
  try:
    import heatshrink
  except ImportError:
    heatshrink = None

# Marlin leaves binary mode by itself after this many seconds without a valid
# packet (AI3MS firmware: "Binary mode timeout"). Stock Marlin never does.
BINARY_MODE_TIMEOUT = 15

# M27 answers (Marlin CardReader::report_status) and how long to wait for one
SD_PRINTING = 'SD printing byte'
SD_NOT_PRINTING = 'Not SD printing'
SD_STATUS_TIMEOUT = 5
SD_CURRENT_FILE = 'Current file:'   # M27 C answer: "Current file: DOSNAME Long name" or "(no file)"
SD_DETECT_DELAY = 5                 # Seconds after OctoPrint connects before looking for a running SD print

# Marlin's binary_stream.h keeps the opened path in a 64-byte buffer (AI3MS firmware)
MAX_SD_PATH_BYTES = 63


class TransferError(Exception):
  pass


class TransferCancelled(TransferError):
  pass


class StartError(Exception):
  """A send request that can't start; status is the HTTP status for the API."""

  def __init__(self, text, status):
    super().__init__(text)
    self.status = status


def auto_send_path(path, auto_folder):
  """'SD/parts/a.gcode' with auto_folder 'SD' -> 'parts/a.gcode' (case-insensitive
  folder match). None when the file is not inside the auto-send folder."""
  folder = (auto_folder or '').replace('\\', '/').strip('/')
  if not folder:
    return None
  prefix = folder.lower() + '/'
  if not path.lower().startswith(prefix) or len(path) == len(prefix):
    return None
  return path[len(prefix):]


def sd_folder(path):
  """Normalize an SD folder: '/gcodes/', 'gcodes' -> '/gcodes'; '/' or '' -> ''."""
  parts = [p for p in (path or '').replace('\\', '/').split('/') if p]
  if any(p in ('.', '..') for p in parts):
    raise TransferError(f'Invalid SD folder: {path}')
  return '/' + '/'.join(parts) if parts else ''


# Characters Marlin refuses in SD names (SdBaseFile::parsePath)
MARLIN_RESERVED = set('|<>^+=?/[];:,*"\\')


def ascii_name(name):
  """'Peça Ação.gcode' -> 'Peca Acao.gcode'. Marlin writes long names byte by
  byte (no UTF-8 to UTF-16) and copies those bytes into the 8.3 name, which
  OctoPrint can't send back (it turns them into '?'). Accents are dropped,
  other non-ASCII and reserved characters become '_'."""
  import unicodedata
  out = []
  for ch in unicodedata.normalize('NFKD', name):
    if unicodedata.combining(ch):
      continue                                          # The accent of a decomposed letter
    if ord(ch) > 0x7E or ord(ch) < 0x20 or ch in MARLIN_RESERVED:
      ch = '_'
    out.append(ch)
  return ''.join(out)


def lfn_length(name):
  """Length of a FAT long name in UTF-16 units (what the 13-character VFAT entries hold)."""
  return len(name.encode('utf-16-le')) // 2


class SdBinaryUploadPlugin(octoprint.plugin.SettingsPlugin,
                octoprint.plugin.TemplatePlugin,
                octoprint.plugin.AssetPlugin,
                octoprint.plugin.SimpleApiPlugin,
                octoprint.plugin.EventHandlerPlugin):

  def __init__(self):
    super().__init__()
    self._busy = False
    self._lock = threading.Lock()
    self._cancel = threading.Event()   # Set by the Cancel button
    self._sd_status = None             # Waiting for the M27 answers (see _query_sd)
    self._query_lock = threading.Lock()

  ## SettingsPlugin

  def get_settings_defaults(self):
    return dict(
      update_channel='stable',   # Software Update: 'stable' (main releases) or 'develop' (pre-releases too)
      default_folder='/',        # SD folder suggested in the tab
      block_size=512,            # Max binary packet payload. The printer may ask for less (MAX_CMD_SIZE)
      timeout=1000,              # Protocol response timeout (ms)
      compression=True,          # heatshrink, when the firmware reports it
      max_name_length=26,        # Marlin long names: 13 x VFAT_ENTRIES_LIMIT (2 with the MKS TFT UI)
      ascii_names=True,          # Replace accents and other non-ASCII characters (see ascii_name)
      fallback_port='/dev/ttyUSB0',   # Used when the connection port is AUTO
      fallback_baudrate=250000,
      reconnect_delay=2,         # Seconds between closing the port and reconnecting OctoPrint
      create_folders=True,       # Create the destination with M470 (MEDIA_FOLDER_COMMANDS)
      auto_send=False,           # Send uploads into auto_folder to the SD card (see on_event)
      auto_folder='SD',          # OctoPrint folder for auto send; its subfolders map to SD folders
      detect_sd_print=True,      # On connect, make OctoPrint see an SD print already running (see _detect_sd_print)
    )

  ## TemplatePlugin

  def get_template_configs(self):
    return [
      dict(type='navbar', custom_bindings=True),        # Icon (and progress) in the top bar
      dict(type='generic', custom_bindings=True),       # The dialog it opens
      dict(type='settings', custom_bindings=False),
    ]

  def is_template_autoescaped(self):
    return True                  # The templates have no unescaped variables

  ## AssetPlugin

  def get_assets(self):
    return dict(js=['js/sdbinaryupload.js'])

  ## SimpleApiPlugin

  def is_api_protected(self):
    return True                  # Only logged-in users

  def get_api_commands(self):
    return dict(send=['path'], cancel=[])

  def on_api_get(self, request):
    import flask
    return flask.jsonify(
      busy=self._busy,
      binproto2=HAS_BINPROTO2,
      files=self._local_files(),
      default_folder=self._settings.get(['default_folder']),
      max_name_length=self._settings.get_int(['max_name_length']),
    )

  def on_api_command(self, command, data):
    import flask
    if command == 'cancel':
      if not self._busy:
        return flask.make_response('No transfer is running', 409)
      self._cancel.set()
      self._message(state='progress', text='Cancelling...')
      return flask.jsonify(cancelling=True)
    if command != 'send':
      return flask.abort(400)
    path = data.get('path', '')
    try:
      target = self._start(path, data.get('folder', self._settings.get(['default_folder'])), data.get('name'))
    except StartError as e:
      return flask.make_response(str(e), e.status)
    return flask.jsonify(started=True, target=target)

  ## EventHandlerPlugin

  def on_event(self, event, payload):
    if event == Events.CONNECTED and self._settings.get_boolean(['detect_sd_print']):
      threading.Thread(target=self._detect_sd_print, daemon=True).start()
    elif event == Events.UPLOAD and self._settings.get_boolean(['auto_send']):
      self._auto_send(payload)

  def _auto_send(self, payload):
    """Auto send: a file uploaded into the auto-send folder (e.g. 'SD/parts/a.gcode'
    from the slicer's upload dialog) goes to the same path on the SD card
    without that folder ('/parts/a.gcode'). Other uploads are left alone."""
    payload = payload or {}
    rel = auto_send_path(payload.get('path') or '', self._settings.get(['auto_folder']))
    if payload.get('target', 'local') != 'local' or rel is None:
      return
    folder, name = posixpath.split(rel)
    self._logger.info(f'SD Binary Upload: auto send of {payload["path"]}')
    try:
      job = ((self._printer.get_current_job() or {}).get('file') or {})
      if job.get('origin') == 'local' and job.get('path') == payload['path']:
        raise StartError('it was selected to print ("Upload and Print")', 409)
      self._start(payload['path'], folder, name,      # 'auto' opens the dialog in the browsers
                  on_start=lambda target: self._message(state='auto', path=payload['path'], target=target))
    except StartError as e:
      self._logger.info(f'SD Binary Upload: auto send of {payload["path"]} refused: {e}')
      self._message(state='notice',
                    text=f'{payload["path"]} was not sent to the SD card: {e}. Send it later from the SD dialog.')

  ## Helpers

  def _start(self, path, folder, name, on_start=None):
    """Check a send request and start the transfer thread. Returns the SD
    target; raises StartError (with an HTTP status) when it can't start.
    on_start(target) runs just before the thread, so it comes before its messages."""
    if not HAS_BINPROTO2:
      raise StartError("Python package 'marlin-binary-protocol' (binproto2) is not installed", 409)
    if self._printer.is_printing() or self._printer.is_paused():
      raise StartError('The printer is printing', 409)

    try:
      local = self._file_manager.path_on_disk('local', path)
    except Exception:
      raise StartError(f'File not found: {path}', 404)
    if not local or not os.path.isfile(local):
      raise StartError(f'File not found: {path}', 404)

    plain = self._settings.get_boolean(['ascii_names'])
    try:
      folder = sd_folder(folder)
      if plain:                                         # Each level: ascii_name() turns '/' into '_'
        folder = '/'.join(ascii_name(part) for part in folder.split('/'))
    except TransferError as e:
      raise StartError(str(e), 400)
    name = (name or posixpath.basename(path)).strip()
    if plain:
      name = ascii_name(name)
    if not name or '/' in name or '\\' in name:
      raise StartError(f'Invalid file name: {name}', 400)

    max_len = self._settings.get_int(['max_name_length'])
    if max_len and lfn_length(name) > max_len:
      raise StartError(f'The name has {lfn_length(name)} characters. The printer accepts up to {max_len}.', 400)
    target = f'{folder}/{name}'
    if len(target.encode('utf-8')) > MAX_SD_PATH_BYTES:
      raise StartError(f'The SD path is too long ({len(target.encode("utf-8"))} bytes, max {MAX_SD_PATH_BYTES}): {target}', 400)

    if self._busy:                                      # Before M27: OctoPrint is disconnected during a transfer
      raise StartError('A transfer is already running', 409)
    self._check_sd_idle()

    with self._lock:
      if self._busy:
        raise StartError('A transfer is already running', 409)
      self._busy = True
      self._cancel.clear()

    if on_start:
      on_start(target)
    threading.Thread(target=self._transfer, args=(local, folder, name), daemon=True).start()
    return target

  def _check_sd_idle(self):
    """Ask the firmware itself (M27) whether it is printing from the SD card.
    OctoPrint may not know about a print started from the printer's screen, and
    Marlin aborts the SD print when a file is opened for writing (openFileWrite).
    Raises StartError when printing, paused, or the answer can't be had."""
    if not self._printer.is_operational():
      raise StartError('OctoPrint is not connected to the printer, so it cannot check that the printer is not printing from the SD card', 409)
    if SD_PRINTING in self._query_sd()['status']:       # Marlin: printing or paused
      raise StartError('The printer is printing from the SD card', 409)

  def _query_sd(self, detect=False):
    """Send M27 through OctoPrint's connection and wait for the answer, read by
    on_gcode_received. With detect, also M27 C, whose answer is rewritten for
    OctoPrint when printing (see on_gcode_received). Returns the waiter dict;
    raises StartError when the printer doesn't answer."""
    with self._query_lock:
      waiter = dict(event=threading.Event(), status='', file=None if detect else '', opened='')
      self._sd_status = waiter
      try:
        self._printer.commands(['M27', 'M27 C'] if detect else ['M27'])
        if not waiter['event'].wait(SD_STATUS_TIMEOUT):
          raise StartError(f'The printer did not answer M27 (SD print status) in {SD_STATUS_TIMEOUT}s', 409)
      finally:
        self._sd_status = None
    return waiter

  def _detect_sd_print(self):
    """After OctoPrint connects: a print from the SD card that was already running
    (started from the printer's screen, OctoPrint restarted mid-print) leaves
    OctoPrint "Operational", because it only detects external SD prints of a
    file it saw opened. on_gcode_received turns the M27 C answer into that
    "File opened" line; OctoPrint's own M27 polling then finds the print running
    and switches to "Printing from SD" without sending anything to the printer."""
    time.sleep(SD_DETECT_DELAY)                         # Let OctoPrint's handshake (M115, M20) go first
    if (self._busy or not self._printer.is_operational()
        or self._printer.is_printing() or self._printer.is_paused()):
      return
    try:
      waiter = self._query_sd(detect=True)
    except StartError as e:
      self._logger.info(f'SD Binary Upload: SD print detection: {e}')
      return
    if waiter['opened']:
      self._logger.info(f'SD Binary Upload: running SD print detected, told OctoPrint "{waiter["opened"]}"')

  def on_gcode_received(self, comm, line, *args, **kwargs):
    """octoprint.comm.protocol.gcode.received: catches the answers to _query_sd's
    M27 and M27 C. While an SD print runs, the M27 C answer "Current file: DOSNAME
    Long name" becomes "File opened: DOSNAME Size: <total>", which OctoPrint
    handles like the printer opening that file (no command is sent)."""
    waiter = self._sd_status
    if waiter is None:
      return line
    if not waiter['status'] and (SD_PRINTING in line or SD_NOT_PRINTING in line):
      waiter['status'] = line.strip()
    elif waiter['file'] is None and line.startswith(SD_CURRENT_FILE):
      waiter['file'] = line.strip()
      printing = re.search(r'(\d+)/(\d+)', waiter['status']) if SD_PRINTING in waiter['status'] else None
      parts = waiter['file'][len(SD_CURRENT_FILE):].split()
      if printing and parts and parts[0] != '(no':
        waiter['opened'] = f'File opened: {parts[0]} Size: {printing.group(2)}'
        line = waiter['opened'] + '\n'
    if waiter['status'] and waiter['file'] is not None:
      waiter['event'].set()
    return line

  def _local_files(self):
    """All files in OctoPrint's local storage, as a flat sorted list of paths."""
    out = []

    def walk(entries):
      for entry in (entries or {}).values():
        if entry.get('type') == 'folder':
          walk(entry.get('children'))
        elif entry.get('path'):
          out.append(dict(path=entry['path'], size=entry.get('size')))

    try:
      walk(self._file_manager.list_files('local', recursive=True).get('local'))
    except Exception:
      self._logger.exception('Could not list the local files')
    return sorted(out, key=lambda f: f['path'].lower())

  def _message(self, **kwargs):
    self._plugin_manager.send_plugin_message(self._identifier, kwargs)

  def _connection_params(self):
    """(port, baudrate, profile) of the current connection, with fallbacks."""
    _, port, baud, profile = self._printer.get_current_connection()
    if not port or str(port).upper() == 'AUTO':
      port = self._settings.get(['fallback_port'])
    if not baud or str(baud).upper() == 'AUTO':
      baud = self._settings.get_int(['fallback_baudrate'])
    return port, int(baud), profile

  @staticmethod
  def _ascii(protocol, command, timeout=3.0):
    """Send one G-code line and wait for its 'ok'. binproto2's send_ascii resends
    the line until it gets an answer, and the late 'ok's of those copies later
    break the binary sync, so this sends it once. Returns False on no answer."""
    protocol.responses.clear()
    protocol.send_ascii_no_wait(command)
    end = time.time() + timeout
    while time.time() < end:
      while protocol.responses:
        token, _ = protocol.responses.popleft()
        if token == 'ok':
          return True
      time.sleep(0.01)
    return False

  def _check_cancel(self):
    if self._cancel.is_set():
      raise TransferCancelled('Cancelled')

  def _wait(self, seconds):
    """Sleep that the Cancel button interrupts."""
    if self._cancel.wait(seconds):
      raise TransferCancelled('Cancelled')

  def _transfer(self, local, folder, name):
    target = f'{folder}/{name}'
    reconnect = None
    protocol = None
    start = time.time()
    ok = False
    clean = True          # Printer left in G-code mode
    answering = True      # False while the printer may be stuck in an old binary session (no answer to G-code)
    final = None          # Last message, sent once OctoPrint is reconnected
    try:
      port, baud, profile = self._connection_params()
      if self._printer.is_operational():
        reconnect = (port, baud, profile)
        self._message(state='progress', text='Disconnecting OctoPrint...', percent=0)
        self._printer.disconnect()
        self._wait(1)

      self._check_cancel()
      self._message(state='progress', text=f'Opening {port} at {baud}...', percent=0)
      protocol = mbp.Protocol(port, baud, self._settings.get_int(['block_size']),
                              self._settings.get_int(['timeout']), self._logger)

      # Make sure the printer answers G-code. Still in binary mode from an
      # interrupted transfer: wait for its own timeout, then try again.
      if not self._ascii(protocol, 'M155 S0'):
        self._message(state='progress', percent=0,
                      text=f'No answer: the printer may still be in binary mode. Waiting {BINARY_MODE_TIMEOUT + 2}s...')
        clean = answering = False                       # Cancelled now: OctoPrint must wait too
        self._wait(BINARY_MODE_TIMEOUT + 2)
        if not self._ascii(protocol, 'M155 S0'):
          raise TransferError('The printer does not answer G-code')
        clean = True

      if folder and self._settings.get_boolean(['create_folders']):
        path = ''
        for part in folder.strip('/').split('/'):       # "exists" is fine; only the 'ok' is checked
          path += '/' + part
          self._check_cancel()
          if not self._ascii(protocol, f'M470 {path}'):
            raise TransferError(f'No answer to M470 {path}')

      time.sleep(0.2)
      protocol.responses.clear()                        # Nothing late may reach the binary session
      self._check_cancel()
      clean = False
      self._send_file(protocol, local, target)
      clean = True
      ok = True
    except TransferCancelled:
      self._logger.info(f'SD Binary Upload: transfer of {local} to {target} cancelled')
      if protocol is not None and not clean and answering:
        self._message(state='progress', text='Cancelling: removing the partial file...')
        clean = self._cleanup(protocol)                 # Marlin deletes the partial file
      final = dict(state='cancelled', target=target,
                   text=f'Transfer cancelled. Nothing was kept on the SD card.' if clean or not answering
                        else f'Transfer cancelled. {target} may be left partly written: check the SD card.')
    except Exception as e:
      self._logger.exception(f'SD Binary Upload: transfer of {local} to {target} failed')
      reason = str(e) or type(e).__name__               # binproto2 errors have no message
      if reason == 'Cannot open file on client':
        reason = 'The printer could not create the file (SD card, folder or name)'
      if protocol is not None and not clean and answering:
        clean = self._cleanup(protocol)
      final = dict(state='failed', text=f'Transfer failed: {reason}', target=target)
    finally:
      if protocol is not None:
        try:
          protocol.shutdown()
        except Exception:
          self._logger.exception('Error closing the binary protocol')

      if reconnect:
        if not clean:
          # The printer may still be in binary mode: OctoPrint can't connect until it times out
          self._message(state='progress', text=f'Waiting {BINARY_MODE_TIMEOUT + 2}s for the printer to leave binary mode before reconnecting...')
          time.sleep(BINARY_MODE_TIMEOUT + 2)
        else:
          time.sleep(self._settings.get_int(['reconnect_delay']))
        self._message(state='progress', text='Reconnecting OctoPrint...')
        try:
          port, baud, profile = reconnect
          self._printer.connect(port=port, baudrate=baud, profile=profile)
        except Exception:
          self._logger.exception('Could not reconnect OctoPrint')

      if ok:
        elapsed = time.time() - start
        self._logger.info(f'SD Binary Upload: {local} -> {target} in {elapsed:.0f}s')
        final = dict(state='done', text=f'Sent to {target} in {elapsed:.0f}s', target=target, percent=100)
      self._busy = False
      if final:
        self._message(**final)                          # Only now: the tab stays busy until the end

  def _cleanup(self, protocol):
    """After a failure in binary mode: abort the open file (Marlin deletes it)
    and go back to G-code mode. Returns True when the printer confirmed it."""
    try:
      protocol.responses.clear()
      # Reuse the transfer's FileTransferProtocol: binproto2 hands PFT replies to
      # the first one registered, so a new one would never see the answer.
      ft = getattr(protocol, 'sdbu_transfer', None) or mbp.FileTransferProtocol(protocol, timeout=2000, logger=self._logger)
      ft.responses.clear()
      protocol._send(mbp.FileTransferProtocol.protocol_id, mbp.FileTransferProtocol.Packet.ABORT)
      try:
        ft._await_response(2000)                        # PFT:success (or PFT:invalid: nothing open)
      except Exception:
        pass
      protocol.disconnect()                             # Binary CLOSE: back to G-code mode
      time.sleep(0.2)
      self._logger.info('SD Binary Upload: transfer aborted, printer back in G-code mode')
      return True
    except Exception:
      self._logger.exception('SD Binary Upload: could not abort the transfer cleanly')
      return False

  def _send_file(self, protocol, local, target):
    """binproto2's FileTransferProtocol.copy() with progress messages, write
    errors checked during the transfer and a checked close."""
    ft = mbp.FileTransferProtocol(protocol, logger=self._logger)
    protocol.sdbu_transfer = ft                          # For _cleanup()

    self._message(state='progress', text='Switching to binary mode...', percent=0)
    protocol.connect()                                  # M28 B1 + sync
    if ft.connect() is False:
      raise TransferError('The printer did not answer the file transfer query (BINARY_FILE_TRANSFER enabled?)')

    with open(local, 'rb') as f:
      data = f.read()
    size = len(data)

    compress = (self._settings.get_boolean(['compression']) and heatshrink is not None
                and ft.compression.get('algorithm') == 'heatshrink')
    if compress:
      data = heatshrink.encode(data, window_sz2=ft.compression['window'],
                               lookahead_sz2=ft.compression['lookahead'])
    ratio = size / max(len(data), 1)

    ft.open(target, compress, False)                    # Real transfer (not a dummy)
    ft.responses.clear()

    block = protocol.block_size
    blocks = max(1, math.ceil(len(data) / block))
    started = time.time()
    last = 0
    for i in range(blocks):
      self._check_cancel()
      ft.write(data[i * block:(i + 1) * block])
      while ft.responses:                               # Marlin answers a failed write with PFT:ioerror
        token, _ = ft.responses.popleft()
        if token in ('PFT:ioerror', 'PFT:invalid'):
          raise TransferError(f'SD card write error ({token})')
      now = time.time()
      if now - last >= 0.5 or i == blocks - 1:
        last = now
        sent = min((i + 1) * block, len(data))
        done = sent * ratio                             # In file bytes
        speed = done / 1024 / max(now - started, 0.001)
        self._message(state='progress', percent=round(100 * sent / len(data), 1),
                      text=f'{target}: {done / 1024:.0f} / {size / 1024:.0f} KB, {speed:.1f} KB/s'
                           + (f' (compressed {ratio:.1f}x)' if compress else ''))

    protocol._send(mbp.FileTransferProtocol.protocol_id, mbp.FileTransferProtocol.Packet.CLOSE)
    token, _ = ft._await_response(5000)
    if token != 'PFT:success':
      raise TransferError(f'The printer did not close the file ({token})')
    protocol.disconnect()                               # Back to G-code mode


__plugin_name__ = 'SD Binary Upload'
__plugin_pythoncompat__ = '>=3.7,<4'
__plugin_implementation__ = SdBinaryUploadPlugin()

GITHUB_USER = 'lincolncoutinho'
GITHUB_REPO = 'LCoutinho-OctoPrint-SDBinaryUpload'


def _get_update_information(*args, **kwargs):
  """Software Update: new versions are the GitHub releases (tag = version).

  Two channels, chosen in the plugin's settings:
    stable   releases of main (e.g., 0.3.0)
    develop  also the pre-releases built from develop (e.g., 0.4.0rc1)
  """
  plugin = __plugin_implementation__
  version = plugin._plugin_version
  develop = plugin._settings.get(['update_channel']) == 'develop'
  return dict(sdbinaryupload=dict(
    displayName='SD Binary Upload',
    displayVersion=version,
    type='github_release',
    user=GITHUB_USER,
    repo=GITHUB_REPO,
    current=version,
    prerelease=develop,
    prerelease_channel='develop' if develop else None,
    stable_branch=dict(branch='main', name='Stable', commitish=['main']),
    prerelease_branches=[dict(branch='develop', name='Development', commitish=['develop', 'main'])],
    pip=f'https://github.com/{GITHUB_USER}/{GITHUB_REPO}/archive/{{target_version}}.zip',
  ))


__plugin_hooks__ = {
  'octoprint.plugin.softwareupdate.check_config': _get_update_information,
  'octoprint.comm.protocol.gcode.received': __plugin_implementation__.on_gcode_received,
}
