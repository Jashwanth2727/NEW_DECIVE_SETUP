"""vitals_local_socket.py -- the vitals kiosk's link to the LOCAL Socket.IO server on port 8790 (2026-11-20).

ONE PORT FOR VAD AND VITALS. The VAD daemon (RPiV10.2, ohealth-daemon) hosts ws://127.0.0.1:8790. This
module connects to it as a client and hands over every vitals event; the daemon sends them to the app with
the backend's names and payloads, and answers the app's 'get_vitals' / 'clear_vitals' (RPiV10.2
local_socket.py). The kiosk keeps POSTing to the backend exactly as before.

What the app gets on 8790 (the same as the backend's socket, vitalsService.api.js):
    'vital_update'          {"success": true, "data": <the record POSTed to /vitals/update>, "source": "live"}
    'vital_status_update'   {"bp"/"spo2"/"temp": {"status", "imageURL"}, "displayText": {...}|null}
                            (transformStatusToSocketFormat: the max-two-vitals rule and the 7-language texts;
                            not ported: the server-side searchQuestionVitals audio lookup)
    'get_vitals' (request)  -> latest record, or "No current records for this kiosk"
    'clear_vitals' (request)

Internal events, this module -> daemon: 'vitals_kiosk_update' (record), 'vitals_kiosk_status' (formatted
status), 'vitals_kiosk_new_patient', 'vitals_kiosk_sync' {"latest": record|None} on every (re)connect;
daemon -> here: 'vitals_kiosk_cleared' (the app sent clear_vitals).

When the daemon is down or restarting, this module retries every few seconds; on reconnect it hands the
daemon the current patient's latest record, so the app's 'get_vitals' answers correctly again. Status and
update events that happen while it is down are not replayed (the app catches up with 'get_vitals').
The backend gets everything either way.

Settings (environment): VITALS_LOCAL_SOCKET=0 turns it off; VITALS_LOCAL_SOCKET_URL
(http://127.0.0.1:8790). Needs python-socketio and websocket-client (Debian: python3-socketio
python3-websocket). Runs in its own threads; publish() never blocks the kiosk's asyncio loop.

The kiosk calls publish('vitals_update', record) and publish('vitals_status', raw_status) with what it POSTs
to the backend, and new_patient() between patients.
"""
from __future__ import annotations

import copy
import os
import queue
import threading
import time

ENABLED = os.environ.get('VITALS_LOCAL_SOCKET', '1') != '0'
URL = os.environ.get('VITALS_LOCAL_SOCKET_URL', 'http://127.0.0.1:8790') or 'http://127.0.0.1:8790'
RETRY_SEC = 3.0
RETRY_LOG_EVERY_SEC = 60.0

