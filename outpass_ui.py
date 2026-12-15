import asyncio
import html as html_lib
import logging
from datetime import datetime, date, timedelta
from typing import Optional
from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, KeyboardButtonStyle
from telegram.ext import ContextTypes

import config
import credentials
import erp.outpass as outpass_api
from calendar_ui import create_calendar, parse_calendar_callback
from erp.session import load_session
from security import ack_callback_background, edit_or_reply_text, send_typing_background, user_concurrency
from workload import workload_manager

logger = logging.getLogger(__name__)

STATE_WAITING_OUTPASS_REASON = "waiting_outpass_reason"

# In-memory store for testing outpass features when ERP account is not connected
_test_outpass_store: dict = {}


def is_authorized(update: Update) -> bool:
    user = update.effective_user
    if not user:
        return False
    if not config.AUTHORIZED_TELEGRAM_USER_IDS:
        return True
    return user.id in config.AUTHORIZED_TELEGRAM_USER_IDS


def _format_time_friendly(dt_str: str) -> str:
    """Convert '2026-07-11 16:00:31' or '16:00:00' to friendly AM/PM display."""
    if not dt_str:
        return "N/A"
    try:
        if " " in dt_str:
            d_part, t_part = dt_str.split(" ", 1)
            t_obj = datetime.strptime(t_part[:5], "%H:%M")
            return f"{d_part} {t_obj.strftime('%I:%M %p')}"
        elif ":" in dt_str:
            t_obj = datetime.strptime(dt_str[:5], "%H:%M")
            return t_obj.strftime("%I:%M %p")
    except Exception:
        pass
    return dt_str


def _friendly_date(date_str: str) -> str:
    """Convert '2026-09-12' to '12 September 2026' matching ERP format."""
    if not date_str:
        return ""
    try:
        d = datetime.strptime(date_str[:10], "%Y-%m-%d")
        return d.strftime("%d %B %Y")
    except Exception:
        return date_str


def _status_badge(status: str) -> str:
    st = str(status).strip().lower()
    if any(w in st for w in ["approv", "accept", "permit", "allow", "issued", "pass"]):
        return "🟢 <b>Approved</b>"
    if any(w in st for w in ["pend", "wait"]):
        return "⏳ <b>Pending Warden Approval</b>"
    if any(w in st for w in ["reject", "declin", "deni"]):
        return "🔴 <b>Rejected</b>"
    if any(w in st for w in ["cancel"]):
        return "⚪ <b>Cancelled</b>"
    return f"<b>{status}</b>"


def create_hour_picker(step_prefix: str, selected_date: str) -> InlineKeyboardMarkup:
    """
    Generate 24-hour picker matching ERP DateTimePicker (4 columns x 6 rows).
    step_prefix: 'home_out', 'home_in', 'loc_out', 'loc_in'
    """
    keyboard = []
    for row_start in range(0, 24, 4):
        row = []
        for h in range(row_start, row_start + 4):
            row.append(
                InlineKeyboardButton(
                    f"{h:02d}:00",
                    callback_data=f"outpass:hr:{step_prefix}:{h}"
                )
            )
        keyboard.append(row)
    keyboard.append([
        InlineKeyboardButton("‹ Back", callback_data=f"outpass:back_cal:{step_prefix}"),
        InlineKeyboardButton("Cancel", callback_data="outpass:cancel", style=KeyboardButtonStyle.DANGER),
    ])
    return InlineKeyboardMarkup(keyboard)


def create_minute_picker(step_prefix: str, hour: int, selected_date: str) -> InlineKeyboardMarkup:
    """
    Generate 5-minute picker matching ERP DateTimePicker (4 columns x 3 rows).
    5-minute increments: 00, 05, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55
    """
    keyboard = []
    minutes = [0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55]
    for row_start in range(0, 12, 4):
        row = []
        for m in minutes[row_start:row_start + 4]:
            label = f"{hour:02d}:{m:02d}"
            time_val = f"{hour:02d}:{m:02d}:00"
            row.append(
                InlineKeyboardButton(
                    label,
                    callback_data=f"outpass:min:{step_prefix}:{time_val}"
                )
            )
        keyboard.append(row)

    keyboard.append([
        InlineKeyboardButton("‹ Hours", callback_data=f"outpass:back_hr:{step_prefix}"),
        InlineKeyboardButton("Cancel", callback_data="outpass:cancel", style=KeyboardButtonStyle.DANGER),
    ])
    return InlineKeyboardMarkup(keyboard)


