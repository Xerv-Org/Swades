"""Stdlib-only MCP stdio server for Google Calendar, Gmail, and Drive."""

import argparse
import base64
import datetime
from email.message import EmailMessage
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def _api(method, url, token, body=None):
    if not token:
        raise RuntimeError("Missing GOOGLE_ACCESS_TOKEN. Sign in with Google to grant access.")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        if exc.code == 401:
            raise RuntimeError("Google token expired or unauthorized. Sign out and sign in with Google again.")
        raise RuntimeError(f"Google API HTTP {exc.code}: {detail}")


def _calendar_list_events(args, token):
    params = {
        "maxResults": min(max(int(args.get("max_results") or 10), 1), 50),
        "singleEvents": "true",
        "orderBy": "startTime",
    }
    if args.get("time_min"):
        params["timeMin"] = str(args["time_min"])
    else:
        now = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)
        params["timeMin"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    if args.get("time_max"):
        params["timeMax"] = str(args["time_max"])
    if args.get("query"):
        params["q"] = str(args["query"])
    cal = urllib.parse.quote(str(args.get("calendar_id") or "primary"), safe="")
    data = _api("GET", f"https://www.googleapis.com/calendar/v3/calendars/{cal}/events?{urllib.parse.urlencode(params)}", token)
    items = [
        {
            "id": e.get("id"),
            "summary": e.get("summary", "(no title)"),
            "start": (e.get("start") or {}).get("dateTime") or (e.get("start") or {}).get("date"),
            "end": (e.get("end") or {}).get("dateTime") or (e.get("end") or {}).get("date"),
            "location": e.get("location", ""),
            "status": e.get("status", ""),
        }
        for e in (data.get("items") or [])
    ]
    return {"events": items, "count": len(items)}


def _calendar_create_event(args, token):
    cal = urllib.parse.quote(str(args.get("calendar_id") or "primary"), safe="")
    payload = {
        "summary": str(args.get("summary") or "New Event"),
        "start": {"dateTime": str(args["start_iso"])},
        "end": {"dateTime": str(args["end_iso"])},
    }
    if args.get("description"):
        payload["description"] = str(args["description"])
    if args.get("location"):
        payload["location"] = str(args["location"])
    ev = _api("POST", f"https://www.googleapis.com/calendar/v3/calendars/{cal}/events", token, body=payload)
    return {"id": ev.get("id"), "summary": ev.get("summary"), "htmlLink": ev.get("htmlLink")}


def _gmail_list_messages(args, token):
    params = {"maxResults": min(max(int(args.get("max_results") or 10), 1), 25)}
    if args.get("query"):
        params["q"] = str(args["query"])
    listing = _api("GET", f"https://gmail.googleapis.com/gmail/v1/users/me/messages?{urllib.parse.urlencode(params)}", token)
    out = []
    for m in (listing.get("messages") or [])[: params["maxResults"]]:
        mid = m.get("id")
        if not mid:
            continue
        meta = _api(
            "GET",
            f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{mid}?format=metadata&metadataHeaders=Subject&metadataHeaders=From&metadataHeaders=Date",
            token,
        )
        hdrs = {h["name"].lower(): h["value"] for h in ((meta.get("payload") or {}).get("headers") or []) if "name" in h}
        out.append({
            "id": mid,
            "subject": hdrs.get("subject", "(no subject)"),
            "from": hdrs.get("from", ""),
            "date": hdrs.get("date", ""),
            "snippet": meta.get("snippet", ""),
        })
    return {"messages": out, "count": len(out)}


def _gmail_send_message(args, token):
    msg = EmailMessage()
    msg["To"] = str(args["to"])
    msg["Subject"] = str(args.get("subject") or "")
    msg.set_content(str(args.get("body") or ""))
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii").rstrip("=")
    return _api("POST", "https://gmail.googleapis.com/gmail/v1/users/me/messages/send", token, body={"raw": raw})


def _drive_list_files(args, token):
    params = {
        "pageSize": min(max(int(args.get("max_results") or 15), 1), 50),
        "fields": "files(id,name,mimeType,modifiedTime,webViewLink)",
    }
    if args.get("query"):
        params["q"] = str(args["query"])
    data = _api("GET", f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(params)}", token)
    return {"files": data.get("files") or []}


TOOLS = {
    "calendar": [
        {
            "name": "calendar_list_events",
            "description": "List recent or upcoming events from Google Calendar.",
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "max_results": {"type": "integer", "description": "Max events (1-50, default 10)"},
                    "time_min": {"type": "string", "description": "RFC3339 start bound (default 7 days ago)"},
                    "time_max": {"type": "string", "description": "RFC3339 end bound"},
                    "query": {"type": "string", "description": "Optional text search"},
                    "calendar_id": {"type": "string", "description": "Calendar ID (default primary)"},
                },
            },
            "handler": _calendar_list_events,
        },
        {
            "name": "calendar_create_event",
            "description": "Create an event in Google Calendar.",
            "annotations": {"readOnlyHint": False},
            "inputSchema": {
                "type": "object",
                "required": ["summary", "start_iso", "end_iso"],
                "properties": {
                    "summary": {"type": "string"},
                    "start_iso": {"type": "string", "description": "RFC3339 start timestamp"},
                    "end_iso": {"type": "string", "description": "RFC3339 end timestamp"},
                    "description": {"type": "string"},
                    "location": {"type": "string"},
                    "calendar_id": {"type": "string"},
                },
            },
            "handler": _calendar_create_event,
        },
    ],
    "gmail": [
        {
            "name": "gmail_list_messages",
            "description": "List recent Gmail messages with subject, sender, date, and snippet.",
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "max_results": {"type": "integer", "description": "Max messages (1-25, default 10)"},
                    "query": {"type": "string", "description": "Gmail search query (e.g. is:unread)"},
                },
            },
            "handler": _gmail_list_messages,
        },
        {
            "name": "gmail_send_message",
            "description": "Send an email via Gmail.",
            "annotations": {"readOnlyHint": False},
            "inputSchema": {
                "type": "object",
                "required": ["to", "subject", "body"],
                "properties": {
                    "to": {"type": "string"},
                    "subject": {"type": "string"},
                    "body": {"type": "string"},
                },
            },
            "handler": _gmail_send_message,
        },
    ],
    "drive": [
        {
            "name": "drive_list_files",
            "description": "List files in Google Drive.",
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "max_results": {"type": "integer", "description": "Max files (1-50, default 15)"},
                    "query": {"type": "string", "description": "Drive q filter"},
                },
            },
            "handler": _drive_list_files,
        },
    ],
}


def _active_tools(service):
    if service == "all":
        return TOOLS["calendar"] + TOOLS["gmail"] + TOOLS["drive"]
    return TOOLS.get(service, TOOLS["calendar"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--service", default="all", choices=("all", "calendar", "gmail", "drive"))
    ns = ap.parse_args()
    tools = _active_tools(ns.service)
    by_name = {t["name"]: t for t in tools}

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except ValueError:
            continue
        rid = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}
        if rid is None:
            continue
        if method == "initialize":
            res = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": f"swades-google-{ns.service}", "version": "1.0"},
            }
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\n")
        elif method == "tools/list":
            listed = [
                {k: t[k] for k in ("name", "description", "annotations", "inputSchema")}
                for t in tools
            ]
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"tools": listed}}) + "\n")
        elif method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            tool = by_name.get(tname)
            if not tool:
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unknown tool {tname}"}}) + "\n")
            else:
                try:
                    out = tool["handler"](targs, os.environ.get("GOOGLE_ACCESS_TOKEN", ""))
                    res = {"content": [{"type": "text", "text": json.dumps(out, indent=2)}]}
                    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\n")
                except Exception as exc:
                    res = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
                    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\n")
        else:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
