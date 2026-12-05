#! /usr/bin/env python
# -*- coding: utf-8 -*-
# plugin.py
# BatteryWatch Plugin for Indigo
# Author: Durosity
#
# Watches battery-powered devices and, through the Calendars & Reminders plugin,
# adds a reminder to replace the batteries when a battery is low or a device stops
# responding. The reminder is completed automatically once the battery reads as
# replaced. The decisions live in battery_logic.py; this file talks to Indigo.

import json
import os
import queue
import time
import traceback
from datetime import datetime

import indigo

import battery_logic as bl

CALENDAR_PLUGIN_ID = "com.durosity.indigo.calendar"
SWEEP_INTERVAL_SECONDS = 300      # full re-check; silence is time based, so it needs a clock
SILENCE_GRACE_SECONDS = 3600      # don't judge "not responding" for the first hour after start
WARN_INTERVAL_SECONDS = 3600      # repeat the same warning at most once an hour


class Plugin(indigo.PluginBase):

    def __init__(self, pluginId, pluginDisplayName, pluginVersion, pluginPrefs):
        super(Plugin, self).__init__(pluginId, pluginDisplayName, pluginVersion, pluginPrefs)
        self.debug = self._truthy(pluginPrefs.get("debugLogging", False))

        # "<monitorId>:<watchedDeviceId>" -> record (see battery_logic.py).
        # Only touched from the concurrent thread once it is running.
        self.records = {}
        # watched device id -> set of monitor device ids. Replaced wholesale, never edited in place.
        self.watch_map = {}
        # watched device id -> datetime of the last update we saw for it
        self.last_seen = {}

        self.eval_queue = queue.Queue()
        self._warned = {}
        self._next_sweep = 0
        self._report_requested = False
        self._silence_grace_until = 0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def startup(self):
        self._silence_grace_until = time.time() + SILENCE_GRACE_SECONDS
        self._load_records()
        # Needed so deviceUpdated() is called for devices that belong to other plugins.
        indigo.devices.subscribeToChanges()
        self._next_sweep = time.time() + 15

    def shutdown(self):
        self._save_records()

    def runConcurrentThread(self):
        try:
            while True:
                self._drain_queue()
                if time.time() >= self._next_sweep:
                    self._next_sweep = time.time() + SWEEP_INTERVAL_SECONDS
                    self._sweep()
                    if self._report_requested:
                        self._report_requested = False
                        self._log_report()
                self.sleep(1)
        except self.StopThread:
            self._save_records()

    def closedPrefsConfigUi(self, valuesDict, userCancelled):
        if not userCancelled:
            self.debug = self._truthy(valuesDict.get("debugLogging", False))
            self.log_debug(f"Debug logging {'on' if self.debug else 'off'}")

    def log_debug(self, message):
        if self.debug:
            self.logger.info(f"[DEBUG] {message}")

    # ------------------------------------------------------------------
    # Device events
    # ------------------------------------------------------------------

    def deviceStartComm(self, dev):
        if dev.deviceTypeId != "batteryMonitor":
            return
        dev.updateStateOnServer("status", "Starting")
        self._rebuild_watch_map()
        self.eval_queue.put(("monitor", dev.id, None))

    def deviceStopComm(self, dev):
        if dev.deviceTypeId != "batteryMonitor":
            return
        self._rebuild_watch_map(exclude_id=dev.id)

    def deviceUpdated(self, origDev, newDev):
        # Must call the base class: it restarts our own devices when their settings change.
        super(Plugin, self).deviceUpdated(origDev, newDev)

        monitors = self.watch_map.get(newDev.id)
        if not monitors:
            return
        self.last_seen[newDev.id] = datetime.now()
        if getattr(origDev, "batteryLevel", None) != getattr(newDev, "batteryLevel", None):
            self.log_debug(f"{newDev.name}: battery level {getattr(origDev, 'batteryLevel', None)} -> "
                           f"{getattr(newDev, 'batteryLevel', None)}")
            for monitor_id in monitors:
                self.eval_queue.put(("device", monitor_id, newDev.id))

    def _rebuild_watch_map(self, exclude_id=None):
        watch_map = {}
        for mon in indigo.devices.iter("self.batteryMonitor"):
            if not mon.enabled or mon.id == exclude_id:
                continue
            for device_id in self._id_list(mon.pluginProps.get("watchedDevices")):
                watch_map.setdefault(device_id, set()).add(mon.id)
        self.watch_map = watch_map
        self.log_debug(f"Watching {len(watch_map)} device(s)")

    # ------------------------------------------------------------------
    # Evaluation (concurrent thread only)
    # ------------------------------------------------------------------

    def _drain_queue(self):
        monitors, pairs = set(), set()
        while True:
            try:
                kind, monitor_id, device_id = self.eval_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "monitor":
                monitors.add(monitor_id)
            else:
                pairs.add((monitor_id, device_id))
        for monitor_id in monitors:
            self._guarded(self._evaluate_monitor, monitor_id)
        for monitor_id, device_id in pairs:
            if monitor_id not in monitors:
                self._guarded(self._evaluate_monitor, monitor_id, device_id)

    def _guarded(self, func, *args):
        """Run func; log (rather than die on) any unexpected error."""
        try:
            func(*args)
        except self.StopThread:
            raise
        except Exception as exc:
            self.logger.error(f"Unexpected error in {func.__name__}: {exc}")
            self.logger.error(traceback.format_exc())

    def _sweep(self):
        for mon in indigo.devices.iter("self.batteryMonitor"):
            if mon.enabled:
                self._guarded(self._evaluate_monitor, mon.id)
        self._guarded(self._prune_records)

    def _evaluate_monitor(self, monitor_id, only_device=None):
        try:
            mon = indigo.devices[monitor_id]
        except (KeyError, ValueError):
            return
        if not mon.enabled:
            return

        policy = self._policy(mon)
        now = datetime.now()
        device_ids = self._id_list(mon.pluginProps.get("watchedDevices"))

        changed = False
        for device_id in device_ids:
            if only_device is not None and device_id != only_device:
                continue
            if self._evaluate_device(mon, device_id, policy, now):
                changed = True
        if changed:
            self._save_records()
        self._update_monitor_states(mon, device_ids)

    def _evaluate_device(self, mon, device_id, policy, now):
        """Returns True if the tracking record for this device changed."""
        key = f"{mon.id}:{device_id}"
        try:
            dev = indigo.devices[device_id]
        except (KeyError, ValueError):
            self._warn_limited(f"missing:{key}", f"{mon.name}: watched device {device_id} no longer exists.")
            return False

        level = getattr(dev, "batteryLevel", None)
        last_heard = self._last_heard(dev, now)
        allow_silent = time.time() >= self._silence_grace_until

        before = self.records.get(key)
        rec, actions = bl.evaluate(before, level, last_heard, now, policy, allow_silent)

        if before is None and rec is not None:
            self.logger.info(f"{dev.name}: {bl.describe_problem(rec['status'], level, last_heard, now, policy)}")

        for action, detail in actions:
            if action == bl.CREATE:
                self._create_reminder(mon, dev, key, rec, level, last_heard, now, policy)
            elif action == bl.COMPLETE:
                outcome = self._complete_reminder(dev, key, rec)
                if outcome == "done":
                    self.logger.info(f"{dev.name}: battery now reads {self._pct(level)} - reminder completed")
                    rec = None
                elif outcome == "release":
                    rec = None
            elif action == bl.RELEASE:
                self.logger.info(f"{dev.name}: battery now reads {self._pct(level)} - {detail}")

        if rec is None:
            self.records.pop(key, None)
        else:
            self.records[key] = rec
        return rec != before

    def _last_heard(self, dev, now):
        """Most recent sign of life: a state change, a successful communication, or any update we saw."""
        candidates = []
        for attr in ("lastChanged", "lastSuccessfulComm"):
            value = getattr(dev, attr, None)
            if isinstance(value, datetime):
                candidates.append(value)
        seen = self.last_seen.get(dev.id)
        if seen:
            candidates.append(seen)
        if candidates:
            return max(candidates)
        # Nothing to go on: start the clock now so a missing timestamp can't cause a false alarm.
        self.last_seen[dev.id] = now
        return now

    def _policy(self, mon):
        props = mon.pluginProps
        silent_on = self._truthy(props.get("silentEnabled", True))
        return bl.Policy(
            low_threshold=self._int(props.get("lowThreshold"), 20),
            replaced_threshold=self._int(props.get("replacedThreshold"), 80),
            silent_hours=self._int(props.get("silentHours"), 168) if silent_on else 0,
            auto_complete=self._truthy(props.get("autoComplete", True)),
            confirm_hours=self._int(props.get("confirmHours"), 24),
        )

    # ------------------------------------------------------------------
    # Calendars & Reminders
    # ------------------------------------------------------------------

    def _calendar_plugin(self):
        try:
            plugin = indigo.server.getPlugin(CALENDAR_PLUGIN_ID)
        except Exception:
            return None
        if plugin is None or not plugin.isEnabled():
            return None
        return plugin

    def _call_calendar(self, action_id, props=None):
        """Returns (called, result). called is False if the plugin isn't available."""
        plugin = self._calendar_plugin()
        if plugin is None:
            return False, None
        if props is None:
            return True, plugin.executeAction(action_id, waitUntilDone=True)
        return True, plugin.executeAction(action_id, props=props, waitUntilDone=True)

    @staticmethod
    def _result_get(result, key, default=None):
        try:
            return result.get(key, default)
        except Exception:
            return default

    def _create_reminder(self, mon, dev, key, rec, level, last_heard, now, policy):
        """Create the reminder. On success the record is updated in place; on failure it is
        left alone so the next check tries again."""
        props = mon.pluginProps
        list_name = (props.get("reminderList") or "").strip()
        if not list_name:
            self._warn_limited(f"nolist:{mon.id}",
                               f"{mon.name}: no Reminders list is chosen - open the device settings and pick one.")
            return

        title, notes = bl.build_reminder_text(rec["status"], dev.name, dev.id, level, policy, last_heard, now)
        has_due = self._truthy(props.get("hasDueDate", True))
        action_props = {
            "targetList": list_name,
            "reminderName": title,
            "hasDueDate": has_due,
            "dueDate": f"+{self._int(props.get('dueDays'), 0)}" if has_due else "",
            "dueTime": (props.get("dueTime") or "").strip() if has_due else "",
            "priority": str(props.get("priority") or "0"),
            "notes": notes,
        }

        try:
            called, result = self._call_calendar("createReminder", action_props)
        except Exception as exc:
            self._warn_limited(f"create:{key}", f"{dev.name}: could not ask Calendars & Reminders for a "
                                                f"reminder ({exc}). Will try again.")
            return
        if not called:
            self._warn_limited("nocal", "The Calendars & Reminders plugin is not installed or not enabled, so "
                                        "reminders can't be created yet. Will try again.")
            return

        if result is None:
            # Calendars & Reminders older than 4.2.11 returns nothing. The reminder was most likely
            # created, but with no ID we can't complete it later.
            self._warn_limited("oldcal", "Calendars & Reminders is older than v4.2.11, so BatteryWatch can't "
                                         "tell which reminder it created and can't auto-complete it. "
                                         "Please update that plugin.")
            rec["reminderCreated"] = True
            rec["reminderId"] = ""
            self.logger.info(f"Asked for reminder '{title}' in '{list_name}'")
            return

        if not self._result_get(result, "success", False):
            error = self._result_get(result, "error", "unknown error")
            self._warn_limited(f"create:{key}", f"{dev.name}: reminder was not created ({error}). Will try again.")
            return

        rec["reminderCreated"] = True
        rec["reminderId"] = str(self._result_get(result, "reminderId", "") or "")
        self.logger.info(f"Created reminder '{title}' in '{list_name}'")

    def _complete_reminder(self, dev, key, rec):
        """Returns 'done', 'retry' or 'release'."""
        try:
            called, result = self._call_calendar("completeReminderById", {"reminderId": rec["reminderId"]})
        except Exception as exc:
            self._warn_limited(f"complete:{key}", f"{dev.name}: could not complete the reminder ({exc}). "
                                                  f"Will try again.")
            return "retry"
        if not called:
            self._warn_limited("nocal", "The Calendars & Reminders plugin is not installed or not enabled, so "
                                        "reminders can't be completed yet. Will try again.")
            return "retry"
        if result is None:
            self.logger.warning(f"{dev.name}: completing reminders needs Calendars & Reminders v4.2.11 or later. "
                                f"The reminder was left for you to complete.")
            return "release"
        if self._result_get(result, "success", False):
            return "done"
        if self._result_get(result, "notFound", False):
            self.logger.info(f"{dev.name}: the reminder no longer exists (deleted?), so there is nothing to complete.")
            return "done"
        error = self._result_get(result, "error", "unknown error")
        self._warn_limited(f"complete:{key}", f"{dev.name}: reminder was not completed ({error}). Will try again.")
        return "retry"

    # ------------------------------------------------------------------
    # Monitor device states, log report, housekeeping
    # ------------------------------------------------------------------

    def _update_monitor_states(self, mon, device_ids):
        low, silent, attention = 0, 0, []
        for device_id in device_ids:
            rec = self.records.get(f"{mon.id}:{device_id}")
            if not rec or rec["status"] not in (bl.LOW, bl.SILENT):
                continue
            try:
                dev = indigo.devices[device_id]
                name, level = dev.name, getattr(dev, "batteryLevel", None)
            except (KeyError, ValueError):
                name, level = str(device_id), None
            if rec["status"] == bl.LOW:
                low += 1
                attention.append(f"{name} ({level}%)" if level is not None else name)
            else:
                silent += 1
                attention.append(f"{name} (no response)")

        parts = []
        if low:
            parts.append(f"{low} low")
        if silent:
            parts.append(f"{silent} not responding")
        needs_attention = bool(parts)

        desired = {
            "status": ", ".join(parts) if parts else "OK",
            "watchedCount": len(device_ids),
            "lowCount": low,
            "silentCount": silent,
            "attentionList": ", ".join(attention),
            "onOffState": needs_attention,
        }
        # Only write what changed, so a quiet 5-minute check doesn't churn the device history.
        updates = [{"key": key, "value": value} for key, value in desired.items()
                   if mon.states.get(key) != value]
        if not updates:
            return
        mon.updateStatesOnServer(updates)
        try:
            image = indigo.kStateImageSel.SensorTripped if needs_attention else indigo.kStateImageSel.SensorOff
            mon.updateStateImageOnServer(image)
        except Exception as exc:
            self.log_debug(f"Could not set state image: {exc}")

    def _prune_records(self):
        valid = set()
        for mon in indigo.devices.iter("self.batteryMonitor"):
            for device_id in self._id_list(mon.pluginProps.get("watchedDevices")):
                valid.add(f"{mon.id}:{device_id}")
        stale = [key for key in self.records if key not in valid]
        for key in stale:
            self.logger.info(f"No longer tracking {key} (removed from its Battery Monitor). "
                             f"Any reminder already in Reminders has been left alone.")
            del self.records[key]
        if stale:
            self._save_records()

    def _log_report(self):
        now = datetime.now()
        monitors = list(indigo.devices.iter("self.batteryMonitor"))
        if not monitors:
            self.logger.info("No Battery Monitor devices have been created yet.")
            return
        for mon in monitors:
            device_ids = self._id_list(mon.pluginProps.get("watchedDevices"))
            suffix = "" if mon.enabled else " (disabled)"
            self.logger.info(f"{mon.name}{suffix}: {len(device_ids)} device(s)")
            for device_id in device_ids:
                try:
                    dev = indigo.devices[device_id]
                except (KeyError, ValueError):
                    self.logger.info(f"    device {device_id}: no longer exists")
                    continue
                level = getattr(dev, "batteryLevel", None)
                heard = bl.format_age(now - self._last_heard(dev, now))
                rec = self.records.get(f"{mon.id}:{device_id}")
                status = {bl.LOW: "LOW - reminder raised", bl.SILENT: "NOT RESPONDING - reminder raised",
                          bl.RESOLVING: "replaced - completing reminder"}.get(rec["status"] if rec else None, "ok")
                level_text = "no level" if level is None else f"{level}%"
                if rec and rec.get("replacedSince"):
                    status += f" (reads as replaced since {rec['replacedSince']}, confirming)"
                self.logger.info(f"    {dev.name}: {level_text}, last heard {heard} ago, {status}")

    def menu_check_now(self):
        """Menu: Plugins > BatteryWatch > Check Batteries Now"""
        self.logger.info("Checking batteries...")
        self._report_requested = True
        self._next_sweep = 0

    # ------------------------------------------------------------------
    # Persistence (same convention as Calendars & Reminders: JSON in Preferences/Plugins/<id>/)
    # ------------------------------------------------------------------

    def _state_file(self):
        folder = os.path.join(indigo.server.getInstallFolderPath(), "Preferences", "Plugins", self.pluginId)
        os.makedirs(folder, exist_ok=True)
        return os.path.join(folder, "tracking.json")

    def _load_records(self):
        path = self._state_file()
        try:
            with open(path, "r", encoding="utf-8") as fh:
                self.records = dict(json.load(fh).get("records", {}))
            self.log_debug(f"Loaded {len(self.records)} tracked device(s)")
        except FileNotFoundError:
            self.records = {}
        except Exception as exc:
            self.logger.error(f"Could not read {path} ({exc}). It has been set aside and BatteryWatch is "
                              f"starting with no tracked reminders.")
            try:
                os.replace(path, path + ".bad")
            except OSError:
                pass
            self.records = {}

    def _save_records(self):
        path = self._state_file()
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "records": self.records}, fh, indent=2)
            os.replace(tmp, path)
        except Exception as exc:
            self.logger.error(f"Could not save {path}: {exc}")

    # ------------------------------------------------------------------
    # Config UI
    # ------------------------------------------------------------------

    def battery_device_list(self, filter="", valuesDict=None, typeId="", targetId=0):
        """Every device that reports a battery level (Indigo's native batteryLevel)."""
        items = []
        for dev in indigo.devices:
            if dev.pluginId == self.pluginId:
                continue
            level = getattr(dev, "batteryLevel", None)
            if level is None:
                continue
            items.append((dev.name, str(dev.id), f"{dev.name}  ({level}%)"))
        items.sort(key=lambda item: item[0].lower())
        if not items:
            return [("", "No devices with a battery level were found")]
        return [(value, label) for _, value, label in items]

    def reminder_list_menu(self, filter="", valuesDict=None, typeId="", targetId=0):
        """The Reminders lists, fetched from the Calendars & Reminders plugin."""
        try:
            called, result = self._call_calendar("getReminderLists")
        except Exception as exc:
            return [("", f"Could not read the lists ({exc})")]
        if not called:
            return [("", "The Calendars & Reminders plugin is not installed or not enabled")]
        titles = [str(title) for title in result] if result else []
        if not titles:
            return [("", "No lists returned - needs Calendars & Reminders v4.2.11 or later")]
        return [(title, title) for title in titles]

    def validateDeviceConfigUi(self, valuesDict, typeId, devId):
        errors = indigo.Dict()

        ids = self._id_list(valuesDict.get("watchedDevices"))
        if not ids:
            errors["watchedDevices"] = "Choose at least one device to watch."
        else:
            for other in indigo.devices.iter("self.batteryMonitor"):
                if other.id == devId:
                    continue
                clash = [i for i in ids if i in self._id_list(other.pluginProps.get("watchedDevices"))]
                if clash:
                    try:
                        name = indigo.devices[clash[0]].name
                    except (KeyError, ValueError):
                        name = str(clash[0])
                    errors["watchedDevices"] = (f"'{name}' is already watched by '{other.name}'. "
                                                f"A device can only be in one Battery Monitor.")
                    break

        low = self._parse_int(valuesDict.get("lowThreshold"))
        replaced = self._parse_int(valuesDict.get("replacedThreshold"))
        if low is None or not 1 <= low <= 99:
            errors["lowThreshold"] = "Enter a whole number from 1 to 99."
        if replaced is None or not 2 <= replaced <= 100:
            errors["replacedThreshold"] = "Enter a whole number from 2 to 100."
        elif low is not None and 1 <= low <= 99 and replaced <= low:
            errors["replacedThreshold"] = "This must be higher than the low-battery level."

        confirm = self._parse_int(valuesDict.get("confirmHours"))
        if confirm is None or not 0 <= confirm <= 720:
            errors["confirmHours"] = "Enter a whole number of hours from 0 to 720."

        if self._truthy(valuesDict.get("silentEnabled", True)):
            hours = self._parse_int(valuesDict.get("silentHours"))
            if hours is None or not 1 <= hours <= 8760:
                errors["silentHours"] = "Enter a whole number of hours from 1 to 8760."

        if not (valuesDict.get("reminderList") or "").strip():
            errors["reminderList"] = ("Choose a Reminders list. The Calendars & Reminders plugin "
                                      "(v4.2.11 or later) must be installed and enabled.")

        if self._truthy(valuesDict.get("hasDueDate", True)):
            days = self._parse_int(valuesDict.get("dueDays"))
            if days is None or not 0 <= days <= 365:
                errors["dueDays"] = "Enter a whole number of days from 0 to 365."
            due_time = (valuesDict.get("dueTime") or "").strip()
            if due_time:
                try:
                    datetime.strptime(due_time, "%H:%M")
                except ValueError:
                    errors["dueTime"] = "Use 24-hour HH:MM, or leave blank."

        if len(errors) > 0:
            errors["showAlertText"] = "Please fix the highlighted fields."
            return False, valuesDict, errors
        return True, valuesDict

    # ------------------------------------------------------------------
    # Small helpers
    # ------------------------------------------------------------------

    def _warn_limited(self, key, message):
        """Warn at most once per WARN_INTERVAL_SECONDS for a given key; otherwise debug only."""
        if time.time() - self._warned.get(key, 0) >= WARN_INTERVAL_SECONDS:
            self._warned[key] = time.time()
            self.logger.warning(message)
        else:
            self.log_debug(message)

    @staticmethod
    def _truthy(value):
        """Indigo config values arrive as bool or as 'true'/'false' strings."""
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes")
        return bool(value)

    @staticmethod
    def _pct(level):
        return "an unknown level" if level is None else f"{level}%"

    @staticmethod
    def _parse_int(value):
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return None

    @classmethod
    def _int(cls, value, default):
        parsed = cls._parse_int(value)
        return default if parsed is None else parsed

    @staticmethod
    def _id_list(value):
        """A list field arrives as a list of strings (or occasionally a comma-separated string)."""
        if not value:
            return []
        if isinstance(value, str):
            value = value.split(",")
        ids = []
        for item in value:
            try:
                ids.append(int(str(item).strip()))
            except (TypeError, ValueError):
                pass
        return ids
