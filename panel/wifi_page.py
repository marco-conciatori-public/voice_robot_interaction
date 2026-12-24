"""
The touch panel's Wi-Fi page, without its drawing (panel_app.py): both boards join the network chosen on it.

The RDK X3 does it through its supervisor (robot_link.panel.SUP_CMD_WIFI_SCAN / SUP_CMD_WIFI_CONNECT, its
network in the supervisor's status); the Jetson here, the panel running on it (JetsonWifi: robot_link.wifi on a
thread of its own). Each board scans and joins on its own: the list merges what both see, and joining reports for
each board, so one that fails (out of range for its antenna, a wrong password) says so without hiding the other.

A network is chosen from the list (the password asked on the keyboard, an open network with a second tap), typed
in whole (Other network: the name, then the password; a hidden network), or read from a Wi-Fi QR code shown to
the arm camera (a phone shares its network as one: WIFI:T:WPA;S:<name>;P:<password>;;), which fills in the
keyboard: Connect is still a tap of its own.
"""

import queue
import threading

from robot_link import wifi
from panel.keyboard import Keyboard

RDK_X3 = 'RDK X3'
JETSON = 'Jetson'

# a board's part of a join
JOINING = 'joining'
JOINED = 'joined'
FAILED = 'failed'
SKIPPED = 'skipped'  # not tried: the board was not reachable

# what the keyboard is typing
INPUT_SSID = 'ssid'
INPUT_PASSWORD = 'password'

_QR_SECURITY = {'WPA': 'WPA2', 'WPA2': 'WPA2', 'SAE': 'WPA3', 'WPA3': 'WPA3', 'WEP': 'WEP', 'NOPASS': '',
                'WPA2-EAP': '802.1X'}


# ---------------------------------------------------------------------- Wi-Fi QR codes

def _split_unescaped(text: str, separator: str) -> list:
    """text split at each separator not escaped with a backslash; the escapes stay (unescaped later)."""
    parts, current, escaped = [], [], False
    for character in text:
        if escaped:
            current.append(character)
            escaped = False
        elif character == '\\':
            current.append(character)
            escaped = True
        elif character == separator:
            parts.append(''.join(current))
            current = []
        else:
            current.append(character)
    parts.append(''.join(current))
    return parts


def _qr_value(raw: str) -> str:
    """A field's value: in double quotes when it could be read as hex (some generators), backslash escapes."""
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"' and raw[-2] != '\\':
        raw = raw[1:-1]
    return wifi.unescape(raw)


def parse_wifi_qr(text) -> dict:
    """A Wi-Fi QR code's text ('WIFI:T:WPA;S:Home;P:pass\\;word;H:false;;') as {ssid, password, security (as a scan
    names it: 'WPA2', 'WPA3', 'WEP', '802.1X', '' for open), hidden}; None when it is not one."""
    if not isinstance(text, str) or not text[:5].upper() == 'WIFI:':
        return None
    fields = {}
    for part in _split_unescaped(text[5:], ';'):
        key, separator, value = part.partition(':')
        if separator and key:
            fields[key.strip().upper()] = _qr_value(value)
    ssid = fields.get('S')
    if not ssid:
        return None
    password = fields.get('P', '')
    kind = fields.get('T', '').strip().upper()
    security = _QR_SECURITY.get(kind, 'WPA2' if password else '')
    return {'ssid': ssid, 'password': password, 'security': security,
            'hidden': fields.get('H', '').strip().lower() == 'true'}


# ---------------------------------------------------------------------- the list

