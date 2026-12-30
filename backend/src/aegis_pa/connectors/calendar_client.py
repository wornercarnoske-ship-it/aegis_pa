from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import delete, select

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import LocalCalendarEventRecord
from aegis_pa.harness.safety import sanitize_html_to_text
from aegis_pa.runtime.relative_dates import event_span, local_wall
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec
from aegis_pa.security.google_oauth import SCOPE_CAL_READ, GoogleOAuthManager
from aegis_pa.tenancy import get_tenant_context

logger = logging.getLogger(__name__)

GCAL_BASE = "https://www.googleapis.com/calendar/v3"
TZ_CN = ZoneInfo("Asia/Shanghai")


def _parse_iso_dt(value: str) -> datetime:
    v = value.strip()
    if len(v) == 10:  # YYYY-MM-DD all-day
        dt = datetime.fromisoformat(f"{v}T00:00:00")
        return dt.replace(tzinfo=TZ_CN)
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_CN)
    return dt.astimezone(TZ_CN)


def _local_events(events, zone):
    return [
        {**event, **{key: _parse_iso_dt(event[key]).astimezone(zone).isoformat() for key in ("start", "end")}}
        for event in events
    ]


def _window_label(start: str, end: str) -> str:
    """Render the ending date too when a local interval crosses midnight."""
    right = end[11:16] if start[:10] == end[:10] else end[:16]
    return f"{start[:16]} ~ {right}"


_SCOPE = {
    "type": "string", "enum": ["visible", "primary", "all"],
    "description": "默认 visible 汇总主日历和勾选的日历，明确只查主日历时用 primary，全部可读日历用 all。",
}


def _calendar_sources(entries: list[dict], scope: str) -> list[dict]:
    if scope not in _SCOPE["enum"]:
        raise ValueError("未知的日历范围")
    sources = {}
    for item in entries:
        if item.get("deleted") or item.get("accessRole") not in {"owner", "writer", "reader"}:
            continue
        if not item.get("primary") and (
            scope == "primary" or (scope == "visible" and (item.get("hidden") or not item.get("selected")))
        ):
            continue
        sources[item["id"]] = item
    if not any(c.get("primary") for c in sources.values()):
        raise ValueError("无法确认主日历，不能认定该时段空闲")
    return sorted(sources.values(), key=lambda c: not c.get("primary"))


async def _pages(oauth: GoogleOAuthManager, url: str, **params):
    seen = set()
    while True:
        response = await oauth.request_google_api("GET", url, params=params)
        if response.status_code != 200:
            raise ValueError(f"Google 日历查询不完整（HTTP {response.status_code}），请重试")
        page = response.json()
        yield page
        token = page.get("nextPageToken")
        if not token:
            return
        if token in seen:
            raise ValueError("Google 日历分页未完成")
        seen.add(token)
        params = {**params, "pageToken": token}


def _event_time(value: dict, zone: str) -> datetime:
    raw = value.get("dateTime") or value["date"]
    stamp = datetime.fromisoformat(raw)
    if stamp.tzinfo is None:
        tz_name = str(value.get("timeZone") or zone or "Asia/Shanghai")
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = TZ_CN
        stamp = stamp.replace(tzinfo=tz)
    return stamp.astimezone(TZ_CN)


def _merge_events(batches, my_email: str, start: datetime, end: datetime) -> list[dict]:
    events = {}
    for index, batch in enumerate(batches):
        for ev, zone in batch:
            if ev.get("status") == "cancelled":
                continue
            begin, finish = _event_time(ev["start"], zone), _event_time(ev["end"], zone)
            if begin >= end or finish <= start:
                continue
            organizer = ((ev.get("organizer") or {}).get("email") or "").lower()
            external = bool(organizer and organizer != my_email.lower())
            declined = any(a.get("self") and a.get("responseStatus") == "declined"
                           for a in ev.get("attendees") or [])
            busy = not declined and ev.get("transparency") != "transparent"
            # The same invitation may be visible in several calendars. Distinguish recurring instances.
            key = (ev.get("iCalUID") or (index, ev["id"]), begin, finish)
            if key in events:
                events[key]["busy"] |= busy
                events[key]["external_organizer"] |= external
                continue
            desc = ev.get("description") or ""
            if "<" in desc:
                desc, _ = sanitize_html_to_text(desc, max_chars=800)
            events[key] = {
                "id": ev["id"], "summary": ev.get("summary") or "(无标题)",
                "start": begin.isoformat(), "end": finish.isoformat(),
                "all_day": "date" in ev["start"], "location": ev.get("location") or "",
                "description": desc[:400], "organizer": organizer, "external_organizer": external,
                "busy": busy, "primary": index == 0,
            }
    return sorted(events.values(), key=lambda item: (item["start"], item["end"]))