# DISPLAY_TEXT_CONFIG from vitalsService.api.js, copied as is
DISPLAY_TEXT_CONFIG = {
    "bp_spo2_measure": {
        "hi": "आपका रक्तचाप, नाड़ी की गति और रक्त में ऑक्सीजन का स्तर मापा जा रहा है।",
        "en": "Measuring your blood pressure, pulse rate, and blood oxygen level.",
        "gu": "તમારું બ્લડ પ્રેશર, નાડીનો દર અને લોહીમાં ઓક્સિજનનું સ્તર માપવામાં આવી રહ્યું છે.",
        "te": "మీ రక్తపోటు, నాడి వేగం మరియు రక్తంలోని ఆక్సిజన్ స్థాయిని కొలుస్తున్నాం.",
        "mr": "तुमचा रक्तदाब, नाडीचा वेग आणि रक्तातील ऑक्सिजनची पातळी मोजत आहोत.",
        "kn": "ನಿಮ್ಮ ರಕ್ತದ ಒತ್ತಡ, ನಾಡಿ ಬಡಿತ ಮತ್ತು ರಕ್ತದಲ್ಲಿನ ಆಮ್ಲಜನಕದ ಮಟ್ಟವನ್ನು ಅಳೆಯುತ್ತಿದ್ದೇವೆ.",
        "doi": "तुंदा रक्तचाप, नाड़ी दी रफ्तार ते खून च ऑक्सीजन दा स्तर मापेआ जा रया ऐ।"
    },
    "temperature_measure": {
        "hi": "आपके शरीर का तापमान मापा जा रहा है।",
        "en": "Measuring your body temperature.",
        "gu": "તમારા શરીરનું તાપમાન માપવામાં આવી રહ્યું છે.",
        "te": "మీ శరీర ఉష్ణోగ్రతను కొలుస్తున్నాం.",
        "mr": "तुमच्या शरीराचे तापमान मोजत आहोत.",
        "kn": "ನಿಮ್ಮ ದೇಹದ ತಾಪಮಾನವನ್ನು ಅಳೆಯುತ್ತಿದ್ದೇವೆ.",
        "doi": "तुंदे शरीर दा तापमान मापेआ जा रया ऐ।"
    },
    "spo2_measure": {
        "hi": "आपके रक्त में ऑक्सीजन का स्तर मापा जा रहा है।",
        "en": "Measuring your blood oxygen level.",
        "gu": "તમારા લોહીમાં ઓક્સિજનનું સ્તર માપવામાં આવી રહ્યું છે.",
        "te": "మీ రక్తంలోని ఆక్సిజన్ స్థాయిని కొలుస్తున్నాం.",
        "mr": "तुमच्या रक्तातील ऑक्सिजनची पातळी मोजत आहोत.",
        "kn": "ನಿಮ್ಮ ರಕ್ತದಲ್ಲಿನ ಆಮ್ಲಜನಕದ ಮಟ್ಟವನ್ನು ಅಳೆಯುತ್ತಿದ್ದೇವೆ.",
        "doi": "तुंदे खून च ऑक्सीजन दा स्तर मापेआ जा रया ऐ।"
    },
    "bp_measure": {
        "hi": "आपका रक्तचाप और नाड़ी की गति मापी जा रही है।",
        "en": "Measuring your blood pressure and pulse rate.",
        "gu": "તમારું બ્લડ પ્રેશર અને નાડીનો દર માપવામાં આવી રહ્યો છે.",
        "te": "మీ రక్తపోటు మరియు నాడి వేగాన్ని కొలుస్తున్నాం.",
        "mr": "तुमचा रक्तदाब आणि नाडीचा वेग मोजत आहोत.",
        "kn": "ನಿಮ್ಮ ರಕ್ತದ ಒತ್ತಡ ಮತ್ತು ನಾಡಿ ಬಡಿತವನ್ನು ಅಳೆಯುತ್ತಿದ್ದೇವೆ.",
        "doi": "तुंदा रक्तचाप ते नाड़ी दी रफ्तार मापेआ जा रया ऐ।"
    },
    "spo2_temp_measure": {
        "hi": "आपके रक्त में ऑक्सीजन का स्तर और शरीर का तापमान मापा जा रहा है।",
        "en": "Measuring your blood oxygen level and body temperature.",
        "gu": "તમારા લોહીમાં ઓક્સિજનનું સ્તર અને શરીરનું તાપમાન માપવામાં આવી રહ્યું છે.",
        "te": "మీ రక్తంలోని ఆక్సిజన్ స్థాయి మరియు శరీర ఉష్ణోగ్రతను కొలుస్తున్నాం.",
        "mr": "तुमच्या रक्तातील ऑक्सिजनची पातळी आणि शरीराचे तापमान मोजत आहोत.",
        "kn": "ನಿಮ್ಮ ರಕ್ತದಲ್ಲಿನ ಆಮ್ಲಜನಕದ ಮಟ್ಟ ಮತ್ತು ದೇಹದ ತಾಪಮಾನವನ್ನು ಅಳೆಯುತ್ತಿದ್ದೇವೆ.",
        "doi": "तुंदे खून च ऑक्सीजन दा स्तर ते शरीर दा तापमान मापेआ जा रया ऐ।"
    },
    "bp_temp_measure": {
        "hi": "आपका रक्तचाप, नाड़ी की गति और शरीर का तापमान मापा जा रहा है।",
        "en": "Measuring your blood pressure, pulse rate, and body temperature.",
        "gu": "તમારું બ્લડ પ્રેશર, નાડીનો દર અને શરીરનું તાપમાન માપવામાં આવી રહ્યું છે.",
        "te": "మీ రక్తపోటు, నాడి వేగం మరియు శరీర ఉష్ణోగ్రతను కొలుస్తున్నాం.",
        "mr": "तुमचा रक्तदाब, नाडीचा वेग आणि शरीराचे तापमान मोजत आहोत.",
        "kn": "ನಿಮ್ಮ ರಕ್ತದ ಒತ್ತಡ, ನಾಡಿ ಬಡಿತ ಮತ್ತು ದೇಹದ ತಾಪಮಾನವನ್ನು ಅಳೆಯುತ್ತಿದ್ದೇವೆ.",
        "doi": "तुंदा रक्तचाप, नाड़ी दी रफ्तार ते शरीर दा तापमान मापेआ जा रया ऐ।"
    }
}


def _active(s) -> bool:
    return isinstance(s, dict) and s.get('start') is True


def restrict_to_max_two_vitals(status: dict) -> dict:
    """backend restrictToMaxTwoVitals: all 3 active -> keep BP + SpO2, temp off."""
    bp, spo2, temp = status.get('bp'), status.get('spo2'), status.get('temp')
    if _active(bp) and _active(spo2) and _active(temp):
        return {'bp': dict(bp), 'spo2': dict(spo2), 'temp': {'start': False}}
    return status


def determine_display_text_key(status: dict):
    """backend determineDisplayTextKey."""
    bp, spo2, temp = (_active(status.get(k)) for k in ('bp', 'spo2', 'temp'))
    if bp and spo2:
        return 'bp_spo2_measure'
    if bp and temp:
        return 'bp_temp_measure'
    if spo2 and temp:
        return 'spo2_temp_measure'
    if bp:
        return 'bp_measure'
    if spo2:
        return 'spo2_measure'
    if temp:
        return 'temperature_measure'
    return None