def _build_reason_keyboard() -> InlineKeyboardMarkup:
    """Build quick 1-tap reason chips alongside custom chat typing."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🏠 Home Visit", callback_data="outpass:reason:Home Visit"),
            InlineKeyboardButton("🏥 Medical", callback_data="outpass:reason:Medical"),
        ],
        [
            InlineKeyboardButton("🛍️ Shopping", callback_data="outpass:reason:Shopping"),
            InlineKeyboardButton("👤 Personal", callback_data="outpass:reason:Personal"),
        ],
        [
            InlineKeyboardButton("Cancel", callback_data="outpass:cancel", style=KeyboardButtonStyle.DANGER),
        ],
    ])


def _build_outpass_status_keyboard(uid: int, outpasses: list) -> InlineKeyboardMarkup:
    """Build styled status action buttons including Telegram CopyTextButton for pass ID."""
    buttons = [
        [
            InlineKeyboardButton("↻ Refresh", callback_data="outpass:refresh"),
            InlineKeyboardButton("+ Apply Pass", callback_data="outpass:start", style=KeyboardButtonStyle.PRIMARY),
        ]
    ]
    if outpasses and outpasses[0].get("id"):
        pass_id = str(outpasses[0]["id"])
        buttons.append([
            InlineKeyboardButton(f"📋 Copy #{pass_id}", copy_text=CopyTextButton(text=pass_id))
        ])
    if uid in _test_outpass_store:
        buttons.append([
            InlineKeyboardButton("Toggle Status", callback_data="outpass:toggle_test_status"),
            InlineKeyboardButton("Reset Demo", callback_data="outpass:clear_test_status", style=KeyboardButtonStyle.DANGER),
        ])
    return InlineKeyboardMarkup(buttons)


def format_outpass_history_message(outpasses: list) -> str:
    if not outpasses:
        return (
            "🏠 <b>Hostel Outpass</b>\n"
            "<blockquote>No active outpass requests.</blockquote>"
        )

    latest = outpasses[0]
    badge = _status_badge(latest.get("status", ""))
    out_t = _format_time_friendly(latest.get("out_time", ""))
    in_t = _format_time_friendly(latest.get("in_time", ""))
    pass_id = html_lib.escape(str(latest.get("id", "N/A")))
    outing_dt = _friendly_date(latest.get("outing_date", "N/A"))
    reason = html_lib.escape(str(latest.get("reason", "N/A")))
    warden = html_lib.escape(str(latest.get("warden_name", "N/A")))

    msg = [
        f"🏠 <b>Hostel Outpass</b>  ·  {badge}",
        "",
        f"<blockquote>🎫 <b>#{pass_id}</b>  ·  <code>{outing_dt}</code>",
        f"🛫 <code>{out_t}</code>  ➔  <code>{in_t}</code>",
        f"📝 <i>{reason}</i></blockquote>",
        f"👮 {warden}",
    ]

    if latest.get("approved_by") and latest.get("approved_by") != "N/A":
        msg.append(f"✓ <b>By:</b> <code>{html_lib.escape(str(latest.get('approved_by')))}</code>")

    return "\n".join(msg)


async def outpass_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """View current active hostel outpass status."""
    if not is_authorized(update):
        if update.effective_message:
            await update.effective_message.reply_text("⛔ You are not authorized to use this bot.")
        return

    user = update.effective_user
    uid = user.id if user else None
    if not uid:
        return

    async with user_concurrency.task_guard(uid) as acquired:
        if not acquired:
            await update.message.reply_text(
                "⏳ <b>Request in progress.</b>\nPlease wait a moment.",
                parse_mode="HTML",
            )
            return

        saved = credentials.load_user_credentials(uid)
        sess = load_session(user_id=uid)
        fetch_task = None
        if saved and sess and sess.get("cookies"):
            fetch_task = asyncio.create_task(
                workload_manager.submit_job(
                    workload_manager.outpass_queue,
                    uid,
                    "fetch_outpass_history",
                    "outpass",
                    outpass_api.fetch_outpass_history,
                    user_id=uid,
                )
            )

        status_msg = None
        if update.effective_chat:
            send_typing_background(context.bot, update.effective_chat.id, ChatAction.TYPING)
        try:
            status_msg = await update.message.reply_text("⚡ <i>Loading outpass...</i>", parse_mode="HTML")
        except Exception as send_exc:
            logger.warning("Failed sending outpass status placeholder: %s", send_exc)

        try:
            outpasses = []
            if fetch_task is not None:
                try:
                    outpasses = await fetch_task
                except Exception:
                    outpasses = []

            if not outpasses:
                outpasses = _test_outpass_store.get(uid, [])

            text = format_outpass_history_message(outpasses)
            keyboard = _build_outpass_status_keyboard(uid, outpasses)
            if status_msg:
                await edit_or_reply_text(status_msg, text, reply_markup=keyboard)
            else:
                await update.message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)
        except Exception as exc:
            logger.error("Outpass command error: %s", exc)
            err_text = (
                "❌ <b>Could not load outpass status.</b>\n"
                "Make sure you are logged in with /login or try again."
            )
            if status_msg:
                await edit_or_reply_text(status_msg, err_text)
            else:
                await update.message.reply_text(err_text, parse_mode="HTML")


async def start_outpass_wizard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Start the interactive outpass application wizard."""
    if not is_authorized(update):
        return

    user = update.effective_user
    uid = user.id if user else None
    if not uid:
        return

    context.user_data["outpass_flow"] = {}
    context.user_data.pop("login_state", None)

    saved = credentials.load_user_credentials(uid)
    sess = load_session(user_id=uid)
    is_live = bool(saved and sess and sess.get("cookies"))
    mode_tag = "" if is_live else "  <code>Demo</code>"

    text = (
        f"🏠 <b>Apply Outpass</b>{mode_tag}\n"
        "<blockquote>Select pass category below</blockquote>"
    )

    buttons = [
        [
            InlineKeyboardButton("Local · Hours", callback_data="outpass:type:hours", style=KeyboardButtonStyle.PRIMARY),
            InlineKeyboardButton("Home · Days", callback_data="outpass:type:days", style=KeyboardButtonStyle.PRIMARY),
        ],
        [
            InlineKeyboardButton("Cancel", callback_data="outpass:cancel", style=KeyboardButtonStyle.DANGER),
        ]
    ]

    if update.callback_query:
        await edit_or_reply_text(update.callback_query.message, text, reply_markup=InlineKeyboardMarkup(buttons))
    elif update.message:
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons))


