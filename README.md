# satellite-beach-surf-guide
Modern surf-inspired website about Satellite Beach, Cocoa Beach, and Melbourne surfing culture and spots. Built and evolved by a multi-agent Grok Bot team.

## Conditions board

`board.html` is a 16:9 TV board for Hightower Beach Park. It reads `data.json` from the same directory and reloads that file every 10 minutes. `scripts/update_conditions.py` rebuilds `data.json`. The rules are in that script. Nothing on the board is written by a language model.

`.github/workflows/update-conditions.yml` runs at 11:30, 17:00, and 21:00 UTC and commits `data.json`.

### data.json

Times are ISO 8601 in `America/New_York` unless noted. `generated_at` is when the file was written. Top-level `chip`, `wind`, `insight`, and `spots` describe the hour of that run. `hourly` is 6 AM through 6 PM local on that date, and the page should follow the clock by using the entry whose `start` contains now.

| Field | Contents |
| --- | --- |
| `header.location` | `Hightower Beach Park` |
| `header.area` | `Satellite Beach, Brevard County, FL` |
| `header.date` | Local date `YYYY-MM-DD` |
| `header.date_label` | Display date, such as `SUN · NOV 29` |
| `header.updated` | Timestamp with numeric offset |
| `header.updated_label` | Display time with `EST` or `EDT` |
| `chip.status` | `GO`, `CAUTION`, or `AVOID` |
| `chip.label` | Height bracket and size, such as `1-2 ft (knee-thigh)` |
| `chip.rating` | `green`, `blue`, or `red` |
| `surf.height_ft` | Significant wave height, nearest tenth of a foot |
| `surf.range_low_ft`, `surf.range_high_ft`, `surf.range_label` | One-foot display bracket |
| `surf.size_label` | `knee`, `knee-thigh`, `waist`, `chest`, `shoulder`, or `overhead` |
| `surf.period_s` | Dominant period, seconds |
| `surf.direction_deg`, `surf.direction_compass` | Swell direction the waves come from |
| `wind.speed_mph`, `wind.speed_kt` | Wind speed. Thresholds use knots |
| `wind.direction_deg`, `wind.direction_compass` | Direction the wind comes from |
| `wind.class` | `offshore`, `onshore`, `cross-onshore`, or `cross` |
| `tide.state` | `rising` or `falling` |
| `tide.next_high`, `tide.next_low` | `time`, `time_label`, `height_ft` |
| `tide.curve` | `{time, ft}` predictions, MLLW, station 8721604 |
| `tide.extremes` | Nearby highs and lows, `type` `H` or `L` |
| `rip.risk` | `low`, `moderate`, `high`, or null |
| `rip.source` | NWS Melbourne surf zone forecast section |
| `temps.air_f`, `temps.water_f` | Degrees Fahrenheit |
| `hourly[]` | `hour` 6–18, `label`, `start`, `color` `green`/`blue`/`red`, `label_status` `GO`/`OK`/`AVOID`, `reasons` |
| `hourly[]` extras | Wind, `air_f`, `rip_risk`, `dead_low`, `insight`, `spots` for that hour |
| `insight.headline`, `insight.sentence` | One template sentence for the current hour |
| `spots.rc_reef`, `spots.hightower` | `name`, `tag`, `tone` (`go` or `avoid`), and three `bullets` |
| `sources.waves`, `sources.wind`, `sources.tides`, `sources.rip` | `name`, `fetched_at`, `stale`, `ok`, `error` |

`sources.waves` is NDBC 41113, or 41009 if the nearshore buoy has no wave height. `sources.wind` is the NWS Melbourne hourly forecast for the Satellite Beach gridpoint. Earlier hours that the hourly forecast has already dropped are filled from that same grid. `sources.tides` is NOAA CO-OPS 8721604 (Port Canaveral, Trident Pier), not the beach. `sources.rip` is the Satellite Beach section of the Melbourne surf zone forecast. A failed fetch keeps the last good value and sets `stale` to true.

Header chip colors: green is `GO`, blue is `CAUTION`, red is `AVOID`. The bar uses `GO`, `OK`, and `AVOID` for those same colors. An hour is red when rip risk is high or onshore or cross-onshore wind is over 10 knots. An hour is green when waves are 1–4 ft, wind is offshore or under 8 knots, and the hour is not within 60 minutes of low tide. Every other hour is blue. The same measured wave height is used for every hour.

## Tests

Ability scores, daylight peaks, the offshore wind-cell check, and NWS rip parsing:

```bash
node --test scoring/surf-score.test.js
```

The same command runs in GitHub Actions on pull requests.