def status_to_socket_format(status: dict) -> dict:
    """backend transformStatusToSocketFormat (without the server-side audio lookup)."""
    r = restrict_to_max_two_vitals(status)
    key = determine_display_text_key(r)
    return {
        'bp': {'status': _active(r.get('bp')), 'imageURL': ''},
        'spo2': {'status': _active(r.get('spo2')), 'imageURL': ''},
        'temp': {'status': _active(r.get('temp')), 'imageURL': ''},
        'displayText': copy.deepcopy(DISPLAY_TEXT_CONFIG[key]) if key else None,
    }


class VitalsLink:
    def __init__(self, kiosk_id: str, log):
        import socketio
        self.kiosk_id, self.log = kiosk_id, log
        self._lock = threading.Lock()
        self._latest = None             # newest record of the current patient (None = cleared)
        self._q = queue.Queue()
        self._connected = threading.Event()
        self.sio = socketio.Client(reconnection=False, logger=False, engineio_logger=False)

        @self.sio.event
        def connect():
            with self._lock:
                latest = copy.deepcopy(self._latest)
            self.sio.emit('vitals_kiosk_sync', {'kiosk_id': self.kiosk_id, 'latest': latest})
            self._connected.set()
            self.log(f'  [LocalSock] connected to the local socket {URL} (latest record handed over: '
                     f'{"patient_seq " + str(latest.get("patient_seq")) if latest else "none"})')

        @self.sio.event
        def disconnect(*a):
            self._connected.clear()

        @self.sio.on('vitals_kiosk_cleared')
        def on_cleared(data=None):
            with self._lock:
                self._latest = None
            self.log('  [LocalSock] the app cleared the vitals (clear_vitals)')

        threading.Thread(target=self._connect_loop, daemon=True, name='vitals-link-connect').start()
        threading.Thread(target=self._send_loop, daemon=True, name='vitals-link-send').start()

    def _connect_loop(self):
        down_since, last_log = None, None
        while True:
            try:
                self.sio.connect(URL, transports=['websocket'], wait_timeout=5)
                down_since = None
                self.sio.wait()               # returns when the connection drops
                self.log(f'  [LocalSock] lost the local socket {URL} -- retrying every {RETRY_SEC:.0f} s')
            except Exception as e:
                now = time.monotonic()
                if down_since is None:
                    down_since = now
                if last_log is None or now - last_log >= RETRY_LOG_EVERY_SEC:
                    last_log = now
                    self.log(f'  [LocalSock] local socket {URL} not reachable ({type(e).__name__}: {e}) -- '
                             f'is ohealth-daemon running? Retrying every {RETRY_SEC:.0f} s; the backend '
                             f'still gets everything')
                try:
                    self.sio.disconnect()
                except Exception:
                    pass
            time.sleep(RETRY_SEC)

    # -- called from the kiosk (asyncio loop): never block -----------------------------------------
    def publish(self, kind: str, payload: dict):
        """kind 'vitals_update' = the record POSTed to /vitals/update; 'vitals_status' = the body POSTed
        to /vitals/updateStatus."""
        p = copy.deepcopy(payload)          # the kiosk's dicts may change after this call
        if kind == 'vitals_update':
            with self._lock:
                self._latest = p
            self._q.put(('vitals_kiosk_update', p))
        elif kind == 'vitals_status':
            self._q.put(('vitals_kiosk_status', status_to_socket_format(p)))

    def new_patient(self):
        """Between patients: 'get_vitals' must not return the previous patient's vitals."""
        with self._lock:
            self._latest = None
        self._q.put(('vitals_kiosk_new_patient', {}))

    def _send_loop(self):
        while True:
            event, payload = self._q.get()
            if not self._connected.is_set():
                continue                     # down: dropped; the latest record goes over on reconnect
            try:
                self.sio.emit(event, payload)
            except Exception as e:
                self.log(f'  [LocalSock] send {event} failed (non-fatal): {type(e).__name__}: {e}')


def start(kiosk_id: str, log):
    """-> VitalsLink, or None (off, or the packages are missing: the kiosk runs on without it)."""
    if not ENABLED:
        log('  [LocalSock] OFF (VITALS_LOCAL_SOCKET=0)')
        return None
    try:
        import websocket  # noqa: F401  (websocket-client: the Socket.IO client's WebSocket transport)
        link = VitalsLink(kiosk_id, log)
    except (Exception, SystemExit) as e:
        log(f'  [warn] Local socket link NOT started ({type(e).__name__}: {e}) -- vitals still go to the '
            f'backend as before')
        return None
    log(f'  ✓ Local socket: vitals go to {URL} (the VAD daemon\'s local socket) -- the app gets vital_update, '
        f'vital_status_update and can ask get_vitals / clear_vitals there')
    return link
