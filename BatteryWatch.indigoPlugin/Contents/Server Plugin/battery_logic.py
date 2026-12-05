#! /usr/bin/env python
# -*- coding: utf-8 -*-
# battery_logic.py
# Decision logic for the BatteryWatch plugin.
# Author: Durosity
#
# This module deliberately has NO dependency on `indigo`, so the rules can be
# unit-tested anywhere. plugin.py owns everything that touches Indigo.
#
# A "record" is BatteryWatch's memory of one watched device inside one Battery
# Monitor. No record means "nothing outstanding for this device".
#
#     {
#         "status":          "low" | "silent" | "resolving",
#         "raisedAt":        "2026-10-14 09:30:12",
#         "levelAtRaise":    12,        # int, or None if the device had no level
#         "reminderCreated": False,     # stays False until a reminder really exists
#         "reminderId":      "",        # "" when no reminder ID is known
#     }
#
# Lifecycle:
#
#     (no record) --level <= low threshold-----------> low     (create reminder)
#     (no record) --no response for N hours----------> silent  (create reminder)
#     low/silent  --level >= replaced threshold,------> resolving (complete reminder)
#                   and it stays there for the confirm period
#     resolving   --reminder completed---------------> (no record)
#
# While a record exists, no further reminders are raised for that device, so a
# level that bounces around (or a reminder you ignore) never creates duplicates.

from dataclasses import dataclass
from datetime import datetime, timedelta

LOW = "low"
SILENT = "silent"
RESOLVING = "resolving"

CREATE = "create"
COMPLETE = "complete"
RELEASE = "release"


@dataclass(frozen=True)
class Policy:
    low_threshold: int        # raise a reminder at or below this level (%)
    replaced_threshold: int   # battery counts as replaced at or above this level (%)
    silent_hours: int         # raise a reminder after this long with no response; 0 = off
    auto_complete: bool       # complete the reminder when the battery looks replaced
    confirm_hours: int = 0    # the replaced level must hold this long before we believe it


TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def _parse_time(text):
    try:
        return datetime.strptime(text, TIME_FORMAT)
    except (TypeError, ValueError):
        return None


def new_record(status, now, level):
    return {
        "status": status,
        "raisedAt": now.strftime(TIME_FORMAT),
        "levelAtRaise": level,
        "reminderCreated": False,
        "reminderId": "",
    }


def is_silent(last_heard, now, policy):
    """True if the device has not been heard from for longer than the policy allows."""
    if policy.silent_hours <= 0 or last_heard is None:
        return False
    return (now - last_heard) >= timedelta(hours=policy.silent_hours)


def evaluate(record, level, last_heard, now, policy, allow_silent=True):
    """Decide what to do about one watched device.

    record        existing record for this device, or None
    level         current battery level (int), or None if unknown
    last_heard    datetime we last heard from the device, or None
    allow_silent  False during the start-up grace period, so a restart of Indigo
                  doesn't make every device look like it has gone quiet

    Returns (new_record_or_None, actions) where actions is a list of
    (action, detail) tuples. The caller performs the actions, and may change the
    record afterwards (for example to store a reminder ID).
    """
    replaced = level is not None and level >= policy.replaced_threshold

    # Nothing outstanding: is there a reason to raise a reminder?
    if record is None:
        if level is not None and level <= policy.low_threshold:
            return new_record(LOW, now, level), [(CREATE, LOW)]
        if allow_silent and is_silent(last_heard, now, policy):
            return new_record(SILENT, now, level), [(CREATE, SILENT)]
        return None, []

    rec = dict(record)

    # Battery already judged replaced: keep trying until the reminder is completed.
    if rec["status"] == RESOLVING:
        return rec, [(COMPLETE, "")]

    # Something is outstanding. Has the battery been replaced? A reading that jumps up for a
    # moment is not enough (some devices flip between a low and a normal reading), so the
    # replaced level has to hold for the confirm period. Dropping back below it starts over.
    if not replaced:
        if level is not None:
            rec.pop("replacedSince", None)
    else:
        since = _parse_time(rec.get("replacedSince"))
        if since is None:
            since = now
            rec["replacedSince"] = now.strftime(TIME_FORMAT)
        if now - since < timedelta(hours=policy.confirm_hours):
            return rec, []
        if not rec.get("reminderCreated"):
            return None, [(RELEASE, "battery replaced before a reminder was created")]
        if not rec.get("reminderId"):
            return None, [(RELEASE, "no reminder ID is known, so the reminder was left for you to complete")]
        if not policy.auto_complete:
            return None, [(RELEASE, "auto-complete is off, so the reminder was left for you to complete")]
        rec["status"] = RESOLVING
        return rec, [(COMPLETE, "")]

    # Still outstanding. If the reminder hasn't actually been created yet, try again.
    if not rec.get("reminderCreated"):
        return rec, [(CREATE, rec["status"])]
    return rec, []


def format_age(delta):
    """'5 minutes', '3 hours', '9 days' - hours up to 48, then days."""
    seconds = max(0, int(delta.total_seconds()))
    if seconds < 3600:
        count, unit = max(1, seconds // 60), "minute"
    elif seconds < 48 * 3600:
        count, unit = seconds // 3600, "hour"
    else:
        count, unit = seconds // 86400, "day"
    return f"{count} {unit}{'' if count == 1 else 's'}"


def _level_text(level):
    return "unknown" if level is None else f"{level}%"


def describe_problem(status, level, last_heard, now, policy):
    """Short phrase for the Indigo log."""
    if status == SILENT:
        age = format_age(now - last_heard) if last_heard else "a long time"
        return f"no response for {age} (limit {format_age(timedelta(hours=policy.silent_hours))})"
    return f"battery low ({_level_text(level)}, threshold {policy.low_threshold}%)"


def _safe(text):
    # The Calendars & Reminders plugin treats %%v:123%% as a variable reference.
    return text.replace("%%", "%")


def build_reminder_text(status, device_name, device_id, level, policy, last_heard, now):
    """Return (title, notes) for the reminder."""
    title = f"Replace batteries: {device_name}"
    lines = []
    if status == SILENT:
        age = format_age(now - last_heard) if last_heard else "a long time"
        limit = format_age(timedelta(hours=policy.silent_hours))
        lines.append(f"No response from this device for {age} (limit: {limit}).")
        if last_heard:
            lines.append(f"Last heard from: {last_heard.strftime('%Y-%m-%d %H:%M')}.")
        lines.append(f"Last reported battery level: {_level_text(level)} - "
                     f"the battery indicator may be wrong.")
    else:
        lines.append(f"Battery level is {_level_text(level)} (reminder threshold: {policy.low_threshold}%).")
    lines.append(f"Device: {device_name} (Indigo ID {device_id})")
    lines.append(f"Raised by BatteryWatch on {now.strftime('%Y-%m-%d %H:%M')}.")
    if policy.auto_complete:
        lines.append(f"This reminder is completed automatically once the battery reads "
                     f"{policy.replaced_threshold}% or more.")
    return _safe(title), _safe("\n".join(lines))