# Backward compatibility alias
apply_outpass_command = start_outpass_wizard


async def handle_outpass_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Central router for outpass wizard interactions and calendar date picking."""
    query = update.callback_query
    if not is_authorized(update):
        ack_callback_background(query)
        return

    data = query.data
    user = update.effective_user
    uid = user.id if user else None
    if not uid:
        ack_callback_background(query)
        return

    # Defer callback ack on branches that may display a custom toast/alert popup
    custom_ack = (
        data in ("outpass:refresh", "outpass:confirm_local", "outpass:confirm_home")
        or data.startswith("outpass:min:home_in:")
        or data.startswith("outpass:min:loc_in:")
    )
    if not custom_ack:
        ack_callback_background(query)

    # --- Cancel action ---
    if data in ("outpass:cancel", "outcal_local:cancel", "outcal_home_out:cancel", "outcal_home_in:cancel"):
        context.user_data.pop("outpass_flow", None)
        context.user_data.pop("login_state", None)
        await edit_or_reply_text(query.message, "❌ <b>Cancelled</b>")
        return

    # --- Start wizard ---
    if data == "outpass:start":
        await start_outpass_wizard(update, context)
        return

    # --- Refresh History ---
    if data == "outpass:refresh":
        async with user_concurrency.task_guard(uid) as acquired:
            if not acquired:
                ack_callback_background(query, "⏳ Outpass refresh already in progress...", show_alert=False)
                return

            ack_callback_background(query)
            if update.effective_chat:
                send_typing_background(context.bot, update.effective_chat.id, ChatAction.TYPING)
            saved = credentials.load_user_credentials(uid)
            sess = load_session(user_id=uid)
            fetch_task = None
            if saved and sess and sess.get("cookies"):
                fetch_task = asyncio.create_task(
                    workload_manager.submit_job(
                        workload_manager.outpass_queue,
                        uid,
                        "fetch_outpass_history",
                        "outpass",
                        outpass_api.fetch_outpass_history,
                        user_id=uid,
                    )
                )

            await edit_or_reply_text(query.message, "🔄 <i>Refreshing outpass...</i>")
            try:
                outpasses = []
                if fetch_task is not None:
                    try:
                        outpasses = await fetch_task
                    except Exception:
                        outpasses = []

                if not outpasses:
                    outpasses = _test_outpass_store.get(uid, [])

                text = format_outpass_history_message(outpasses)
                keyboard = _build_outpass_status_keyboard(uid, outpasses)
                await edit_or_reply_text(query.message, text, reply_markup=keyboard)
            except Exception as exc:
                logger.error("Outpass refresh error: %s", exc)
                await edit_or_reply_text(query.message, "❌ <i>Could not refresh outpass status.</i>")
            return

    # --- Toggle Test Outpass Status ---
    if data == "outpass:toggle_test_status":
        records = _test_outpass_store.get(uid, [])
        if records:
            cur = records[0].get("status", "Pending")
            if cur == "Approved":
                records[0]["status"] = "Pending"
                records[0]["approved_by"] = "Pending Approval"
            else:
                records[0]["status"] = "Approved"
                records[0]["approved_by"] = "Dr. K. Srinivas (Chief Warden)"
        text = format_outpass_history_message(records)
        await edit_or_reply_text(query.message, text, reply_markup=_build_outpass_status_keyboard(uid, records))
        return

    # --- Clear / Reset Test Outpass ---
    if data == "outpass:clear_test_status":
        _test_outpass_store.pop(uid, None)
        text = format_outpass_history_message([])
        await edit_or_reply_text(
            query.message,
            f"🗑️ <b>Demo pass cleared</b>\n\n{text}",
            reply_markup=_build_outpass_status_keyboard(uid, []),
        )
        return

    # Ensure flow state exists
    flow = context.user_data.setdefault("outpass_flow", {})

    # ==========================================
    # 1. TYPE SELECTION
    # ==========================================
    if data == "outpass:type:hours":
        flow.clear()
        flow["type"] = "hours"
        flow["meals"] = {"breakfast": "NO", "lunch": "NO", "snack": "NO", "dinner": "NO"}
        now = datetime.now()
        cal_kb = create_calendar(now.year, now.month, prefix="outcal_local", min_date=now.date())
        await edit_or_reply_text(
            query.message,
            "⏱️ <b>Local Outpass</b>  ·  <code>1/5</code>\n<blockquote>📅 Select your outing date</blockquote>",
            reply_markup=cal_kb,
        )
        return

    if data == "outpass:type:days":
        flow.clear()
        flow["type"] = "days"
        now = datetime.now()
        cal_kb = create_calendar(now.year, now.month, prefix="outcal_home_out", min_date=now.date())
        await edit_or_reply_text(
            query.message,
            "🏡 <b>Home Outpass</b>  ·  <code>1/5</code>\n<blockquote>🛫 Select departure date</blockquote>",
            reply_markup=cal_kb,
        )
        return

    # ==========================================
    # 2. LOCAL OUTING CALENDAR & HOURS
    # ==========================================
    if data.startswith("outcal_local:"):
        action, payload = parse_calendar_callback(data)
        if action == "ignore":
            return
        if action == "nav":
            y, m = map(int, payload.split(":"))
            new_kb = create_calendar(y, m, prefix="outcal_local", min_date=datetime.now().date())
            await query.edit_message_reply_markup(reply_markup=new_kb)
            return
        if action == "sel":
            flow["date"] = payload  # YYYY-MM-DD
            await edit_or_reply_text(
                query.message,
                f"⏱️ <b>Local Outpass</b>  ·  <code>2/5</code>\n"
                f"<blockquote>📅 <b>{_friendly_date(payload)}</b>\n"
                f"🛫 Departure hour</blockquote>",
                reply_markup=create_hour_picker("loc_out", payload),
            )
            return

    # ==========================================
    # 3. HOME OUTING CALENDARS
    # ==========================================
    if data.startswith("outcal_home_out:"):
        action, payload = parse_calendar_callback(data)
        if action == "ignore":
            return
        if action == "nav":
            y, m = map(int, payload.split(":"))
            new_kb = create_calendar(y, m, prefix="outcal_home_out", min_date=datetime.now().date())
            await query.edit_message_reply_markup(reply_markup=new_kb)
            return
        if action == "sel":
            flow["out_date"] = payload  # YYYY-MM-DD
            await edit_or_reply_text(
                query.message,
                f"🏡 <b>Home Outpass</b>  ·  <code>2/5</code>\n"
                f"<blockquote>🛫 <b>{_friendly_date(payload)}</b>\n"
                f"⏰ Departure hour</blockquote>",
                reply_markup=create_hour_picker("home_out", payload),
            )
            return

    if data.startswith("outcal_home_in:"):
        action, payload = parse_calendar_callback(data)
        if action == "ignore":
            return
        if action == "nav":
            y, m = map(int, payload.split(":"))
            out_d = datetime.strptime(flow.get("out_date", str(date.today())), "%Y-%m-%d").date()
            new_kb = create_calendar(y, m, prefix="outcal_home_in", min_date=out_d)
            await query.edit_message_reply_markup(reply_markup=new_kb)
            return
        if action == "sel":
            flow["in_date"] = payload  # YYYY-MM-DD
            await edit_or_reply_text(
                query.message,
                f"🏡 <b>Home Outpass</b>  ·  <code>4/5</code>\n"
                f"<blockquote>🛫 <code>{_friendly_date(flow.get('out_date', ''))} {_format_time_friendly(flow.get('out_time', ''))}</code>\n"
                f"🛬 <b>{_friendly_date(payload)}</b> · Return hour</blockquote>",
                reply_markup=create_hour_picker("home_in", payload),
            )
            return

    # ==========================================
    # 4. HOUR & MINUTE PICKERS (ERP STYLE)
    # ==========================================
    if data.startswith("outpass:back_cal:"):
        step = data.split(":")[2]
        now = datetime.now()
        if step == "loc_out":
            cal_kb = create_calendar(now.year, now.month, prefix="outcal_local", min_date=now.date())
            await edit_or_reply_text(
                query.message,
                "⏱️ <b>Local Outpass</b>  ·  <code>1/5</code>\n<blockquote>📅 Select your outing date</blockquote>",
                reply_markup=cal_kb,
            )
        elif step == "loc_in":
            d_str = flow.get("date", str(now.date()))
            await edit_or_reply_text(
                query.message,
                f"⏱️ <b>Local Outpass</b>  ·  <code>2/5</code>\n<blockquote>📅 <b>{_friendly_date(d_str)}</b>\n🛫 Departure hour</blockquote>",
                reply_markup=create_hour_picker("loc_out", d_str),
            )
        elif step == "home_out":
            cal_kb = create_calendar(now.year, now.month, prefix="outcal_home_out", min_date=now.date())
            await edit_or_reply_text(
                query.message,
                "🏡 <b>Home Outpass</b>  ·  <code>1/5</code>\n<blockquote>🛫 Select departure date</blockquote>",
                reply_markup=cal_kb,
            )
        elif step == "home_in":
            out_d = datetime.strptime(flow.get("out_date", str(now.date())), "%Y-%m-%d").date()
            in_cal_kb = create_calendar(out_d.year, out_d.month, prefix="outcal_home_in", min_date=out_d)
            await edit_or_reply_text(
                query.message,
                f"🏡 <b>Home Outpass</b>  ·  <code>3/5</code>\n<blockquote>🛫 <code>{_friendly_date(flow.get('out_date', ''))} {_format_time_friendly(flow.get('out_time', ''))}</code>\n📅 Return date</blockquote>",
                reply_markup=in_cal_kb,
            )
        return

    if data.startswith("outpass:hr:"):
        parts = data.split(":")
        step = parts[2]
        hour = int(parts[3])
        flow[f"{step}_hour"] = hour
        date_str = flow.get("out_date" if "out" in step else "in_date") or flow.get("date", str(date.today()))
        kind = "Out Time" if "out" in step else "Return Time"
        await edit_or_reply_text(
            query.message,
            f"⏱️ <b>{kind}</b>\n"
            f"<blockquote>📅 <b>{_friendly_date(date_str)}</b>\n"
            f"🕐 <code>{hour:02d}:__</code> · Select minutes</blockquote>",
            reply_markup=create_minute_picker(step, hour, date_str),
        )
        return

    if data.startswith("outpass:back_hr:"):
        step = data.split(":")[2]
        date_str = flow.get("out_date" if "out" in step else "in_date") or flow.get("date", str(date.today()))
        kind = "Out Time" if "out" in step else "Return Time"
        await edit_or_reply_text(
            query.message,
            f"⏱️ <b>{kind}</b>\n"
            f"<blockquote>📅 <b>{_friendly_date(date_str)}</b>\n"
            f"🕐 Select hour</blockquote>",
            reply_markup=create_hour_picker(step, date_str),
        )
        return

    if data.startswith("outpass:min:"):
        parts = data.split(":")
        step = parts[2]
        time_str = f"{parts[3]}:{parts[4]}:{parts[5]}"  # HH:MM:SS

        if step == "home_out":
            flow["out_time"] = time_str
            out_d = datetime.strptime(flow["out_date"], "%Y-%m-%d").date()
            in_cal_kb = create_calendar(out_d.year, out_d.month, prefix="outcal_home_in", min_date=out_d)
            await edit_or_reply_text(
                query.message,
                f"🏡 <b>Home Outpass</b>  ·  <code>3/5</code>\n"
                f"<blockquote>🛫 <code>{_friendly_date(flow['out_date'])} {_format_time_friendly(time_str)}</code>\n"
                f"📅 Return date</blockquote>",
                reply_markup=in_cal_kb,
            )
            return

        if step == "home_in":
            out_date = flow.get("out_date", "")
            in_date = flow.get("in_date", "")
            out_time = flow.get("out_time", "00:00:00")
            if in_date == out_date and time_str <= out_time:
                ack_callback_background(query, "⚠️ Return time must be after departure time on the same day!", show_alert=True)
                await edit_or_reply_text(
                    query.message,
                    f"⚠️ <b>Invalid Return Time</b>\n"
                    f"<blockquote>Must be after <code>{_format_time_friendly(out_time)}</code> on {_friendly_date(in_date)}</blockquote>",
                    reply_markup=create_hour_picker("home_in", in_date),
                )
                return

            ack_callback_background(query)
            flow["in_time"] = time_str
            context.user_data["login_state"] = STATE_WAITING_OUTPASS_REASON
            await edit_or_reply_text(
                query.message,
                f"🏡 <b>Home Outpass</b>  ·  <code>5/5</code>\n"
                f"<blockquote>🛫 <code>{_friendly_date(flow['out_date'])} {_format_time_friendly(flow['out_time'])}</code>\n"
                f"🛬 <code>{_friendly_date(flow['in_date'])} {_format_time_friendly(time_str)}</code></blockquote>\n"
                f"✍️ <b>Reason</b>  <i>(tap a preset or type in chat)</i>",
                reply_markup=_build_reason_keyboard(),
            )
            return

        if step == "loc_out":
            flow["out_time"] = time_str
            await edit_or_reply_text(
                query.message,
                f"⏱️ <b>Local Outpass</b>  ·  <code>3/5</code>\n"
                f"<blockquote>📅 <b>{_friendly_date(flow.get('date', ''))}</b>\n"
                f"🛫 <code>{_format_time_friendly(time_str)}</code>  ➔  Return hour</blockquote>",
                reply_markup=create_hour_picker("loc_in", flow.get("date", "")),
            )
            return

        if step == "loc_in":
            out_time = flow.get("out_time", "00:00:00")
            if time_str <= out_time:
                date_str = flow.get("date", "")
                ack_callback_background(query, "⚠️ Return time must be after departure time!", show_alert=True)
                await edit_or_reply_text(
                    query.message,
                    f"⚠️ <b>Invalid Return Time</b>\n"
                    f"<blockquote>Must be after <code>{_format_time_friendly(out_time)}</code></blockquote>",
                    reply_markup=create_hour_picker("loc_in", date_str),
                )
                return

            ack_callback_background(query)
            flow["in_time"] = time_str
            await _show_meals_keyboard(query, flow)
            return

    if data.startswith("outpass:toggle_meal:"):
        meal_name = data.split(":", 2)[2]
        meals = flow.setdefault("meals", {"breakfast": "NO", "lunch": "NO", "snack": "NO", "dinner": "NO"})
        meals[meal_name] = "YES" if meals.get(meal_name, "NO") == "NO" else "NO"
        await _show_meals_keyboard(query, flow, is_edit_markup_only=True)
        return

    if data == "outpass:meals_done":
        context.user_data["login_state"] = STATE_WAITING_OUTPASS_REASON
        await edit_or_reply_text(
            query.message,
            f"⏱️ <b>Local Outpass</b>  ·  <code>5/5</code>\n"
            f"<blockquote>📅 <b>{_friendly_date(flow.get('date', ''))}</b>\n"
            f"🕒 <code>{_format_time_friendly(flow.get('out_time'))}</code>  ➔  <code>{_format_time_friendly(flow.get('in_time'))}</code></blockquote>\n"
            f"✍️ <b>Reason</b>  <i>(tap a preset or type in chat)</i>",
            reply_markup=_build_reason_keyboard(),
        )
        return

    # ==========================================
    # 5. REASON & CONFIRMATION REVIEW
    # ==========================================
    if data.startswith("outpass:reason:"):
        reason_text = data.split(":", 2)[2]
        flow["reason"] = reason_text
        context.user_data.pop("login_state", None)
        await _show_confirmation_review(query.message, flow)
        return

    # ==========================================
    # 6. SUBMIT TO ERP / SAVE
    # ==========================================
    if data == "outpass:confirm_local":
        if not flow:
            ack_callback_background(query)
            await edit_or_reply_text(query.message, "❌ <b>Session expired.</b> Please apply again via /outpass.")
            return

        async with user_concurrency.task_guard(uid) as acquired:
            if not acquired:
                ack_callback_background(query, "⏳ Outpass submission in progress. Please wait...", show_alert=True)
                return

            ack_callback_background(query)

            # Pop flow immediately to prevent any race conditions or double submissions
            context.user_data.pop("outpass_flow", None)
            await edit_or_reply_text(query.message, "⏳ <b>Submitting Local Outpass to Warden...</b>")

            date_str = flow.get("date")
            out_time = flow.get("out_time")
            in_time = flow.get("in_time")
            reason = flow.get("reason", "Local Outing")
            meals = flow.get("meals", {})

            saved = credentials.load_user_credentials(uid)
            sess = load_session(user_id=uid)
            try:
                if saved and sess and sess.get("cookies"):
                    success, msg = await workload_manager.submit_job(
                        workload_manager.outpass_queue,
                        uid,
                        "submit_local_outpass",
                        "outpass",
                        outpass_api.submit_local_outpass,
                        date=date_str,
                        out_time=out_time,
                        in_time=in_time,
                        reason=reason,
                        meals=meals,
                        user_id=uid,
                    )
                else:
                    import random
                    test_id = str(random.randint(40000, 49999))
                    _test_outpass_store[uid] = [{
                        "id": test_id,
                        "student_id": str(uid),
                        "outing_date": date_str,
                        "out_time": f"{date_str} {out_time}",
                        "in_time": f"{date_str} {in_time}",
                        "reason": reason,
                        "warden_name": "Dr. K. Srinivas (Chief Warden)",
                        "status": "Approved",
                        "approved_by": "Dr. K. Srinivas (Chief Warden)",
                    }]
                    success, msg = True, "Simulated in Test Mode"
            except Exception as exc:
                logger.error("Error submitting local outpass: %s", exc)
                success, msg = False, f"Server error: {str(exc)}"

            if success:
                outpasses = []
                if saved and sess and sess.get("cookies"):
                    try:
                        outpasses = await workload_manager.submit_job(
                            workload_manager.outpass_queue,
                            uid,
                            "fetch_outpass_history",
                            "outpass",
                            outpass_api.fetch_outpass_history,
                            user_id=uid,
                        )
                    except Exception:
                        outpasses = []
                if not outpasses:
                    outpasses = _test_outpass_store.get(uid, [])

                status_card = format_outpass_history_message(outpasses)
                await edit_or_reply_text(
                    query.message,
                    f"✅ <b>Outpass Applied</b>\n\n{status_card}",
                    reply_markup=_build_outpass_status_keyboard(uid, outpasses),
                )
            else:
                await edit_or_reply_text(query.message, f"❌ <b>Outpass Failed:</b>\n{html_lib.escape(msg)}")
            return

    if data == "outpass:confirm_home":
        if not flow:
            ack_callback_background(query)
            await edit_or_reply_text(query.message, "❌ <b>Session expired.</b> Please apply again via /outpass.")
            return

        async with user_concurrency.task_guard(uid) as acquired:
            if not acquired:
                ack_callback_background(query, "⏳ Outpass submission in progress. Please wait...", show_alert=True)
                return

            ack_callback_background(query)

            # Pop flow immediately to prevent any race conditions or double submissions
            context.user_data.pop("outpass_flow", None)
            await edit_or_reply_text(query.message, "⏳ <b>Submitting Home Outpass...</b>")

            out_dt = f"{flow.get('out_date')} {flow.get('out_time')}"
            in_dt = f"{flow.get('in_date')} {flow.get('in_time')}"
            reason = flow.get("reason", "Home Outing")

            saved = credentials.load_user_credentials(uid)
            sess = load_session(user_id=uid)
            try:
                if saved and sess and sess.get("cookies"):
                    success, msg = await workload_manager.submit_job(
                        workload_manager.outpass_queue,
                        uid,
                        "submit_home_outpass",
                        "outpass",
                        outpass_api.submit_home_outpass,
                        out_datetime=out_dt,
                        in_datetime=in_dt,
                        reason=reason,
                        user_id=uid,
                    )
                else:
                    import random
                    test_id = str(random.randint(50000, 59999))
                    _test_outpass_store[uid] = [{
                        "id": test_id,
                        "student_id": str(uid),
                        "outing_date": flow.get('out_date'),
                        "out_time": out_dt,
                        "in_time": in_dt,
                        "reason": reason,
                        "warden_name": "Dr. K. Srinivas (Chief Warden)",
                        "status": "Approved",
                        "approved_by": "Dr. K. Srinivas (Chief Warden)",
                    }]
                    success, msg = True, "Simulated in Test Mode"
            except Exception as exc:
                logger.error("Error submitting home outpass: %s", exc)
                success, msg = False, f"Server error: {str(exc)}"

            if success:
                outpasses = []
                if saved and sess and sess.get("cookies"):
                    try:
                        outpasses = await workload_manager.submit_job(
                            workload_manager.outpass_queue,
                            uid,
                            "fetch_outpass_history",
                            "outpass",
                            outpass_api.fetch_outpass_history,
                            user_id=uid,
                        )
                    except Exception:
                        outpasses = []
                if not outpasses:
                    outpasses = _test_outpass_store.get(uid, [])

                status_card = format_outpass_history_message(outpasses)
                await edit_or_reply_text(
                    query.message,
                    f"✅ <b>Outpass Applied</b>\n\n{status_card}",
                    reply_markup=_build_outpass_status_keyboard(uid, outpasses),
                )
            else:
                await edit_or_reply_text(query.message, f"❌ <b>Outpass Failed:</b>\n{html_lib.escape(msg)}")
            return


async def _show_meals_keyboard(query, flow: dict, is_edit_markup_only: bool = False) -> None:
    meals = flow.setdefault("meals", {"breakfast": "NO", "lunch": "NO", "snack": "NO", "dinner": "NO"})

    def _meal_btn(label: str, key: str) -> InlineKeyboardButton:
        is_yes = meals.get(key, "NO") == "YES"
        return InlineKeyboardButton(
            f"✓ {label}" if is_yes else label,
            callback_data=f"outpass:toggle_meal:{key}",
            style=KeyboardButtonStyle.SUCCESS if is_yes else None,
        )

    buttons = [
        [_meal_btn("Breakfast", "breakfast"), _meal_btn("Lunch", "lunch")],
        [_meal_btn("Snack", "snack"), _meal_btn("Dinner", "dinner")],
        [
            InlineKeyboardButton("Next ›", callback_data="outpass:meals_done", style=KeyboardButtonStyle.PRIMARY),
            InlineKeyboardButton("Cancel", callback_data="outpass:cancel", style=KeyboardButtonStyle.DANGER),
        ],
    ]

    kb = InlineKeyboardMarkup(buttons)
    if is_edit_markup_only:
        await query.edit_message_reply_markup(reply_markup=kb)
    else:
        text = (
            f"⏱️ <b>Local Outpass</b>  ·  <code>4/5</code>\n"
            f"<blockquote>📅 <b>{_friendly_date(flow.get('date', ''))}</b>\n"
            f"🕒 <code>{_format_time_friendly(flow.get('out_time'))}</code>  ➔  <code>{_format_time_friendly(flow.get('in_time'))}</code></blockquote>\n"
            f"🍽️ <b>Mess Meals</b>"
        )
        await edit_or_reply_text(query.message, text, reply_markup=kb)


async def _show_confirmation_review(message, flow: dict) -> None:
    op_type = flow.get("type", "days")
    reason_escaped = html_lib.escape(str(flow.get("reason", "Outing")))
    if op_type == "hours":
        meals = flow.get("meals", {})
        active_meals = [k.capitalize() for k in ("breakfast", "lunch", "snack", "dinner") if meals.get(k) == "YES"]
        meals_summary = ", ".join(active_meals) if active_meals else "None"
        text = (
            "🏠 <b>Confirm Local Outpass</b>\n"
            f"<blockquote>📅 <b>{_friendly_date(flow.get('date', ''))}</b>\n"
            f"🕒 <code>{_format_time_friendly(flow.get('out_time'))}</code>  ➔  <code>{_format_time_friendly(flow.get('in_time'))}</code>\n"
            f"📝 <i>{reason_escaped}</i>\n"
            f"🍽️ <b>Mess:</b> {meals_summary}</blockquote>"
        )
        buttons = [
            [
                InlineKeyboardButton("✓ Submit Outpass", callback_data="outpass:confirm_local", style=KeyboardButtonStyle.SUCCESS),
                InlineKeyboardButton("Cancel", callback_data="outpass:cancel", style=KeyboardButtonStyle.DANGER),
            ],
        ]
    else:
        text = (
            "🏠 <b>Confirm Home Outpass</b>\n"
            f"<blockquote>🛫 <code>{_friendly_date(flow.get('out_date', ''))} {_format_time_friendly(flow.get('out_time'))}</code>\n"
            f"🛬 <code>{_friendly_date(flow.get('in_date', ''))} {_format_time_friendly(flow.get('in_time'))}</code>\n"
            f"📝 <i>{reason_escaped}</i></blockquote>"
        )
        buttons = [
            [
                InlineKeyboardButton("✓ Submit Outpass", callback_data="outpass:confirm_home", style=KeyboardButtonStyle.SUCCESS),
                InlineKeyboardButton("Cancel", callback_data="outpass:cancel", style=KeyboardButtonStyle.DANGER),
            ],
        ]

    await edit_or_reply_text(message, text, reply_markup=InlineKeyboardMarkup(buttons))


async def handle_outpass_text_reason(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """If user is typing a custom outpass reason, process it and return True."""
    if context.user_data.get("login_state") != STATE_WAITING_OUTPASS_REASON:
        return False

    text = update.message.text.strip()
    if len(text) > 150:
        text = text[:150]
    flow = context.user_data.setdefault("outpass_flow", {})
    flow["reason"] = text
    context.user_data.pop("login_state", None)

    msg = await update.message.reply_text("⏳ <i>Preparing review...</i>", parse_mode="HTML")
    await _show_confirmation_review(msg, flow)
    return True
