"""Shared rate gate for all Allegro REST requests in the single Voltigo process."""
import os
import threading
import time
from urllib.parse import urlparse
import requests

RPS = max(0.5, min(30.0, float(os.getenv("VOLTIGO_ALLEGRO_RPS", "6"))))
CONCURRENCY = max(1, min(12, int(os.getenv("VOLTIGO_ALLEGRO_CONCURRENCY", "4"))))
_lock = threading.Lock()
_slots = threading.BoundedSemaphore(CONCURRENCY)
_next = 0.0
_pause_until = 0.0
_interval = 1.0 / RPS
_original = requests.sessions.Session.request

def wait_turn():
    global _next
    while True:
        with _lock:
            now = time.monotonic()
            delay = max(_next, _pause_until) - now
            if delay <= 0:
                _next = now + _interval
                return
        time.sleep(delay)

def observe(response):
    global _pause_until, _interval
    with _lock:
        if response.status_code == 429:
            try:
                retry = float(response.headers.get("Retry-After", "65"))
            except (TypeError, ValueError):
                retry = 65
            delay = max(65.0, retry)
            _pause_until = max(_pause_until, time.monotonic() + delay)
            _interval = min(2.0, max(1.0/RPS, _interval * 1.5))
            print("VOLTIGO_RATE: BACKOFF seconds=" + str(delay), flush=True)
        elif 200 <= response.status_code < 300:
            _interval = max(1.0/RPS, _interval * 0.999)

def gated_request(self, method, url, *args, **kwargs):
    if urlparse(str(url)).hostname != "api.allegro.pl":
        return _original(self, method, url, *args, **kwargs)
    headers = dict(kwargs.get("headers") or {})
    if not any(k.lower() == "user-agent" for k in headers):
        headers["User-Agent"] = "Voltigo/1.1"
    kwargs["headers"] = headers
    # Only retry GET on a 429; never replay an uncertain write.
    attempts = 2 if str(method).upper() == "GET" else 1
    for _ in range(attempts):
        with _slots:
            wait_turn()
            response = _original(self, method, url, *args, **kwargs)
            observe(response)
        if response.status_code != 429:
            return response
    return response

def install():
    if requests.sessions.Session.request is not gated_request:
        requests.sessions.Session.request = gated_request
        print("VOLTIGO_RATE: START rps=" + str(RPS) + " concurrency=" + str(CONCURRENCY), flush=True)


def health():
    with _lock:
        return {"configured_rps": RPS, "effective_rps": round(1.0/_interval,2),
                "cooldown_seconds": round(max(0,_pause_until-time.monotonic()),1)}
