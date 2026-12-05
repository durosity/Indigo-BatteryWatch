## BatteryWatch v1.00.0

Behaviour is unchanged from v0.0.2. This release changes the plugin's identity to match my other plugins and prepares it for the Indigo Plugin Store.

### If you installed v0.0.2, read this first

The plugin ID has changed from `com.durosity.indigo.batterywatch` to `com.durosity.indigoplugin.batterywatch`. As far as Indigo is concerned this is a **different plugin**, so it does not replace v0.0.2 and your existing Battery Monitor devices will not carry over.

To move across:

1. Install v1.00.0 from **BatteryWatch.indigoplugin.zip** below.
2. Recreate your Battery Monitor device(s) (**Devices > New**, Type **BatteryWatch**) and re-enter your settings.
3. Remove the old BatteryWatch plugin.

Reminders v0.0.2 already raised stay in Reminders, but the new plugin doesn't track them, so tick them off yourself.

### Changes

- New plugin ID `com.durosity.indigoplugin.batterywatch`.
- Version numbers now use the Indigo Plugin Store format.
- Adds the `CFBundleURLTypes` entry the Plugin Store requires.
- The plugin source is now in the repository.

### What BatteryWatch does

It watches the battery-powered devices you choose and adds a reminder to Apple Reminders to replace the batteries when a battery is low or a device stops responding, then completes the reminder once the battery reads as replaced.

- Works with any device that reports an Indigo battery level.
- Low battery and not-responding reminders, with your choice of list, due date, time and priority.
- Auto-completes once the battery has read as replaced for a set time (default 24 hours), so devices that flip between a low and a normal reading get one reminder instead of many.
- One reminder per device at a time, and several Battery Monitors with their own rules.
- Device states (`status`, `lowCount`, `silentCount`, `attentionList`, on/off) for triggers and control pages.

See the [README](https://github.com/durosity/Indigo-BatteryWatch#readme) for the full settings reference and troubleshooting.

### Requirements

[Calendars & Reminders](https://github.com/durosity/IndigoCalendar) **v4.2.11 or later**, installed and enabled, with Reminders access granted. No other dependencies.