def merge_networks(scans: dict, current: dict = None) -> list:
    """The networks the boards found, one per name: ssid, signal (the strongest), security, on (the boards on it),
    saved (the boards that have its password, their scan's saved). scans: board -> wifi.scan()'s list. current: board -> the network it is on now (None: none), which replaces what
    its scan saw, older; a board left out of it keeps its scan's. The ones a board is on first, then the strongest."""
    current = current or {}
    merged = {}
    for board, networks in scans.items():
        for network in networks or []:
            ssid = network.get('ssid')
            if not ssid:
                continue
            entry = merged.setdefault(ssid, {'ssid': ssid, 'signal': 0, 'security': network.get('security') or '',
                                             'on': [], 'saved': []})
            if (network.get('signal') or 0) > entry['signal']:
                entry['signal'] = network.get('signal') or 0
            if board not in current and network.get('in_use') and board not in entry['on']:
                entry['on'].append(board)
            if network.get('saved') and board not in entry['saved']:
                entry['saved'].append(board)
    for board, ssid in current.items():
        if ssid in merged and board not in merged[ssid]['on']:
            merged[ssid]['on'].append(board)
    order = list(scans) + [board for board in current if board not in scans]
    for entry in merged.values():
        entry['on'].sort(key=order.index)
    return sorted(merged.values(), key=lambda entry: (not entry['on'], -entry['signal'], entry['ssid'].lower()))


def current_network(status):
    """The network a board is on, from its wifi.status(): None when it is on none, joining one or in hotspot mode."""
    if status is None or status.get('state') != wifi.STATE_CONNECTED or status.get('mode') == wifi.MODE_HOTSPOT:
        return None
    return status.get('ssid')


def unsupported(security) -> str:
    """Why a network of that security cannot be joined from here, or None."""
    try:
        wifi.key_management('x' * wifi.PASSWORD_MIN, security)
    except wifi.WifiError as e:
        return str(e)
    return None


def describe_status(status, reachable: bool = True) -> tuple:
    """(text, kind) of a board's Wi-Fi (wifi.status()): kind 'ok', 'warning', 'off' or 'unknown'."""
    if status is None:
        return ('unreachable', 'unknown') if not reachable else ('--', 'unknown')
    state, ssid = status.get('state'), status.get('ssid')
    if status.get('mode') == wifi.MODE_HOTSPOT:
        return f'hotspot {ssid}', 'warning'
    if state == wifi.STATE_CONNECTED:
        parts = [str(ssid)]
        if status.get('signal') is not None:
            parts.append(f'{status["signal"]}%')
        if status.get('ip'):
            parts.append(status['ip'])
        return ' · '.join(parts), 'ok'
    if state == wifi.STATE_CONNECTING:
        return f'joining {ssid}' if ssid else 'joining', 'warning'
    if state == wifi.STATE_UNAVAILABLE:
        return 'Wi-Fi off', 'off'
    if state == wifi.STATE_UNMANAGED:
        return 'not run by NetworkManager', 'off'
    return 'not connected', 'off'


# ---------------------------------------------------------------------- the Jetson's Wi-Fi

class JetsonWifi:
    """robot_link.wifi on the Jetson, on a thread of its own: the UI loop asks (want_status, scan, connect), never
    waits, and collects the results (results()). Off (enabled false) on the PC, where the panel is not on the
    Jetson."""

    def __init__(self, interface: str, enabled: bool = True, status_interval: float = 10.0):
        self.interface = interface
        self.enabled = enabled
        self.status_interval = status_interval
        self._jobs = queue.Queue()
        self._results = queue.Queue()
        self._lock = threading.Lock()
        self._status = None
        self._status_asked = None  # monotonic time of the last status asked for
        self._status_pending = False

    def start(self) -> None:
        if self.enabled:
            threading.Thread(target=self._run, name='panel_jetson_wifi', daemon=True).start()

    @property
    def status(self):
        with self._lock:
            return self._status

    def want_status(self, now: float) -> None:
        """Read the Jetson's network again if the last reading is older than status_interval."""
        with self._lock:
            if not self.enabled or self._status_pending:
                return
            if self._status_asked is not None and now - self._status_asked < self.status_interval:
                return
            self._status_asked, self._status_pending = now, True
        self._jobs.put(('status', {}))

    def scan(self) -> None:
        if self.enabled:
            self._jobs.put(('scan', {}))

    def connect(self, ssid: str, password: str, security, hidden: bool, saved: bool = False) -> None:
        if self.enabled:
            self._jobs.put(('connect', {'ssid': ssid, 'password': password, 'security': security, 'hidden': hidden,
                                        'saved': saved}))

    def results(self) -> list:
        """(kind 'scan' | 'connect', ok, data: the networks, the status once joined, or the reason) of each job
        finished since the last call."""
        found = []
        while True:
            try:
                found.append(self._results.get_nowait())
            except queue.Empty:
                return found

    def _run(self) -> None:
        while True:
            kind, arguments = self._jobs.get()
            if kind == 'status':
                try:
                    status = wifi.status(self.interface)
                except Exception:
                    status = None
                with self._lock:
                    self._status, self._status_pending = status, False
                continue
            try:
                if kind == 'scan':
                    data = wifi.scan(self.interface)
                else:
                    data = wifi.connect(arguments['ssid'], arguments['password'], self.interface,
                                        security=arguments['security'], hidden=arguments['hidden'],
                                        saved=arguments['saved'])
                    with self._lock:
                        self._status = data
                self._results.put((kind, True, data))
            except wifi.WifiError as e:
                self._results.put((kind, False, str(e)))
            except Exception as e:
                self._results.put((kind, False, f'{type(e).__name__}: {e}'))


