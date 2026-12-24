"""Keep authenticated voice database reads off the Live file and message workers.

Code version: v1.0.0-codex.0
"""

from collections import deque
import json
from threading import Thread

from .wechat_live_store import live_resource_reference, media_event
from .wechat_live_voice_db import _MAX_REQUESTS, load_voice_batch


def voice_request(db, row):
    """Require a unique typed Live event before querying any native voice bytes."""
    event = media_event(db, row)
    if not event:
        return None
    proof = json.loads(event["provenance"])
    ref = live_resource_reference(event, proof, row["account"], row["peer"])
    if (not ref or proof["message_type"] != 34 or ref.get("variant", "original") != "original"
            or ref.get("voice_lookup_blocked") or row["server"] != proof["server_id"]
            or row["ordinal"] != 2 * proof["live_capture"]["local_id"]):
        return None
    return dict(ref, server_id=proof["server_id"], local_id=proof["live_capture"]["local_id"],
                unix_timestamp=proof["unix_timestamp"])


class VoiceQueue:
    """Only the file worker touches SQLite or changes the pending set."""

    def __init__(self, owner, native, stop, wake):
        self.owner = owner
        self.native = native
        self.stop = stop
        self.wake = wake
        self.waiting = {}
        self.results = deque()
        self.loading = False
        self.due = 0

    def offer(self, event_id, notice):
        if notice or event_id not in self.waiting:
            self.waiting[event_id] = notice
        if len(self.waiting) > 2048:
            self.waiting.pop(next(iter(self.waiting)))

    def _read(self, requests):
        result = {}
        try:
            result = load_voice_batch(self.owner, self.native, requests, self.stop)
        finally:
            if not self.stop.is_set():
                self.results.append((requests, result))
                self.wake.set()

    def step(self, db, now, cutoff, publish):
        if self.results:
            requests, result = self.results.popleft()
            self.loading = False
            for event, request in requests.items():
                if event not in self.waiting:
                    continue
                # The notice can arrive while the database read is in flight.
                notice = self.waiting[event]
                if event in result and publish(event, notice, request, result[event]):
                    self.waiting.pop(event)
                elif request["unix_timestamp"] < cutoff:
                    # The historical recall sweep will revisit an older miss.
                    self.waiting.pop(event)
        if self.loading or not self.waiting:
            return None
        if now < self.due:
            return self.due
        batch = {}
        for event in list(self.waiting):
            row = db.execute(
                "SELECT * FROM events WHERE id=? AND account=? AND ordinal%2=0 "
                "AND NOT EXISTS (SELECT 1 FROM pending_media WHERE event_id=events.id) "
                "AND NOT EXISTS (SELECT 1 FROM retained_media WHERE event_id=events.id)", (event, self.owner),
            ).fetchone()
            request = voice_request(db, row) if row else None
            if not request or not self.waiting[event] and request["unix_timestamp"] < cutoff:
                self.waiting.pop(event)
                continue
            batch[event] = request
            if len(batch) == _MAX_REQUESTS:
                break
        if batch:
            self.due = now + 30
            thread = Thread(target=self._read, args=(batch,), name="wechat-live-voice", daemon=True)
            try:
                thread.start()
            except RuntimeError:
                return self.due
            self.loading = True
        return None
