# Dates, times and time zones with Jiff

Use [Jiff](https://github.com/BurntSushi/jiff) (by Andrew Gallant, of ripgrep)
for anything involving wall-clock time: timestamps in logs and JSON, parsing
user input, calendar arithmetic, time zones. Don't reach for `chrono` or
`time` in new code. Jiff's pitch, from [the announcement](https://burntsushi.net/jiff/):
make the correct thing the easy thing, with time zones and DST handled by the
library instead of by every caller.

Checked with jiff 1.0.0 (released 2026-11-15) on Rust 1.99.1: every output
below was printed by a test program.

```toml
jiff = { version = "1", features = ["serde"] } # serde only if you need it
```

**1.0 renamed `Zoned` to `ZonedDateTime`** (and `Timestamp::to_zoned` to
`to_zoned_datetime`). Most examples online, and most model training data,
use the 0.2 names: if `Zoned` doesn't compile, that's why. 1.0 also made
`Timestamp - Timestamp` return a `SignedDuration`. MSRV is 1.85.

## Which type

| Type | Is | Use for |
|---|---|---|
| `Timestamp` | an instant, nanoseconds since the Unix epoch, no zone | logs, events, `created_at`, JSON, anything stored |
| `ZonedDateTime` | a `Timestamp` plus a `TimeZone` | showing time to people, calendar math that must respect DST |
| `civil::Date`, `civil::Time`, `civil::DateTime` | wall-clock values with no zone | birthdays, "every day at 09:00", the user's typed input before you know the zone |
| `Span` | calendar and clock units (`1 month 3 days 2h`) | adding "one month" or "one day" to dates |
| `SignedDuration` | exact signed nanoseconds, no calendar units | elapsed time, timeouts, the difference of two timestamps |
| `tz::TimeZone` | IANA rules (`America/New_York`) or a fixed offset | converting between the above |

**Keep `std::time::Instant` for measuring elapsed time** (benchmarks, frame
deltas, rate limits): it's monotonic, `Timestamp::now()` isn't. In the
browser that's `web_time::Instant` (see [`wasm.md`](wasm.md)).

## Common operations

```rust
use jiff::{civil, tz::TimeZone, SignedDuration, Timestamp, ToSpan, Unit, ZonedDateTime};

let now = Timestamp::now();                       // 2026-11-16T18:20:31.823944617Z
let here = ZonedDateTime::now();                  // ...-08:00[US/Pacific], honors $TZ
let ny = now.in_tz("America/New_York")?;          // ...-05:00[America/New_York]

// Parse: RFC 3339 for timestamps, RFC 9557 (zone in brackets) for zoned values.
let ts: Timestamp = "2026-11-16T15:04:05Z".parse()?;
let zdt: ZonedDateTime = "2026-03-07T09:00[America/New_York]".parse()?;

// DST starts 2026-03-08 in New York. A day isn't always 24 hours:
zdt.checked_add(1.day())?;    // 2026-03-08T09:00:00-04:00[America/New_York]
zdt.checked_add(24.hours())?; // 2026-03-08T10:00:00-04:00[America/New_York]

// Months clamp to the end of the month.
civil::date(2026, 1, 31).checked_add(1.month())?; // 2026-02-28

// Differences
let later: Timestamp = "2026-11-16T16:04:05.5Z".parse()?;
let d: SignedDuration = later - ts;                          // 1h 500ms
let z2: ZonedDateTime = "2026-04-10T09:00[America/New_York]".parse()?;
z2.since(&zdt)?;                                             // PT815H (hours by default)
zdt.until((Unit::Month, &z2))?;                              // P1M3D

// Format and parse with strftime. %Z (EST) can't be parsed back; %Q (the IANA name) can.
zdt.strftime("%a, %b %d %Y %H:%M %Z (%Q)");    // Sat, Mar 07 2026 09:00 EST (America/New_York)
ZonedDateTime::strptime("%Y-%m-%d %H:%M %Q", "2026-11-16 08:00 Europe/Paris")?;

// Rounding and converting
zdt.round(Unit::Minute)?;
zdt.in_tz("Europe/Paris")?;
ts.to_zoned_datetime(TimeZone::get("Asia/Tokyo")?);
ts.as_second(); Timestamp::from_second(0)?;    // Unix seconds both ways
```

## Serde and JSON

With the `serde` feature, everything round-trips as strings:

```rust
#[derive(Serialize, Deserialize)]
struct Event {
    at: Timestamp,          // "2026-11-16T15:04:05Z"
    local: ZonedDateTime,   // "2026-03-07T09:00:00-05:00[America/New_York]"
    took: SignedDuration,   // "PT1H0.5S"
    #[serde(with = "jiff::fmt::serde::timestamp::second::required")]
    epoch: Timestamp,       // 1794841445
}
```

`Timestamp` in RFC 3339 UTC is the right default for JSON lines on stdout
([`cli.md`](cli.md)): `jq` and every other language can read it. Use the
`jiff::fmt::serde` modules when a consumer wants integer seconds or
milliseconds (`...::second::optional` for `Option<Timestamp>`).

## Storage

- **Store instants as `Timestamp`**: an integer column (`as_second()` /
  `as_millisecond()`) or text. Text sorts correctly only at a fixed
  precision: `Display` drops trailing zeros, so `...05Z` sorts after
  `...05.5Z`.
- **Store future civil events as civil datetime + zone name**, not as a
  timestamp: "09:00 every Monday in Europe/Paris" must survive the
  government changing Paris's DST rules after you saved it.
- **Database crates.** `jiff-sqlx` and `jiff-diesel` 1.0 target jiff 1.
  rusqlite 0.43's `jiff` feature still depends on jiff 0.2, so its types
  won't match yours: convert to `i64` seconds or text yourself until it
  moves to 1.0.
- **Interop with chrono** (an API that demands `chrono` types):
  `jiff-chrono-conversions`, or go through Unix seconds/nanoseconds.
  With std: `Timestamp::try_from(SystemTime)`, `SystemTime::try_from(ts)`,
  `SignedDuration::try_from(std::time::Duration)` (all fallible in 1.0).

## Time zone database

Jiff reads `/usr/share/zoneinfo` on Unix, so it picks up OS tzdata updates
without a rebuild (`$TZDIR` overrides the path). On Windows and wasm it
embeds a copy (`jiff-tzdb`, default feature `tzdb-bundle-platform`).

**Images without tzdata** (`FROM scratch`, minimal Alpine without the
`tzdata` package; check with `ls /usr/share/zoneinfo`) break every named
zone at runtime, while UTC and fixed offsets keep working:

```
failed to find time zone `Europe/Paris` since there is no time zone database configured
```

Either install tzdata in the image or enable
`features = ["tzdb-bundle-always"]` (checked: fixes it with zoneinfo hidden;
adds the database to the binary). The system zone comes from `$TZ` first,
then the OS.

## In the browser

On `wasm32-unknown-unknown`, `Timestamp::now()` panics (with a message
naming the fix) unless the `js` feature is on. With it, jiff reads the clock
through `js_sys::Date` and the user's zone from
`Intl.DateTimeFormat().resolvedOptions().timeZone` (per the 1.0 source; not
run in a browser for this doc). Enable it in the binary crate only, for the
wasm target:

```toml
[target.'cfg(all(target_arch = "wasm32", target_os = "unknown"))'.dependencies]
jiff = { version = "1", features = ["js"] }
```

## Gotchas

1. **`Span` has no plain `==`.** `2.hours() == 120.minutes()` doesn't
   compile. `.fieldwise()` compares fields (`2h != 120m`);
   `s1.compare(s2)?.is_eq()` compares length (`true`).
2. **A `Timestamp` has no days.** `ts.checked_add(1.day())` is an error
   ("operations on `jiff::Timestamp` ... don't support calendar units"),
   and `ts + 1.day()` panics with it. Add `24.hours()` for exactly 24 hours,
   or convert to a `ZonedDateTime` for "same time tomorrow".
3. **Infallible constructors and operators panic**: `civil::date(2026, 2, 30)`
   panics ("invalid date"), as do `+`/`-` on errors. Fine for constants; for
   user input use `civil::Date::new(..)` (returns `Result`), `Span::try_*`
   and `checked_add`/`checked_sub`.
4. **Ambiguous wall-clock times resolve "compatibly"**: a time in a DST gap
   moves forward (`02:30` on 2026-03-08 in New York becomes `03:30-04:00`),
   and a repeated time takes the earlier instant (`01:30` on 2026-11-01
   becomes `01:30-04:00`). To reject them, use
   `tz.to_ambiguous_zoned_datetime(dt).unambiguous()`, which errors.
5. **Zoned subtraction stops at hours.** `z2.since(&zdt)` gives `PT815H`; ask
   for larger units with `until((Unit::Month, &other))`.
6. **ISO 8601 spans lose units**: `2000.milliseconds()` displays as `PT2S`.
   The friendly format `{span:#}` keeps them (`2000ms`) and reads better in
   messages; balance with `span.round(SpanRound::new().largest(Unit::Hour))?`
   (`90m` becomes `1h 30m`).
7. **No leap seconds, no non-Gregorian calendars, no localization**
   (`jiff-icu` bridges to ICU4X for month names in other languages).

## Review checklist

- [ ] Is new date/time code on `jiff` 1.x, with `ZonedDateTime` (not `Zoned`)?
- [ ] Are instants stored and serialized as `Timestamp` (UTC), and zones applied only for display or calendar math?
- [ ] Is elapsed time measured with `Instant`, not `Timestamp::now()` differences?
- [ ] Does user input go through fallible constructors and `checked_*` arithmetic?
- [ ] Does a container image without `/usr/share/zoneinfo` install tzdata or enable `tzdb-bundle-always`?
- [ ] Does a wasm binary enable `js`?

## Further reading

- [Jiff 1.0 announcement](https://burntsushi.net/jiff/): design and the
  reasons behind it.
- [docs.rs/jiff](https://docs.rs/jiff): the `_documentation` module has the
  comparison with chrono, time and hifitime, design notes and platform
  support (also `COMPARE.md`, `DESIGN.md`, `PLATFORM.md` in the repo).