# ---------------------------------------------------------------------- the page

class WifiInput:
    """What the keyboard is typing: a network's name (INPUT_SSID) or its password (INPUT_PASSWORD)."""

    def __init__(self, what: str, ssid: str = '', security=None, hidden: bool = False, open_allowed: bool = False,
                 text: str = ''):
        self.what = what
        self.ssid = ssid
        self.security = security
        self.hidden = hidden
        self.open_allowed = open_allowed  # an empty password is an open network (a hidden one, or as a QR says)
        self.keyboard = Keyboard(text, max_length=wifi.SSID_MAX_BYTES if what == INPUT_SSID else 64)
        self.shown = True  # the password in clear: what is typed is easy to check, the robot has no onlookers

    def problem(self) -> str:
        if self.what == INPUT_SSID:
            return wifi.ssid_problem(self.keyboard.text)
        return wifi.password_problem(self.keyboard.text, open_allowed=self.open_allowed)


class WifiFlow:
    """The page's state: the boards' scans, the join in progress (or the last one), what the keyboard types, the QR
    code screen, and how far the list is scrolled. Times are time.monotonic() values passed in."""

    def __init__(self, boards: list, join_timeout: float = 120.0):
        self.boards = list(boards)
        self.join_timeout = join_timeout
        self.scans = {board: {'state': None, 'networks': [], 'error': None, 'at': None, 'id': None}
                      for board in self.boards}
        self.job = None
        # networks whose saved password a board refused: the next tap asks for it again
        self.saved_refused = set()
        self.input = None
        self.qr_open = False
        self.first = 0

    # ------------------------------------------------------------------ scans

    def scanning(self) -> bool:
        return any(scan['state'] == 'scanning' for scan in self.scans.values())

    def last_scan(self):
        times = [scan['at'] for scan in self.scans.values() if scan['at'] is not None]
        return max(times) if times else None

    def scan_started(self, board: str, now: float, command_id=None) -> None:
        self.scans[board].update(state='scanning', error=None, at=now, id=command_id)

    def scan_failed(self, board: str, error: str, command_id=None) -> bool:
        """A board's scan failed. False when it was not the board's last scan (an old answer, left alone)."""
        scan = self.scans.get(board)
        if scan is None or (command_id is not None and scan['id'] != command_id):
            return False
        scan.update(state='failed', networks=[], error=error)
        return True

    def scan_done(self, board: str, networks: list, command_id=None) -> bool:
        scan = self.scans.get(board)
        if scan is None or (command_id is not None and scan['id'] != command_id):
            return False
        scan.update(state='done', networks=list(networks or []), error=None)
        return True

    def networks(self, statuses: dict = None) -> list:
        """The list (merge_networks). statuses: board -> its live wifi.status() (None when not known): who is on
        which network comes from it rather than from the scan, which is older; a board joining is on none."""
        current = {}
        for board, status in (statuses or {}).items():
            part = self.job['boards'].get(board) if self.job is not None else None
            if part is not None and part['state'] == JOINING:
                current[board] = None
            elif status is not None:
                current[board] = current_network(status)
        return merge_networks({board: scan['networks'] for board, scan in self.scans.items()}, current)

    def scroll(self, rows: int, shown: int) -> None:
        self.first = max(0, min(self.first + rows, max(0, len(self.networks()) - shown)))

    # ------------------------------------------------------------------ the join

    def joining(self) -> bool:
        return self.job is not None and any(part['state'] == JOINING for part in self.job['boards'].values())

    def use_saved(self, network: dict) -> bool:
        """Whether a network of the list (merge_networks) is joined with the boards' saved passwords: it has one,
        every board has it saved, and none refused it since."""
        return (bool(network['security']) and set(self.boards) <= set(network['saved'])
                and network['ssid'] not in self.saved_refused)

    def job_started(self, ssid: str, parts: dict, now: float, saved: bool = False) -> None:
        """parts: board -> (state, command id or the reason when skipped). saved: with the saved passwords."""
        self.job = {'ssid': ssid, 'deadline': now + self.join_timeout, 'boards': {}, 'saved': saved}
        for board, (state, detail) in parts.items():
            self.job['boards'][board] = {'state': state, 'id': detail if state == JOINING else None,
                                         'text': None if state == JOINING else detail}

    def job_result(self, board: str, ok: bool, detail, command_id=None) -> bool:
        """A board's answer: detail is its status once joined, or the reason. True when it ended the join."""
        part = self.job['boards'].get(board) if self.job is not None else None
        if part is None or part['state'] != JOINING or (command_id is not None and part['id'] != command_id):
            return False
        part['state'] = JOINED if ok else FAILED
        if not ok and self.job['saved']:
            self.saved_refused.add(self.job['ssid'])
        elif ok and not self.job['saved']:
            self.saved_refused.discard(self.job['ssid'])  # a new password, saved now
        part['text'] = describe_status(detail)[0] if ok and isinstance(detail, dict) else (None if ok else detail)
        return not self.joining()

    def job_expired(self, now: float) -> bool:
        """Answers that never came (a link lost meanwhile): failed. True when that ended the join."""
        if not self.joining() or now < self.job['deadline']:
            return False
        for part in self.job['boards'].values():
            if part['state'] == JOINING:
                part['state'], part['text'] = FAILED, 'no answer'
        return True

    def job_summary(self) -> tuple:
        """(text, all joined) for the popup at the end of a join."""
        parts = self.job['boards']
        if all(part['state'] == JOINED for part in parts.values()):
            return f'Joined {self.job["ssid"]}', True
        words = []
        for board, part in parts.items():
            if part['state'] == JOINED:
                words.append(f'{board} joined')
            else:
                words.append(f'{board} {part["text"] or part["state"]}')
        return f'{self.job["ssid"]}: ' + ', '.join(words), False

    # ------------------------------------------------------------------ the keyboard

    def open_password(self, ssid: str, security, hidden: bool = False, password: str = '',
                      open_allowed: bool = False) -> None:
        self.input = WifiInput(INPUT_PASSWORD, ssid=ssid, security=security, hidden=hidden,
                               open_allowed=open_allowed, text=password)
        self.qr_open = False

    def open_ssid(self) -> None:
        self.input = WifiInput(INPUT_SSID)
        self.qr_open = False

    def close_input(self) -> None:
        self.input = None

    def submit(self):
        """Connect, or Next after the name: the join to start, (ssid, password, security, hidden), or None (the
        password comes next, or what is typed is not valid)."""
        entry = self.input
        if entry is None or entry.problem() is not None:
            return None
        if entry.what == INPUT_SSID:
            # a hidden network: WPA with a password, open without
            self.open_password(entry.keyboard.text, None, hidden=True, open_allowed=True)
            return None
        self.input = None
        return entry.ssid, entry.keyboard.text, entry.security, entry.hidden

    # ------------------------------------------------------------------ the QR code

    def open_qr(self) -> None:
        self.qr_open = True
        self.input = None

    def close_qr(self) -> None:
        self.qr_open = False

    def qr_read(self, text: str):
        """A QR code the camera read: a Wi-Fi one fills in the keyboard (its network's security as the scan saw
        it, if it did) and closes the QR code screen. Returns what it read (parse_wifi_qr) or None."""
        found = parse_wifi_qr(text)
        if found is None:
            return None
        security = found['security']
        for network in self.networks():
            if network['ssid'] == found['ssid']:
                security = network['security']
                break
        self.open_password(found['ssid'], security, hidden=found['hidden'], password=found['password'],
                           open_allowed=not security)
        return found
