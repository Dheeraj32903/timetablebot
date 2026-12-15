import calendar
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Tuple
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import KeyboardButtonStyle

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = timezone(timedelta(hours=5, minutes=30))


MONTH_ABBR = [
    "", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
]


def create_calendar(
    year: Optional[int] = None,
    month: Optional[int] = None,
    prefix: str = "outcal",
    min_date: Optional[date] = None,
    max_days_ahead: int = 60,
) -> InlineKeyboardMarkup:
    """
    Generate a compact, mobile-friendly Telegram inline keyboard calendar in IST.
    Trims completely past weeks so active dates fill the grid cleanly without empty dot rows.
    """
    now = datetime.now(IST)
    today = now.date()
    if year is None:
        year = now.year
    if month is None:
        month = now.month

    if min_date is None:
        min_date = today
    max_date = min_date + timedelta(days=max_days_ahead) if max_days_ahead > 0 else None

    keyboard = []

    # Row 1: Compact navigation header [ ‹ ] [ Nov 2026 ] [ › ]
    prev_month = month - 1 if month > 1 else 12
    prev_year = year if month > 1 else year - 1

    next_month = month + 1 if month < 12 else 1
    next_year = year if month < 12 else year + 1

    can_prev = (year, month) > (min_date.year, min_date.month)
    can_next = max_date is None or (year, month) < (max_date.year, max_date.month)

    header_buttons = [
        InlineKeyboardButton(
            "‹" if can_prev else " ",
            callback_data=f"{prefix}:nav:{prev_year}:{prev_month}" if can_prev else f"{prefix}:ignore",
        ),
        InlineKeyboardButton(f"{MONTH_ABBR[month]} {year}", callback_data=f"{prefix}:ignore"),
        InlineKeyboardButton(
            "›" if can_next else " ",
            callback_data=f"{prefix}:nav:{next_year}:{next_month}" if can_next else f"{prefix}:ignore",
        ),
    ]
    keyboard.append(header_buttons)

    # Row 2: Days of week header
    week_days = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
    keyboard.append([InlineKeyboardButton(day, callback_data=f"{prefix}:ignore") for day in week_days])

    # Month calendar grid — keep only rows with at least one selectable date
    cal = calendar.monthcalendar(year, month)
    for week in cal:
        has_active = any(
            day != 0
            and date(year, month, day) >= min_date
            and (max_date is None or date(year, month, day) <= max_date)
            for day in week
        )
        if not has_active:
            continue

        row = []
        for day in week:
            if day == 0:
                row.append(InlineKeyboardButton(" ", callback_data=f"{prefix}:ignore"))
            else:
                cur_date = date(year, month, day)
                if cur_date < min_date or (max_date is not None and cur_date > max_date):
                    row.append(InlineKeyboardButton(" ", callback_data=f"{prefix}:ignore"))
                else:
                    btn_style = KeyboardButtonStyle.PRIMARY if cur_date == today else None
                    date_str = f"{year:04d}-{month:02d}-{day:02d}"
                    row.append(
                        InlineKeyboardButton(
                            str(day),
                            callback_data=f"{prefix}:sel:{date_str}",
                            style=btn_style,
                        )
                    )
        keyboard.append(row)

    # Close / Cancel button
    keyboard.append([InlineKeyboardButton("Cancel", callback_data=f"{prefix}:cancel", style=KeyboardButtonStyle.DANGER)])

    return InlineKeyboardMarkup(keyboard)


def parse_calendar_callback(callback_data: str) -> Tuple[str, Optional[str]]:
    """
    Parse a calendar callback data string.
    Returns (action, payload) where:
      - action in ('sel', 'nav', 'cancel', 'ignore')
      - payload is date string (for 'sel'), or 'YYYY:MM' (for 'nav'), or None
    """
    parts = callback_data.split(":")
    if len(parts) < 2:
        return "ignore", None

    action = parts[1]
    if action == "sel" and len(parts) >= 3:
        return "sel", parts[2]
    elif action == "nav" and len(parts) >= 4:
        return "nav", f"{parts[2]}:{parts[3]}"
    elif action == "cancel":
        return "cancel", None

    return "ignore", None
