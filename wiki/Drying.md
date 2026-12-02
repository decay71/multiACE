# Drying

ACE Pro and ACE 2 Pro units have a built-in dryer. multiACE+ can run it on a timer like the stock firmware does, or by the humidity in the box.

## Drying on a timer

Click the heater icon on an MMU card on the Dashboard. Set the temperature and the duration, then start or stop it. The defaults come from **Dryer temp default** (55 °C) and **Dryer duration default** (240 min) in Config → Settings. You can override both for a single MMU under **Per-MMU overrides**. No temperature can go above `max_dryer_temperature` (70 °C by default).

From the console, use `ACE_DRY ACE=0 [TEMP=55] [DURATION=240]` and `ACE_STOP_DRYING [ACE=0]`, or the Fluidd macros `ACED__Dry_Start_0..3` and `ACED__Dry_Stop`.

## Auto-dry by humidity

An ACE 2 Pro, or an ACE 2 on ace2k, measures the humidity inside the box. With **Auto-dry** on, it starts drying when the humidity rises above a start value and stops when it falls below an end value. The defaults are 45 % and 35 % relative humidity, at 50 °C. You switch it on per unit from the dryer controls.

An ACE Pro has no humidity sensor, but it can follow an ACE 2 as its **master**. It starts when the master starts, and it keeps drying for a set extra time (60 min by default) after the master has finished.

Auto-dry stays off during a print unless you set `auto_dry_while_printing: true`.

If you have an external humidity sensor, an ACE Pro can be driven by its reading instead. See [ACE_SET_HUMIDITY.md](https://github.com/decay71/multiACE/blob/main/multiace/docs/ACE_SET_HUMIDITY.md).

## Related settings

These all live in the `[ace]` section of `ace.cfg`. See the [Settings reference](Settings-Reference.md#drying).

| Option | Default | What it does |
|---|---|---|
| `dryer_temp`, `dryer_duration` | 55, 240 | defaults for manual drying (°C, minutes) |
| `max_dryer_temperature` | 70 | upper limit for any drying temperature |
| `auto_dry_rh_start`, `auto_dry_rh_end` | 45, 35 | start above and stop below this % RH |
| `auto_dry_temp` | 50 | auto-dry temperature |
| `auto_dry_add_time` | 60 | minutes a follower keeps drying after its master stops |
| `dry_auto_roll` | false | ACE 2: turn empty lanes while drying |
| `dry_exhaust_delay` | 20 | seconds until the ACE 2 exhaust flap opens |