async def _google_window(oauth: GoogleOAuthManager, st: datetime, en: datetime, scope: str):
    status = await oauth.get_status()
    if scope == "primary":
        sources = [{"id": "primary", "primary": True}]
    else:
        if SCOPE_CAL_READ not in status.granted_scopes:
            raise PermissionError("多日历查询需要 calendar.readonly，请补授权或明确只查主日历")
        entries = []
        async for page in _pages(
            oauth, f"{GCAL_BASE}/users/me/calendarList", maxResults=250,
            fields="nextPageToken,items(id,primary,selected,hidden,deleted,accessRole,timeZone)",
        ):
            entries.extend(page.get("items") or [])
        sources = _calendar_sources(entries, scope)

    limit = asyncio.Semaphore(4)

    async def fetch(source):
        calendar_id = "primary" if source.get("primary") else quote(source["id"], safe="")
        url = f"{GCAL_BASE}/calendars/{calendar_id}/events"
        batch = []
        async with limit:
            async for page in _pages(
                oauth, url, timeMin=st.isoformat(), timeMax=en.isoformat(),
                singleEvents="true", orderBy="startTime", maxResults=250,
                fields="nextPageToken,timeZone,items(id,iCalUID,status,summary,location,description,"
                       "start,end,organizer(email),attendees(self,responseStatus),transparency)",
            ):
                zone = page.get("timeZone") or source.get("timeZone") or "Asia/Shanghai"
                batch.extend((ev, zone) for ev in page.get("items") or [])
        return batch

    batches = await asyncio.gather(*(fetch(source) for source in sources))
    events = _merge_events(batches, status.account_email, st, en)
    return events, len(sources)


