import json
import os
import time
import uuid
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, quote, urlencode, urlparse
from urllib.request import Request, urlopen

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")


def sb(method, table, params=None, body=None, prefer=None):
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError("Missing SUPABASE_URL or SUPABASE_KEY")

    url = f"{SUPABASE_URL}/rest/v1/{table}"
    if params:
        url += "?" + urlencode(params, safe="(),.*:")

    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer

    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=12) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else None


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def get_blocked_set(uid):
    blocked = {uid}
    rows = sb("GET", "ts_blocks", {"select": "blocker_uid,blocked_uid", "or": f"(blocker_uid.eq.{uid},blocked_uid.eq.{uid})"}) or []
    for r in rows:
        if r.get("blocker_uid"):
            blocked.add(r["blocker_uid"])
        if r.get("blocked_uid"):
            blocked.add(r["blocked_uid"])
    return blocked


def cleanup_user_room(uid, room_id=None, close_room=True, closed_by=None):
    if room_id and close_room:
        sb(
            "PATCH",
            "ts_rooms",
            {"room_id": f"eq.{room_id}"},
            {"status": "closed", "closed_by": closed_by or uid},
            prefer="return=minimal",
        )
        sb("DELETE", "ts_queue", {"room_id": f"eq.{room_id}"})
    sb("DELETE", "ts_queue", {"uid": f"eq.{uid}"})


