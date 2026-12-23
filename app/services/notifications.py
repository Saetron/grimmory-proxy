import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from app.config import settings

logger = logging.getLogger("grimmory_proxy.notifications")

_EVENT_COLORS = {
    "new_releases": 0x3B82F6,
    "sync_error": 0xEF4444,
    "page_calc_error": 0xF59E0B,
    "test": 0x22C55E,
}


def _is_valid_http_url(url: str) -> bool:
    cleaned = str(url or "").strip()
    if not cleaned:
        return False
    try:
        parsed = urlparse(cleaned)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


class NotificationService:
    """Dispatches outgoing release & error notifications to Webhook, Discord, ntfy, and Pushover."""

    async def send_notification(
        self,
        event: str,
        title: str,
        message: str,
        details: Optional[Dict[str, Any]] = None,
        force: bool = False,
        overrides: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        if not force and not settings.notifications_enabled:
            return {"sent": 0, "channels": {}, "skipped": True}

        ov = overrides or {}
        webhook_url = (ov.get("notification_webhook_url") if "notification_webhook_url" in ov else settings.notification_webhook_url) or ""
        discord_url = (ov.get("notification_discord_webhook_url") if "notification_discord_webhook_url" in ov else settings.notification_discord_webhook_url) or ""
        ntfy_url = (ov.get("notification_ntfy_url") if "notification_ntfy_url" in ov else settings.notification_ntfy_url) or ""
        po_token = (ov.get("notification_pushover_token") if ov.get("notification_pushover_token") else settings.notification_pushover_token) or ""
        po_user = (ov.get("notification_pushover_user") if "notification_pushover_user" in ov else settings.notification_pushover_user) or ""

        webhook_url = webhook_url.strip()
        discord_url = discord_url.strip()
        ntfy_url = ntfy_url.strip()
        po_token = po_token.strip()
        po_user = po_user.strip()

        ts = datetime.now(timezone.utc).isoformat()
        color = _EVENT_COLORS.get(event, 0x6366F1)

        tasks: List[tuple[str, Any]] = []
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), follow_redirects=False) as client:
            if _is_valid_http_url(webhook_url):
                payload = {
                    "event": event,
                    "title": title,
                    "message": message,
                    "timestamp": ts,
                    "details": details or {},
                }
                tasks.append(("webhook", client.post(webhook_url, json=payload)))

            if _is_valid_http_url(discord_url):
                embed: Dict[str, Any] = {
                    "title": title[:256],
                    "description": message[:4096],
                    "color": color,
                    "timestamp": ts,
                }
                discord_payload = {"embeds": [embed]}
                tasks.append(("discord", client.post(discord_url, json=discord_payload)))

            if _is_valid_http_url(ntfy_url):
                tags = "books" if event == "new_releases" else ("white_check_mark" if event == "test" else "warning")
                headers = {
                    "Title": title[:250],
                    "Tags": tags,
                }
                tasks.append(("ntfy", client.post(ntfy_url, content=message.encode("utf-8"), headers=headers)))

            if po_token and po_user:
                po_data = {
                    "token": po_token,
                    "user": po_user,
                    "title": title[:250],
                    "message": message[:1024],
                }
                tasks.append(("pushover", client.post("https://api.pushover.net/1/messages.json", data=po_data)))

            if not tasks:
                return {"sent": 0, "channels": {}, "skipped": True, "reason": "No notification channels configured"}

            results: Dict[str, Any] = {}
            sent_count = 0
            responses = await asyncio.gather(*(coro for _, coro in tasks), return_exceptions=True)
            for (name, _), resp in zip(tasks, responses):
                if isinstance(resp, Exception):
                    err = str(resp).strip() or type(resp).__name__
                    logger.warning(f"Notification channel '{name}' failed for event '{event}': {err}")
                    results[name] = {"ok": False, "error": err}
                elif resp.status_code >= 400:
                    err = f"HTTP {resp.status_code}"
                    logger.warning(f"Notification channel '{name}' returned {err} for event '{event}'")
                    results[name] = {"ok": False, "status_code": resp.status_code, "error": err}
                else:
                    sent_count += 1
                    results[name] = {"ok": True, "status_code": resp.status_code}

            return {"sent": sent_count, "channels": results, "skipped": False}

    async def notify_new_missing_releases(self, new_items: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not new_items or not settings.notifications_enabled or not settings.notify_on_new_releases:
            return {"sent": 0, "channels": {}, "skipped": True}

        count = len(new_items)
        lines: List[str] = []
        for it in new_items[:10]:
            sname = str(it.get("series_name") or "").strip()
            title = str(it.get("title") or it.get("external_id") or "").strip()
            pub = str(it.get("published_date") or "").strip()
            line = f"• {sname}: {title}" if sname and sname.lower() not in title.lower() else f"• {title}"
            if pub:
                line += f" ({pub})"
            lines.append(line)
        if count > 10:
            lines.append(f"• ...and {count - 10} more")

        title = f"{count} New Release(s) Found on BOOK☆WALKER"
        message = "\n".join(lines)
        return await self.send_notification(
            event="new_releases",
            title=title,
            message=message,
            details={"count": count, "items": new_items[:20]},
        )

    async def notify_sync_error(self, error_message: str) -> Dict[str, Any]:
        if not settings.notifications_enabled or not settings.notify_on_sync_error:
            return {"sent": 0, "channels": {}, "skipped": True}
        return await self.send_notification(
            event="sync_error",
            title="Grimmory Proxy Sync Error",
            message=f"Catalog metadata sync failed: {error_message}",
            details={"error": error_message},
        )

    async def notify_page_calc_errors(self, error_count: int, total_books: int) -> Dict[str, Any]:
        if error_count <= 0 or not settings.notifications_enabled or not settings.notify_on_page_calc_error:
            return {"sent": 0, "channels": {}, "skipped": True}
        return await self.send_notification(
            event="page_calc_error",
            title="Grimmory Proxy Page Calculation Errors",
            message=f"Page calculation finished with {error_count} error(s) across {total_books} book(s).",
            details={"error_count": error_count, "total_books": total_books},
        )


notification_service = NotificationService()