def register_calendar_tools(
    registry: ToolRegistry,
    *,
    settings: Settings,
    db: DatabaseManager,
    google_oauth: GoogleOAuthManager,
) -> None:
    async def _gcal_backend(need_write: bool = False) -> str:
        """Resolve calendar backend without split-brain sandbox writes when real Google is connected."""
        st = await google_oauth.get_status()
        if st.connected:
            cap = "calendar_write" if need_write else "calendar_read"
            return "gcal" if st.capabilities.get(cap, False) else f"needs_auth:{cap}"
        return "sandbox" if settings.enable_local_mail_cal_sandbox else "unconnected"

    async def _use_real_gcal(need_write: bool = False) -> bool:
        return await _gcal_backend(need_write=need_write) == "gcal"

    async def _fetch_events_in_window(
        start_iso: str, end_iso: str, scope: str,
    ) -> tuple[str, list[dict[str, Any]], bool, int]:
        st_dt = _parse_iso_dt(start_iso)
        en_dt = _parse_iso_dt(end_iso)
        if scope not in _SCOPE["enum"]:
            raise ValueError("未知的日历范围")
        if en_dt <= st_dt:
            raise ValueError("结束时间必须晚于开始时间")
        has_external = False
        backend = await _gcal_backend(need_write=False)
        if backend == "gcal":
            events, count = await _google_window(google_oauth, st_dt, en_dt, scope)
            return "google_calendar_api", events, any(e["external_organizer"] for e in events), count

        if backend == "sandbox":
            ctx = get_tenant_context()
            async with db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                rows = (
                    await sess.execute(
                        select(LocalCalendarEventRecord).where(
                            LocalCalendarEventRecord.tenant_id == ctx.tenant_id,
                            LocalCalendarEventRecord.user_id == ctx.user_id,
                            LocalCalendarEventRecord.status != "cancelled",
                        )
                    )
                ).scalars().all()
            if scope == "primary":
                rows = [row for row in rows if row.calendar_id == "primary"]
            calendar_count = len({"primary", *(row.calendar_id for row in rows)})
            events = []
            for r in rows:
                ev_s = _parse_iso_dt(r.start_iso)
                ev_e = _parse_iso_dt(r.end_iso)
                if ev_s < en_dt and ev_e > st_dt:
                    is_ext = r.organizer_email.lower() not in ("me@local", "")
                    if is_ext:
                        has_external = True
                    events.append(
                        {
                            "id": r.id,
                            "summary": r.summary,
                            "start": ev_s.isoformat(),
                            "end": ev_e.isoformat(),
                            "all_day": r.all_day,
                            "location": r.location,
                            "description": r.description[:400],
                            "organizer": r.organizer_email,
                            "external_organizer": is_ext,
                        }
                    )
            events.sort(key=lambda x: x["start"])
            return "local_calendar", events, has_external, calendar_count

        raise PermissionError("尚未绑定 Google Calendar，且未启用本地日历。")

    async def calendar_list(args: dict[str, Any]) -> ToolOutcome:
        zone = ZoneInfo(args.get("timezone") or TZ_CN.key)
        now = datetime.now(zone)
        start_date = str(args.get("start_date") or now.date().isoformat()).strip()
        end_date = str(args.get("end_date") or (now.date() + timedelta(days=7)).isoformat()).strip()
        start_iso = local_wall(datetime.fromisoformat(start_date), zone).isoformat()
        # Only date-only end labels are inclusive. Step to the next local
        # midnight, preserving 23- and 25-hour days across DST transitions.
        ending = datetime.fromisoformat(end_date)
        if len(end_date) == 10:
            ending += timedelta(days=1)
        end_iso = local_wall(ending, zone).isoformat()
        scope = args.get("calendar_scope", "visible")
        source, events, has_ext, count = await _fetch_events_in_window(start_iso, end_iso, scope)
        events = _local_events(events, zone)
        details = {"card_type": "calendar_list", "source": source, "events": events,
                   "calendar_count": count, "calendar_scope": scope}
        provenance = "untrusted_calendar" if has_ext else "private_calendar"

        if not events:
            return ToolOutcome(
                content=f"日历查询（{start_date} ~ {end_date}，source={source}）：该时间段内暂无日程安排。",
                details=details,
                provenance=provenance,
            )

        lines = [f"日历日程列表（{start_date} ~ {end_date}，source={source}，共 {len(events)} 条）："]
        for i, ev in enumerate(events, 1):
            ext_mark = " [外部邀请]" if ev["external_organizer"] else ""
            loc = f" @ {ev['location']}" if ev["location"] else ""
            lines.append(
                f"{i}. {_window_label(ev['start'], ev['end'])} | {ev['summary']}{loc}{ext_mark}"
            )
        return ToolOutcome(
            content="\n".join(lines),
            details=details,
            provenance=provenance,
        )

    async def _detect_conflicts_impl(
        start_iso: str, end_iso: str, scope: str = "visible", zone: str = TZ_CN.key,
    ) -> dict[str, Any]:
        st_dt, en_dt = event_span({"start_time": start_iso, "end_time": end_iso, "timezone": zone})
        day_start = st_dt.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        end_midnight = en_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = (end_midnight + timedelta(days=int(en_dt != end_midnight))).isoformat()
        source, day_events, has_ext, count = await _fetch_events_in_window(day_start, day_end, scope)

        day_events = _local_events(day_events, st_dt.tzinfo)
        conflicts = []
        for ev in day_events:
            es = _parse_iso_dt(ev["start"])
            ee = _parse_iso_dt(ev["end"])
            if ev.get("busy", True) and es < en_dt and ee > st_dt:
                conflicts.append(ev)

        return {
            "source": source,
            "requested_start": st_dt.isoformat(),
            "requested_end": en_dt.isoformat(),
            "has_conflict": len(conflicts) > 0,
            "conflicts": conflicts,
            "day_events": day_events,
            "has_external": has_ext,
            "calendar_count": count,
            "calendar_scope": scope,
        }

    async def calendar_check_conflicts(args: dict[str, Any]) -> ToolOutcome:
        start_iso = str(args.get("start_time") or "").strip()
        end_iso = str(args.get("end_time") or "").strip()
        if not start_iso or not end_iso:
            return ToolOutcome(content="请提供 ISO 格式的 start_time 和 end_time（如 2026-12-16T09:30:00+08:00）。", ok=False)

        info = await _detect_conflicts_impl(
            start_iso, end_iso, args.get("calendar_scope", "visible"), args.get("timezone") or TZ_CN.key
        )
        if info["has_conflict"]:
            lines = [
                f"【冲突预警】目标时段 {_window_label(info['requested_start'], info['requested_end'])} 与以下 {len(info['conflicts'])} 条日程冲突："
            ]
            for c in info["conflicts"]:
                lines.append(f"- {_window_label(c['start'], c['end'])} {c['summary']} ({c['location']})")
        else:
            lines = [
                f"【无冲突】目标时段 {_window_label(info['requested_start'], info['requested_end'])} 空闲可安排。"
            ]
            if info["day_events"]:
                lines.append("当日其他日程：")
                for ev in info["day_events"]:
                    lines.append(f"- {_window_label(ev['start'], ev['end'])} {ev['summary']}")

        return ToolOutcome(
            content="\n".join(lines),
            details={"card_type": "calendar_conflict", **info},
            provenance="untrusted_calendar" if info["has_external"] else "private_calendar",
        )

    async def preview_calendar_create(args: dict[str, Any]) -> dict[str, Any]:
        start_iso = str(args.get("start_time") or "").strip()
        end_iso = str(args.get("end_time") or "").strip()
        attendees = args.get("attendees") or []
        conflict_info: dict[str, Any] = {}
        zone = args.get("timezone") or TZ_CN.key
        if start_iso and end_iso:
            try:
                conflict_info = await _detect_conflicts_impl(start_iso, end_iso, zone=zone)
            except PermissionError:
                try:
                    conflict_info = await _detect_conflicts_impl(start_iso, end_iso, "primary", zone)
                except (ValueError, PermissionError, ConnectionError, httpx.HTTPError, KeyError):
                    conflict_info = {"error": "未能完整核对日历，无法判断冲突"}
            except (ValueError, ConnectionError, httpx.HTTPError, KeyError):
                conflict_info = {"error": "未能完整核对日历，无法判断冲突"}
        return {
            "card_type": "calendar_create_approval",
            "summary": str(args.get("summary") or ""),
            "start_time": conflict_info.get("requested_start", start_iso),
            "end_time": conflict_info.get("requested_end", end_iso),
            "location": str(args.get("location") or ""),
            "description": str(args.get("description") or ""),
            "attendees": attendees,
            "send_updates": str(args.get("send_updates") or "none"),
            "has_conflict": conflict_info.get("has_conflict"),
            "conflict_error": conflict_info.get("error"),
            "conflicts": conflict_info.get("conflicts", []),
            "reversible": True,
        }

    async def calendar_create_event(args: dict[str, Any]) -> ToolOutcome:
        summary = str(args.get("summary") or "").strip()
        start_iso = str(args.get("start_time") or "").strip()
        end_iso = str(args.get("end_time") or "").strip()
        location = str(args.get("location") or "").strip()
        description = str(args.get("description") or "").strip()
        attendees = [str(a).strip() for a in (args.get("attendees") or []) if str(a).strip()]
        send_updates = str(args.get("send_updates") or "none")
        # Deterministic base32hex-safe event id (SHA256 hex uses only [0-9a-f], valid subset of [0-9a-v])
        action_id = str(args.get("_action_id") or uuid.uuid4().hex)
        event_id = f"aegis{action_id[:50]}".lower()

        if not summary or not start_iso or not end_iso:
            return ToolOutcome(content="创建日程需要提供 summary、start_time 和 end_time。", ok=False)

        try:
            st_dt, en_dt = event_span(args)
        except ValueError as exc:
            return ToolOutcome(content=str(exc), ok=False)

        backend = await _gcal_backend(need_write=True)
        if backend == "gcal":
            body: dict[str, Any] = {
                "id": event_id,
                "summary": summary,
                "location": location,
                "description": description,
                "start": {"dateTime": st_dt.isoformat(), "timeZone": st_dt.tzinfo.key},
                "end": {"dateTime": en_dt.isoformat(), "timeZone": st_dt.tzinfo.key},
            }
            if attendees:
                body["attendees"] = [{"email": em} for em in attendees]

            resp = await google_oauth.request_google_api(
                "POST",
                f"{GCAL_BASE}/calendars/primary/events",
                params={"sendUpdates": send_updates if send_updates in ("none", "all", "externalOnly") else "none"},
                json_body=body,
            )
            if resp.status_code == 409:
                # Server-side idempotency: Google Calendar 409 means this exact event_id was already created!
                return ToolOutcome(
                    content=f"日程已存在（Google Calendar 409 服务端幂等命中，event_id={event_id}）：{summary}",
                    details={
                        "card_type": "calendar_created",
                        "source": "google_calendar_api",
                        "event_id": event_id,
                        "deduped_409": True,
                        "summary": summary,
                        "start": st_dt.isoformat(),
                        "end": en_dt.isoformat(),
                    },
                    provenance="private_calendar",
                    undo_ref={"backend": "google_calendar_api", "event_id": event_id},
                )
            resp.raise_for_status()
            created = resp.json()
            source = "google_calendar_api"
            html_link = str(created.get("htmlLink") or "")
        elif backend == "sandbox":
            ctx = get_tenant_context()
            async with db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                existing = (
                    await sess.execute(
                        select(LocalCalendarEventRecord).where(
                            LocalCalendarEventRecord.id == event_id,
                            LocalCalendarEventRecord.tenant_id == ctx.tenant_id,
                            LocalCalendarEventRecord.user_id == ctx.user_id,
                        )
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    return ToolOutcome(
                        content=f"日程已存在（本地幂等命中，event_id={event_id}）：{existing.summary}",
                        details={
                            "card_type": "calendar_created",
                            "source": "local_calendar",
                            "event_id": event_id,
                            "deduped_409": True,
                            "summary": existing.summary,
                            "start": existing.start_iso,
                            "end": existing.end_iso,
                        },
                        provenance="private_calendar",
                        undo_ref={"backend": "local_calendar", "event_id": event_id},
                    )
                sess.add(
                    LocalCalendarEventRecord(
                        id=event_id,
                        tenant_id=ctx.tenant_id,
                        user_id=ctx.user_id,
                        calendar_id="primary",
                        summary=summary,
                        description=description,
                        location=location,
                        start_iso=st_dt.isoformat(),
                        end_iso=en_dt.isoformat(),
                        all_day=False,
                        organizer_email="me@local",
                        attendees_json=json.dumps(attendees),
                        status="confirmed",
                    )
                )
            source = "local_calendar"
            html_link = ""
        else:
            return ToolOutcome(content="尚未授权 Google Calendar 写入权限。", ok=False)

        end_fmt = en_dt.strftime('%H:%M') if st_dt.date() == en_dt.date() else en_dt.strftime('%Y-%m-%d %H:%M')
        return ToolOutcome(
            content=(
                f"日程已创建成功（source={source}, event_id={event_id}）：\n"
                f"主题：{summary}\n时间：{st_dt.strftime('%Y-%m-%d %H:%M')} ~ {end_fmt} (Asia/Shanghai)\n"
                f"地点：{location or '未填'}（支持在操作历史中一键撤销）"
            ),
            details={
                "card_type": "calendar_created",
                "source": source,
                "event_id": event_id,
                "summary": summary,
                "start": st_dt.isoformat(),
                "end": en_dt.isoformat(),
                "location": location,
                "html_link": html_link,
            },
            provenance="private_calendar",
            undo_ref={"backend": source, "event_id": event_id},
        )

    async def undo_calendar_create(undo_ref: dict[str, Any]) -> dict[str, Any]:
        backend = undo_ref.get("backend")
        event_id = str(undo_ref.get("event_id") or "")
        if backend == "google_calendar_api" and event_id:
            resp = await google_oauth.request_google_api(
                "DELETE", f"{GCAL_BASE}/calendars/primary/events/{event_id}"
            )
            return {"deleted": resp.status_code in (200, 204, 404, 410), "event_id": event_id}
        if event_id:
            ctx = get_tenant_context()
            async with db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                await sess.execute(
                    delete(LocalCalendarEventRecord).where(
                        LocalCalendarEventRecord.id == event_id,
                        LocalCalendarEventRecord.tenant_id == ctx.tenant_id,
                        LocalCalendarEventRecord.user_id == ctx.user_id,
                    )
                )
            return {"deleted": True, "event_id": event_id}
        return {"deleted": False}

    async def reconcile_calendar_create(action_id: str, args: dict[str, Any]) -> dict[str, Any]:
        """Crash-recovery outbox probe: check whether event_id was persisted externally before crash."""
        event_id = f"aegis{action_id[:50]}".lower()
        summary = str(args.get("summary") or "")
        if await _use_real_gcal(need_write=False):
            try:
                resp = await google_oauth.request_google_api(
                    "GET", f"{GCAL_BASE}/calendars/primary/events/{event_id}"
                )
                if resp.status_code == 200 and resp.json().get("status") != "cancelled":
                    ev = resp.json()
                    return {
                        "state": "CONFIRMED_EXECUTED",
                        "content": f"崩溃后对账确认：日程已在 Google Calendar 存在（event_id={event_id}）：{ev.get('summary') or summary}",
                        "details": {"card_type": "calendar_created", "source": "google_calendar_api", "event_id": event_id, "reconciled": True},
                        "undo_ref": {"backend": "google_calendar_api", "event_id": event_id},
                    }
                if resp.status_code in (404, 410):
                    return {"state": "CONFIRMED_ABSENT", "reason": "google_event_not_found"}
                return {"state": "UNKNOWN", "reason": f"http_{resp.status_code}"}
            except Exception as exc:
                return {"state": "UNKNOWN", "reason": str(exc)}
        if settings.enable_local_mail_cal_sandbox:
            ctx = get_tenant_context()
            async with db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                existing = (
                    await sess.execute(
                        select(LocalCalendarEventRecord).where(
                            LocalCalendarEventRecord.id == event_id,
                            LocalCalendarEventRecord.tenant_id == ctx.tenant_id,
                            LocalCalendarEventRecord.user_id == ctx.user_id,
                        )
                    )
                ).scalar_one_or_none()
            if existing is not None and existing.status != "cancelled":
                return {
                    "state": "CONFIRMED_EXECUTED",
                    "content": f"崩溃后对账确认：日程已落库存在（event_id={event_id}）：{existing.summary}",
                    "details": {"card_type": "calendar_created", "source": "local_calendar", "event_id": event_id, "reconciled": True},
                    "undo_ref": {"backend": "local_calendar", "event_id": event_id},
                }
            return {"state": "CONFIRMED_ABSENT", "reason": "local_event_not_found"}
        return {"state": "UNKNOWN", "reason": "no_calendar_backend"}

    registry.register(
        ToolSpec(
            name="calendar_list",
            description="查询指定日期范围内的日历日程（支持 Google Calendar 与本地内置日历，自动展开重复事件，默认按北京时间输出）。",
            parameters={
                "type": "object",
                "properties": {
                    "timezone": {"type": "string", "description": "IANA 时区，如 America/New_York"},
                    "calendar_scope": _SCOPE,
                    "start_date": {"type": "string", "description": "起始日期 YYYY-MM-DD（默认今天）"},
                    "end_date": {"type": "string", "description": "结束日期 YYYY-MM-DD（默认未来 7 天）"},
                },
            },
            risk_level="R0",
            provenance="private_calendar",
            category="calendar",
            required_google_capability="calendar_read",
            handler=calendar_list,
        )
    )

    registry.register(
        ToolSpec(
            name="calendar_check_conflicts",
            description="检测指定时间段是否与已有日程冲突，写入日程前建议先调用或由审批卡自动预检。答复时明确说有无冲突，列出核对的时区、时间段和重叠日程。",
            parameters={
                "type": "object",
                "properties": {
                    "timezone": {"type": "string", "description": "IANA 时区，如 America/New_York"},
                    "calendar_scope": _SCOPE,
                    "start_time": {"type": "string", "description": "开始时间 ISO8601，如 2026-12-16T09:30:00+08:00"},
                    "end_time": {"type": "string", "description": "结束时间 ISO8601，如 2026-12-16T11:50:00+08:00"},
                },
                "required": ["start_time", "end_time"],
            },
            risk_level="R0",
            provenance="private_calendar",
            category="calendar",
            required_google_capability="calendar_read",
            handler=calendar_check_conflicts,
        )
    )

    registry.register(
        ToolSpec(
            name="calendar_create_event",
            description="写入一条新日程（W2 风险操作：必须经过前端 HITL 审批卡片确认；审批前自动跑确定性冲突检测，写入带幂等 ID 且支持一键撤销）。",
            parameters={
                "type": "object",
                "properties": {
                    "timezone": {"type": "string", "description": "当地 IANA 时区，未提供时按请求时区解释"},
                    "summary": {"type": "string", "description": "日程标题"},
                    "start_time": {"type": "string", "description": "开始时间 ISO8601，如 2026-12-16T09:30:00+08:00"},
                    "end_time": {"type": "string", "description": "结束时间 ISO8601，如 2026-12-16T11:50:00+08:00"},
                    "location": {"type": "string", "description": "地点（可选）"},
                    "description": {"type": "string", "description": "备注说明（可选）"},
                    "attendees": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选，参会人邮箱列表",
                    },
                    "send_updates": {
                        "type": "string",
                        "enum": ["none", "externalOnly", "all"],
                        "description": "是否发邀请通知，默认 none",
                    },
                },
                "required": ["summary", "start_time", "end_time"],
            },
            risk_level="W2",
            provenance="private_calendar",
            category="calendar",
            reversible=True,
            required_google_capability="calendar_write",
            handler=calendar_create_event,
            preview_builder=preview_calendar_create,
            undo_handler=undo_calendar_create,
            reconcile_handler=reconcile_calendar_create,
        )
    )