class handler(BaseHTTPRequestHandler):
    def _json(self, code, payload):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_header()
        self.wfile.write(raw)

    def do_OPTIONS(self):
        self._json(200, {"ok": True})

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        action = (qs.get("action") or ["health"])[0]

        try:
            if action == "health":
                self._json(200, {"ok": True, "runtime": "python", "db": bool(SUPABASE_URL and SUPABASE_KEY)})
                return

            if action == "match":
                uid = (qs.get("uid") or [""])[0].strip()
                if not uid:
                    return self._json(400, {"ok": False, "error": "missing uid"})

                # Delete stale waiting entries older than 90s
                stale_cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 90))
                sb("DELETE", "ts_queue", {"status": "eq.waiting", "updated_at": f"lt.{stale_cutoff}"})

                # Check if already matched in an active room
                mine = sb("GET", "ts_queue", {"select": "*", "uid": f"eq.{uid}", "limit": "1"}) or []
                if mine and mine[0].get("status") == "matched" and mine[0].get("room_id"):
                    room_id = mine[0]["room_id"]
                    rooms = sb("GET", "ts_rooms", {"select": "*", "room_id": f"eq.{room_id}", "limit": "1"}) or []
                    if rooms and rooms[0].get("status") == "active":
                        partner = rooms[0]["user_b"] if rooms[0]["user_a"] == uid else rooms[0]["user_a"]
                        return self._json(200, {"ok": True, "matched": True, "room_id": room_id, "partner_uid": partner})

                blocked = get_blocked_set(uid)
                waiting = sb("GET", "ts_queue", {"select": "*", "status": "eq.waiting", "order": "updated_at.asc", "limit": "30"}) or []

                partner_row = None
                for row in waiting:
                    cand = row.get("uid")
                    if cand and cand not in blocked:
                        partner_row = row
                        break

                if partner_row:
                    partner_uid = partner_row["uid"]
                    room_id = f"r_{uuid.uuid4().hex[:10]}"

                    # Try atomic claim on waiting row
                    claimed = sb(
                        "PATCH",
                        "ts_queue",
                        {"uid": f"eq.{partner_uid}", "status": "eq.waiting"},
                        {"status": "matched", "room_id": room_id, "partner_uid": uid, "updated_at": now_iso()},
                        prefer="return=representation",
                    ) or []

                    if claimed:
                        sb(
                            "POST",
                            "ts_rooms",
                            body={"room_id": room_id, "user_a": partner_uid, "user_b": uid, "status": "active"},
                            prefer="return=minimal",
                        )
                        sb(
                            "POST",
                            "ts_queue",
                            body={"uid": uid, "status": "matched", "room_id": room_id, "partner_uid": partner_uid, "updated_at": now_iso()},
                            prefer="resolution=merge-duplicates,return=minimal",
                        )
                        return self._json(200, {"ok": True, "matched": True, "room_id": room_id, "partner_uid": partner_uid})

                # Put current user in waiting queue
                sb(
                    "POST",
                    "ts_queue",
                    body={"uid": uid, "status": "waiting", "room_id": None, "partner_uid": None, "updated_at": now_iso()},
                    prefer="resolution=merge-duplicates,return=minimal",
                )
                return self._json(200, {"ok": True, "matched": False, "status": "waiting"})

            if action == "msgs":
                room_id = (qs.get("room_id") or [""])[0].strip()
                after_id = int((qs.get("after_id") or ["0"])[0] or "0")
                if not room_id:
                    return self._json(400, {"ok": False, "error": "missing room_id"})

                rooms = sb("GET", "ts_rooms", {"select": "status,closed_by", "room_id": f"eq.{room_id}", "limit": "1"}) or []
                room_status = rooms[0]["status"] if rooms else "closed"
                closed_by = rooms[0].get("closed_by") if rooms else None

                params = {"select": "id,room_id,sender,text,created_at", "room_id": f"eq.{room_id}", "order": "id.asc"}
                if after_id > 0:
                    params["id"] = f"gt.{after_id}"
                msgs = sb("GET", "ts_msgs", params) or []
                return self._json(200, {"ok": True, "msgs": msgs, "room_status": room_status, "closed_by": closed_by})

            self._json(400, {"ok": False, "error": "unknown action"})
        except Exception as e:
            self._json(500, {"ok": False, "error": str(e)})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            data = json.loads(raw or "{}")
            action = data.get("action")

            if action == "send":
                room_id = (data.get("room_id") or "").strip()
                sender = (data.get("sender") or "").strip()
                text = (data.get("text") or "").strip()
                if not room_id or not sender or not text:
                    return self._json(400, {"ok": False, "error": "missing fields"})

                rooms = sb("GET", "ts_rooms", {"select": "status", "room_id": f"eq.{room_id}", "limit": "1"}) or []
                if not rooms or rooms[0].get("status") != "active":
                    return self._json(409, {"ok": False, "error": "room_closed"})

                rows = sb(
                    "POST",
                    "ts_msgs",
                    body={"room_id": room_id, "sender": sender, "text": text[:1000]},
                    prefer="return=representation",
                ) or []
                return self._json(200, {"ok": True, "msg": rows[0] if rows else None})

            if action == "next" or action == "leave":
                uid = (data.get("uid") or "").strip()
                room_id = (data.get("room_id") or "").strip()
                if uid:
                    cleanup_user_room(uid, room_id or None, close_room=True, closed_by=uid)
                return self._json(200, {"ok": True})

            if action == "block":
                uid = (data.get("uid") or "").strip()
                target_uid = (data.get("target_uid") or "").strip()
                room_id = (data.get("room_id") or "").strip()
                if not uid or not target_uid:
                    return self._json(400, {"ok": False, "error": "missing uid/target_uid"})

                sb(
                    "POST",
                    "ts_blocks",
                    body={"blocker_uid": uid, "blocked_uid": target_uid},
                    prefer="resolution=ignore-duplicates,return=minimal",
                )
                cleanup_user_room(uid, room_id or None, close_room=True, closed_by=uid)
                return self._json(200, {"ok": True, "blocked": True})

            if action == "report":
                uid = (data.get("uid") or "").strip()
                target_uid = (data.get("target_uid") or "").strip()
                room_id = (data.get("room_id") or "").strip()
                reason = (data.get("reason") or "abuse").strip()[:120]
                also_block = bool(data.get("block", True))
                if not uid or not target_uid:
                    return self._json(400, {"ok": False, "error": "missing uid/target_uid"})

                sb(
                    "POST",
                    "ts_reports",
                    body={"reporter_uid": uid, "reported_uid": target_uid, "room_id": room_id or None, "reason": reason},
                    prefer="return=minimal",
                )
                if also_block:
                    sb(
                        "POST",
                        "ts_blocks",
                        body={"blocker_uid": uid, "blocked_uid": target_uid},
                        prefer="resolution=ignore-duplicates,return=minimal",
                    )
                cleanup_user_room(uid, room_id or None, close_room=True, closed_by=uid)
                return self._json(200, {"ok": True, "reported": True, "blocked": also_block})

            self._json(400, {"ok": False, "error": "unknown action"})
        except Exception as e:
            self._json(500, {"ok": False, "error": str(e)})
